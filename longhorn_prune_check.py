#!/usr/bin/env python3
"""A Longhorn PVC must carry Argo CD's Prune=false (homelab#3328).

The `longhorn` StorageClass has reclaimPolicy Delete. When a PVC leaves git (a
revert, a rename, a bad edit), an Argo CD app with prune: true deletes the
claim, and Longhorn then deletes the volume with its data. So every rendered
PersistentVolumeClaim with storageClassName: longhorn needs

    metadata:
      annotations:
        argocd.argoproj.io/sync-options: Prune=false

alone or in a comma-separated list. A volume that may be lost says so, with a
reason that is visible in review:

        kustomize-validate/longhorn-prune-exempt: "cache, downloaded again"

Not judged: other StorageClasses, and a StatefulSet's volumeClaimTemplates (the
StatefulSet controller creates those claims, so they are not in the render).

    longhorn_prune_check.py --manifest rendered.yaml
    exit 0 protected, 1 unprotected (one ::error:: per claim), 2 unreadable input
"""
from __future__ import annotations

import argparse
import sys

import yaml

STORAGE_CLASS = "longhorn"
SYNC_OPTIONS = "argocd.argoproj.io/sync-options"
EXEMPT = "kustomize-validate/longhorn-prune-exempt"
MARK = "LONGHORN-PRUNE-COMPLETE"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True)
    a = ap.parse_args(argv)
    try:
        with open(a.manifest) as f:
            docs = [d for d in yaml.safe_load_all(f) if isinstance(d, dict)]
    except (OSError, yaml.YAMLError) as e:
        print(f"::error::longhorn-prune: cannot read rendered manifests ({e.__class__.__name__}: {e})")
        return 2

    checked = exempt = unprotected = 0
    for d in docs:
        if (d.get("kind") != "PersistentVolumeClaim"
                or (d.get("spec") or {}).get("storageClassName") != STORAGE_CLASS):
            continue
        checked += 1
        meta = d.get("metadata") or {}
        notes = meta.get("annotations") or {}
        ns = meta.get("namespace")
        who = f"PersistentVolumeClaim {ns + '/' if ns else ''}{meta.get('name')}"
        options = [o.strip() for o in str(notes.get(SYNC_OPTIONS) or "").split(",")]
        if "Prune=false" in options:
            continue
        reason = str(notes.get(EXEMPT) or "").strip()
        if reason:
            exempt += 1
            print(f"note: {who} may be pruned with its data: {reason}")
            continue
        unprotected += 1
        if EXEMPT in notes:
            print(f"::error::{who}: {EXEMPT} needs a reason as its value")
        else:
            print(f"::error::{who}: if it leaves git, Argo CD prunes it and Longhorn deletes the data. "
                  f"Add {SYNC_OPTIONS}: Prune=false to its own metadata.annotations, or, for data "
                  f"that may be lost, {EXEMPT}: \"<reason>\"")
    print(f"{MARK} checked={checked} exempt={exempt} unprotected={unprotected}")
    return 1 if unprotected else 0


if __name__ == "__main__":
    sys.exit(main())
