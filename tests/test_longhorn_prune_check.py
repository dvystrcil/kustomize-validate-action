#!/usr/bin/env python3
"""A Longhorn PVC must carry Prune=false, or an exemption with a reason.

The `longhorn` StorageClass has reclaimPolicy Delete, so a claim that leaves
git is pruned by Argo CD and its volume is deleted with the data.
"""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "longhorn_prune_check.py"
FIXTURES = HERE / "fixtures" / "longhorn-prune"


def run(path: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), "--manifest", str(path)],
                          capture_output=True, text=True)


class TestLonghornPrune(unittest.TestCase):
    def passes(self, name: str, marker: str):
        r = run(FIXTURES / name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("::error::", r.stdout)
        self.assertIn(marker, r.stdout)

    def fails(self, name: str, phrase: str):
        r = run(FIXTURES / name)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("::error::PersistentVolumeClaim fixture-ns/app-data", r.stdout)
        self.assertIn(phrase, r.stdout)
        self.assertIn("LONGHORN-PRUNE-COMPLETE checked=1 exempt=0 unprotected=1", r.stdout)

    def test_missing_annotation_fails(self):
        self.fails("unprotected.yaml", "argocd.argoproj.io/sync-options: Prune=false")

    def test_prune_false_passes(self):
        self.passes("protected.yaml", "checked=1 exempt=0 unprotected=0")

    def test_prune_false_in_a_list_passes(self):
        self.passes("protected-in-list.yaml", "checked=1 exempt=0 unprotected=0")

    def test_option_must_match_whole(self):
        self.fails("lookalike-value.yaml", "Prune=false")

    def test_another_storage_class_is_not_judged(self):
        self.passes("other-class.yaml", "checked=0 exempt=0 unprotected=0")

    def test_exemption_with_a_reason_passes_and_is_printed(self):
        self.passes("exempt.yaml", "cache: the app downloads it again")

    def test_exemption_without_a_reason_fails(self):
        self.fails("exempt-no-reason.yaml", "needs a reason")

    def test_unreadable_manifest_is_not_a_pass(self):
        self.assertEqual(run(FIXTURES / "no-such-file.yaml").returncode, 2)


if __name__ == "__main__":
    unittest.main()
