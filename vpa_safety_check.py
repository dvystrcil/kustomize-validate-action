#!/usr/bin/env python3
"""An InPlaceOrRecreate VPA must carry the pilot safety shape (#33).

A VerticalPodAutoscaler in updateMode InPlaceOrRecreate resizes running pods
through the `resize` subresource. Without bounds that is an unattended change
to a live pod's memory, so every such VPA must have, for each container of its
target workload:

  1. spec.updatePolicy.minReplicas set -- the updater's default of 2 skips a
     single-replica workload SILENTLY;
  2. a containerPolicies[] entry (its own name, else the "*" default) with
     controlledValues: RequestsOnly -- the memory limit stays as written and
     protects the node (the VPA default, RequestsAndLimits, scales it too);
  3. minAllowed.memory < maxAllowed.memory < the container's limits.memory --
     maxAllowed is the edge of the automation's authority, and must sit below
     the limit that protects the node;
  4. maxAllowed.cpu set -- no unbounded CPU request;
  5. no resizePolicy with restartPolicy: RestartContainer -- that would turn
     every resize into a restart.

A container whose resolved containerPolicy (own entry, else "*") has
mode: "Off" is not resized by VPA and is exempt from 2-5; element 1 still
applies to the VPA. Any other updateMode is not judged. The target (Deployment, StatefulSet or
DaemonSet) is looked up in the SAME render, same kind and name; an unset
namespace on either side matches any, as in vpa_coverage_check.py. A target
that is not in the render FAILS CLOSED: elements 3 and 5 cannot be checked
without it.

    vpa_safety_check.py --manifest rendered.yaml
    exit 0 safe, 1 unsafe (one ::error:: per problem), 2 unreadable input
"""
from __future__ import annotations

import argparse
import re
import sys
from decimal import Decimal, InvalidOperation

import yaml

MODE = "InPlaceOrRecreate"
TARGET_KINDS = ("Deployment", "StatefulSet", "DaemonSet")
MARK = "VPA-SAFETY-COMPLETE"

_SUFFIX = {
    "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "Pi": 2**50, "Ei": 2**60,
    "n": Decimal("1e-9"), "u": Decimal("1e-6"), "m": Decimal("1e-3"), "": 1,
    "k": 10**3, "M": 10**6, "G": 10**9, "T": 10**12, "P": 10**15, "E": 10**18,
}
_QTY = re.compile(r"^([+-]?[0-9.]+(?:[eE][+-]?[0-9]+)?)(Ki|Mi|Gi|Ti|Pi|Ei|n|u|m|k|M|G|T|P|E|)$")


def quantity(v) -> Decimal:
    """A Kubernetes resource quantity as a number. Raises ValueError."""
    m = _QTY.match(str(v).strip())
    if not m:
        raise ValueError(f"not a quantity: {v!r}")
    try:
        return Decimal(m.group(1)) * Decimal(_SUFFIX[m.group(2)])
    except InvalidOperation as e:
        raise ValueError(f"not a quantity: {v!r}") from e


def parse(text: str) -> list[dict]:
    return [d for d in yaml.safe_load_all(text or "") if isinstance(d, dict)]


def _ns(d: dict) -> str:
    return (d.get("metadata") or {}).get("namespace") or ""


def _name(d: dict) -> str:
    return (d.get("metadata") or {}).get("name") or ""


def _target(vpa: dict, docs: list[dict]) -> dict | None:
    ref = (vpa.get("spec") or {}).get("targetRef") or {}
    ns = _ns(vpa)
    for d in docs:
        if (d.get("kind") in TARGET_KINDS and d.get("kind") == ref.get("kind")
                and _name(d) == ref.get("name")
                and (not ns or not _ns(d) or ns == _ns(d))):
            return d
    return None


def _policy(pols: list, container: str) -> dict | None:
    """VPA semantics: the container's own entry, else the "*" default."""
    own = [p for p in pols if isinstance(p, dict) and p.get("containerName") == container]
    star = [p for p in pols if isinstance(p, dict) and p.get("containerName") == "*"]
    return (own or star or [None])[0]


