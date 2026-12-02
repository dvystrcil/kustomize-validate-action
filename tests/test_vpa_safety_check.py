#!/usr/bin/env python3
"""InPlaceOrRecreate VPA safety shape (kustomize-validate-action#33).

A VPA that resizes running pods in place must carry the pilot safety shape:

  1. spec.updatePolicy.minReplicas is set
  2. every target container has a containerPolicies[] entry (its own name, or
     the "*" default) with controlledValues: RequestsOnly
  3. minAllowed.memory < maxAllowed.memory < the container's limits.memory
  4. maxAllowed.cpu is set
  5. no target container sets resizePolicy restartPolicy: RestartContainer

Any other updateMode is not judged. A target missing from the render fails
closed: elements 3 and 5 cannot be checked without it.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "vpa_safety_check.py"
FIXTURES = HERE / "fixtures" / "vpa-safety"
spec = importlib.util.spec_from_file_location("vsc", SCRIPT)
vsc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vsc)


def check(path: Path) -> list[str]:
    return vsc.problems(vsc.parse(path.read_text()))


def run_cli(path: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), "--manifest", str(path)],
                          capture_output=True, text=True)


# fixture file -> a phrase its error must contain (the missing element)
UNSAFE = {
    "no-min-replicas.yaml": "updatePolicy.minReplicas",
    "no-requests-only.yaml": "controlledValues: RequestsOnly",
    "min-not-below-max.yaml": "minAllowed.memory",
    "max-not-below-limit.yaml": "limits.memory",
    "no-max-cpu.yaml": "maxAllowed.cpu",
    "restart-container.yaml": "RestartContainer",
    "off-container-other-unsafe.yaml": "controlledValues: RequestsOnly",
}


class TestFixtures(unittest.TestCase):
    def test_every_unsafe_fixture_fails_and_names_the_element(self):
        for name, phrase in UNSAFE.items():
            with self.subTest(fixture=name):
                r = run_cli(FIXTURES / name)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("::error::", r.stdout)
                self.assertIn(phrase, r.stdout)
                # names the VPA, and the container for a per-container element
                # (minReplicas is the VPA's own field)
                self.assertIn("VerticalPodAutoscaler apps/app", r.stdout)
                if name != "no-min-replicas.yaml":
                    self.assertIn("container app", r.stdout)
                self.assertIn("VPA-SAFETY-COMPLETE checked=1 unsafe=1", r.stdout)

    def test_each_unsafe_fixture_has_exactly_one_problem(self):
        """Each fixture is the safe shape minus ONE element, so a check that
        fails for the wrong reason cannot pass the test above by accident."""
        for name in UNSAFE:
            with self.subTest(fixture=name):
                self.assertEqual(len(check(FIXTURES / name)), 1, check(FIXTURES / name))

    def test_the_safe_shape_passes(self):
        r = run_cli(FIXTURES / "safe.yaml")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("VPA-SAFETY-COMPLETE checked=1 unsafe=0", r.stdout)

    def test_a_mode_off_container_is_exempt_from_the_container_shape(self):
        """VPA does not resize a container whose policy is mode "Off" (here via
        "*"), so it needs no RequestsOnly, limits, bounds or resizePolicy."""
        r = run_cli(FIXTURES / "off-container-exempt.yaml")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("VPA-SAFETY-COMPLETE checked=1 unsafe=0", r.stdout)

    def test_a_vpa_in_another_update_mode_is_ignored(self):
        r = run_cli(FIXTURES / "not-in-place.yaml")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("VPA-SAFETY-COMPLETE checked=0 unsafe=0", r.stdout)


SAFE = (FIXTURES / "safe.yaml").read_text() if (FIXTURES / "safe.yaml").exists() else ""


class TestRules(unittest.TestCase):
    def docs(self, text=None):
        return vsc.parse(text if text is not None else SAFE)

    def test_a_missing_target_fails_closed(self):
        only_vpa = [d for d in self.docs() if d["kind"] == "VerticalPodAutoscaler"]
        out = vsc.problems(only_vpa)
        self.assertEqual(len(out), 1)
        self.assertIn("not in this render", out[0])

    def test_a_star_container_policy_covers_the_container(self):
        text = SAFE.replace("containerName: app", "containerName: \"*\"")
        self.assertEqual(vsc.problems(self.docs(text)), [])

    def test_an_own_policy_wins_over_the_star_default(self):
        """VPA applies the container's own entry when there is one."""
        docs = self.docs()
        vpa = next(d for d in docs if d["kind"] == "VerticalPodAutoscaler")
        pols = vpa["spec"]["resourcePolicy"]["containerPolicies"]
        star = dict(pols[0], containerName="*")
        pols[0]["controlledValues"] = "RequestsAndLimits"
        pols.append(star)
        out = vsc.problems(docs)
        self.assertEqual(len(out), 1)
        self.assertIn("RequestsOnly", out[0])

    def test_every_container_is_judged(self):
        docs = self.docs()
        dep = next(d for d in docs if d["kind"] == "Deployment")
        side = dict(dep["spec"]["template"]["spec"]["containers"][0], name="sidecar")
        dep["spec"]["template"]["spec"]["containers"].append(side)
        out = vsc.problems(docs)
        self.assertEqual(len(out), 1)
        self.assertIn("container sidecar", out[0])
        self.assertIn("no containerPolicies entry", out[0])

    def test_a_statefulset_and_daemonset_target_are_found(self):
        for kind in ("StatefulSet", "DaemonSet"):
            with self.subTest(kind=kind):
                text = SAFE.replace("kind: Deployment", f"kind: {kind}")
                self.assertEqual(vsc.problems(self.docs(text)), [])

    def test_a_target_of_another_kind_is_not_the_target(self):
        text = SAFE.replace("kind: Deployment\nmetadata", "kind: StatefulSet\nmetadata", 1)
        out = vsc.problems(self.docs(text))
        self.assertEqual(len(out), 1)
        self.assertIn("not in this render", out[0])

    def test_an_unset_namespace_matches_like_the_coverage_check(self):
        """Argo's destination supplies an unset namespace (obico#37)."""
        docs = self.docs()
        dep = next(d for d in docs if d["kind"] == "Deployment")
        del dep["metadata"]["namespace"]
        self.assertEqual(vsc.problems(docs), [])

    def test_no_memory_limit_fails(self):
        docs = self.docs()
        dep = next(d for d in docs if d["kind"] == "Deployment")
        del dep["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"]
        out = vsc.problems(docs)
        self.assertEqual(len(out), 1)
        self.assertIn("limits.memory", out[0])

    def test_missing_min_or_max_memory_fails(self):
        for field in ("minAllowed", "maxAllowed"):
            with self.subTest(field=field):
                docs = self.docs()
                vpa = next(d for d in docs if d["kind"] == "VerticalPodAutoscaler")
                del vpa["spec"]["resourcePolicy"]["containerPolicies"][0][field]["memory"]
                out = vsc.problems(docs)
                self.assertTrue(any(f"{field}.memory" in p for p in out), out)

    def test_an_off_container_still_needs_the_vpa_level_min_replicas(self):
        text = (FIXTURES / "off-container-exempt.yaml").read_text().replace("    minReplicas: 1\n", "")
        out = vsc.problems(self.docs(text))
        self.assertEqual(len(out), 1, out)
        self.assertIn("updatePolicy.minReplicas", out[0])

    def test_an_own_off_entry_wins_over_a_star_default(self):
        docs = self.docs((FIXTURES / "off-container-exempt.yaml").read_text())
        vpa = next(d for d in docs if d["kind"] == "VerticalPodAutoscaler")
        pols = vpa["spec"]["resourcePolicy"]["containerPolicies"]
        pols[1] = {"containerName": "sidecar", "mode": "Off"}
        pols.append({"containerName": "*", "controlledValues": "RequestsAndLimits"})
        self.assertEqual(vsc.problems(docs), [])

    def test_quantities_compare_across_units(self):
        q = vsc.quantity
        self.assertLess(q("900Mi"), q("1Gi"))
        self.assertEqual(q("1Gi"), q("1024Mi"))
        self.assertLess(q("1G"), q("1Gi"))
        self.assertEqual(q("1k"), 1000)
        self.assertEqual(q("1.5Gi"), q("1536Mi"))
        self.assertEqual(q(268435456), q("256Mi"))
        self.assertEqual(q("1e3"), 1000)
        self.assertEqual(q("500m"), 0.5)

    def test_an_unparseable_quantity_is_a_problem_not_a_crash(self):
        text = SAFE.replace("memory: 256Mi", "memory: lots")
        out = vsc.problems(self.docs(text))
        self.assertTrue(any("lots" in p for p in out), out)

    def test_unparseable_input_exits_2(self):
        d = Path(tempfile.mkdtemp())
        (d / "bad.yaml").write_text("kind: [unclosed")
        self.assertEqual(run_cli(d / "bad.yaml").returncode, 2)


if __name__ == "__main__":
    unittest.main()