def _check_container(c: dict, pol: dict | None) -> list[str]:
    out = []
    if pol is None:
        return ["has no containerPolicies entry (by name or \"*\"); it needs one with "
                "controlledValues: RequestsOnly, minAllowed.memory, maxAllowed.memory and maxAllowed.cpu"]
    if pol.get("controlledValues") != "RequestsOnly":
        got = pol.get("controlledValues") or "unset, i.e. RequestsAndLimits"
        out.append(f"needs controlledValues: RequestsOnly (got {got})")
    lo = (pol.get("minAllowed") or {}).get("memory")
    hi_all = pol.get("maxAllowed") or {}
    hi = hi_all.get("memory")
    limit = ((c.get("resources") or {}).get("limits") or {}).get("memory")
    if lo is None:
        out.append("needs minAllowed.memory")
    if hi is None:
        out.append("needs maxAllowed.memory")
    if limit is None:
        out.append("needs resources.limits.memory in the target workload (maxAllowed.memory must sit below it)")
    try:
        if lo is not None and hi is not None and not quantity(lo) < quantity(hi):
            out.append(f"needs minAllowed.memory ({lo}) below maxAllowed.memory ({hi})")
        if hi is not None and limit is not None and not quantity(hi) < quantity(limit):
            out.append(f"needs maxAllowed.memory ({hi}) below the container's limits.memory ({limit})")
    except ValueError as e:
        out.append(f"has an unreadable memory quantity ({e})")
    if hi_all.get("cpu") is None:
        out.append("needs maxAllowed.cpu")
    for rp in c.get("resizePolicy") or []:
        if isinstance(rp, dict) and rp.get("restartPolicy") == "RestartContainer":
            out.append(f"sets resizePolicy {rp.get('resourceName')} restartPolicy: RestartContainer "
                       f"(every in-place resize would restart it)")
    return out


def problems(docs: list[dict]) -> list[str]:
    """One message per problem, each naming the VPA (and container)."""
    return [f"{who}{msg}" for who, msg in _problems(docs)]


def _problems(docs: list[dict]) -> list[tuple[str, str]]:
    out = []
    for vpa in docs:
        if vpa.get("kind") != "VerticalPodAutoscaler":
            continue
        spec = vpa.get("spec") or {}
        up = spec.get("updatePolicy") or {}
        if up.get("updateMode") != MODE:
            continue
        who = f"VerticalPodAutoscaler {_ns(vpa) + '/' if _ns(vpa) else ''}{_name(vpa)}"
        if up.get("minReplicas") is None:
            out.append((who, f": needs updatePolicy.minReplicas (the updater's default of 2 "
                       f"silently skips a single-replica workload)"))
        target = _target(vpa, docs)
        if target is None:
            ref = spec.get("targetRef") or {}
            out.append((who, f": its target {ref.get('kind')} {ref.get('name')} is not in this render, "
                       f"so its containers' limits and resizePolicy cannot be checked (fails closed)"))
            continue
        pols = (spec.get("resourcePolicy") or {}).get("containerPolicies") or []
        pod = ((target.get("spec") or {}).get("template") or {}).get("spec") or {}
        for c in pod.get("containers") or []:
            if not isinstance(c, dict):
                continue
            pol = _policy(pols, c.get("name"))
            if pol is not None and pol.get("mode") == "Off":
                continue  # VPA does not resize it: elements 2-5 do not apply
            for p in _check_container(c, pol):
                out.append((who, f", container {c.get('name')}: {p}"))
    return out


def _count(docs: list[dict]) -> int:
    return sum(1 for d in docs if d.get("kind") == "VerticalPodAutoscaler"
               and ((d.get("spec") or {}).get("updatePolicy") or {}).get("updateMode") == MODE)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True)
    a = ap.parse_args(argv)
    try:
        docs = parse(open(a.manifest).read())
    except (OSError, yaml.YAMLError) as e:
        print(f"::error::vpa-safety: cannot read rendered manifests ({e.__class__.__name__}: {e})")
        return 2
    found = _problems(docs)
    for who, msg in found:
        print(f"::error::{who}{msg}. InPlaceOrRecreate needs the pilot safety shape "
              f"(README: VerticalPodAutoscaler safety shape).")
    unsafe = len({who for who, _ in found})
    print(f"{MARK} checked={_count(docs)} unsafe={unsafe}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
