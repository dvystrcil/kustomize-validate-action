# kustomize-validate-action

Composite action: render every kustomization in the repo
(`kubectl kustomize`), schema-validate the output with
[kubeconform](https://github.com/yannh/kubeconform) (custom resources against
their real CRDs; see [CRD schemas](#crd-schemas)),
and check homelab's own D-013 coverage rule — every workload consuming
an InfisicalSecret-managed Secret must carry `reloader.stakater.com/auto`
on itself ([homelab#529](https://github.com/dvystrcil/homelab/issues/529)).

Born from an incident: a malformed `resources:` list (two entries folded
into one scalar by an indent-blind append) merged clean and **halted
ArgoCD reconciliation** for the app until repaired. `kustomize build`
on the PR would have gone red in seconds.

## Usage

```yaml
name: validate
on: [pull_request]
jobs:
  kustomize:
    runs-on: <repo>-runner        # or ubuntu-latest off-cluster
    steps:
      - uses: actions/checkout@v5
      - uses: dvystrcil/kustomize-validate-action@v1
```

Inputs: `paths` (space-separated kustomization dirs; default =
auto-discover, skipping `base/` since overlays reach them),
`kubeconform_flags` (e.g. `-skip SomeKind`). Every `-skip` given here is
merged with the action's own list into ONE `-skip`: kubeconform keeps only
the last one, so passing your own used to silently drop the action's
([#22](https://github.com/dvystrcil/kustomize-validate-action/issues/22)).

## CRD schemas

A custom resource is validated against the first schema found, in order
([#22](https://github.com/dvystrcil/kustomize-validate-action/issues/22)):

| # | source | covers |
|---|---|---|
| 1 | CRDs in the same render (or, for raw manifests, in the raw files) | a repo that ships its CRD, e.g. metallb's vendored `metallb-native.yaml`; a CRD upgrade is checked against the new CRD |
| 2 | `schemas/cluster/`, every CRD the homelab cluster serves | CRs whose CRD lives elsewhere: InfisicalSecret, ImageUpdater, SealedSecret, ... |
| 3 | kubeconform's built-in Kubernetes schemas | core kinds |
| 4 | the [datree CRDs catalog](https://github.com/datreeio/CRDs-catalog) | a CRD the cluster does not serve (last resort: a third party's snapshot, sometimes years old) |

1 and 2 are converted by `crd_schemas.py`, which follows the apiserver's
structural-schema rules: unknown fields under a schema'd object fail (as
`kubectl apply --validate=strict` does), `x-kubernetes-preserve-unknown-fields`
stays open, `nullable` allows null. datree's converter ignores
preserve-unknown-fields, which is why the action used to `-skip`
ImageUpdater, SealedSecret and InfisicalSecret; it no longer skips anything.
CEL rules (`x-kubernetes-validations`) are not checked offline.

**Refreshing `schemas/cluster/`** after installing or upgrading an operator:
`tools/refresh-cluster-schemas.sh` (current kube context, read-only
`get crd`), then a PR with the diff. Until then, a field added by the new
CRD version fails here as unknown, unless the repo ships that CRD itself.

## D-013 Reloader coverage check

Runs `reloader_coverage_check.py` (vendored in this repo — see its own
header) against each kustomization dir's own rendered output
(`--from-manifest`, no cluster access) — a Deployment/StatefulSet/CronJob
and the `InfisicalSecret` CR managing the Secret it consumes are expected
to live in the same repo, so this is fully self-contained per PR.

**Vendored, not fetched.** The checker's canonical source is
`dvystrcil/homelab`'s `bin/audit-reloader-coverage.py`
([homelab#529](https://github.com/dvystrcil/homelab/issues/529)) — but
that repo is private, and `raw.githubusercontent.com` 404s unauthenticated
requests to private-repo content (discovered live building this; wiring
GitHub App auth into every consuming repo's one-line `uses:` call was
judged not worth it for one small, stable script). **When homelab's
source changes, `reloader_coverage_check.py` here needs a manual sync.**

Exemptions aren't supported in this composite action (same private-repo
reason) — always treated as empty.

Only covers the kustomize-dir render pass, not the raw-manifest pass
below (repos without kustomize) — a Deployment and its InfisicalSecret
CR living in separate un-kustomized files isn't handled yet.

## D-012 VPA coverage check (pull requests only)

`vpa_coverage_check.py` (homelab#529 AC2). On a pull request the action also
renders the PR's **base** commit and fails for every Deployment/StatefulSet the
PR **adds or changes** that has no `VerticalPodAutoscaler` in the rendered
output targeting it (same namespace, kind and name):

| workload | judged? |
|---|---|
| added in this PR | yes |
| changed in this PR (any spec change) | yes |
| changed **only** in its container images (e.g. a Renovate pin bump) | no: a pin says nothing about sizing, and failing it on old debt would block every bump |
| untouched, or removed | no |

Untouched workloads aren't judged here **on purpose**. The weekly cluster-wide
audit (homelab `bin/audit-vpa-coverage.py`) owns inherited debt and is the
backstop for anything that slips past this check: direct pushes, repos without
this action, operator-generated workloads. Each uncovered workload is its own
key on that audit's rolling issue, so a *newly* uncovered one posts a comment.

The ArgoCD-destination cross-check the cluster audit does is dropped here: a
repo running this action is an ArgoCD app repo by construction. There are no
exemptions (homelab's `policy/vpa-exemptions.yaml` only exempts `kube-system`,
which no app repo renders). If the PR base can't be checked out, the check
fails closed; on `push` events it's skipped.

## VerticalPodAutoscaler safety shape

`vpa_safety_check.py` (#33). A VPA in `updateMode: InPlaceOrRecreate` resizes
running pods in place, so it must carry the pilot safety shape. The action
checks every rendered deployable root, on every event:

| `updateMode` | required |
|---|---|
| `InPlaceOrRecreate` | all five fields below |
| anything else (`Off`, `Initial`, `Recreate`, `Auto`) | nothing: not judged |

| # | field | rule | why |
|---|---|---|---|
| 1 | `spec.updatePolicy.minReplicas` | set | the updater's default of 2 silently skips a single-replica workload |
| 2 | `spec.resourcePolicy.containerPolicies[].controlledValues` | `RequestsOnly`, for **every** container of the target (its own entry, else the `"*"` entry) | the memory limit stays as written and protects the node; the default, `RequestsAndLimits`, scales the limit too |
| 3 | `minAllowed.memory`, `maxAllowed.memory`, and the target container's `resources.limits.memory` | all set, and `minAllowed.memory` < `maxAllowed.memory` < `limits.memory` | `maxAllowed` is the edge of the automation's authority and must sit below the limit |
| 4 | `maxAllowed.cpu` | set | no unbounded CPU request |
| 5 | the target's containers' `resizePolicy` | no `restartPolicy: RestartContainer` | that turns every resize into a restart |

The target (a `Deployment`, `StatefulSet` or `DaemonSet`) is looked up in the
**same render** by kind and name; an unset namespace on either side matches
any, as in the D-012 check. If the target isn't in the render, the check
**fails closed**: fields 3 and 5 can't be checked without it. Each error names
the VPA, the container and the missing field. A container whose containerPolicy (its own
entry, else `"*"`) has `mode: "Off"` is not resized by VPA and is exempt from
fields 2-5; field 1 still applies to the VPA. Test harnesses under `tests/`
and raw (non-kustomize) manifests aren't checked.

## Longhorn PVC prune protection

`longhorn_prune_check.py`
([homelab#3328](https://github.com/dvystrcil/homelab/issues/3328)). The
`longhorn` StorageClass has `reclaimPolicy: Delete`. When a PVC leaves git (a
revert, a rename, a bad edit), an Argo CD app with `prune: true` deletes the
claim, and Longhorn deletes the volume with its data. Every rendered
`PersistentVolumeClaim` with `storageClassName: longhorn` therefore needs one of
these annotations, on every event:

| annotation on the PVC | meaning |
|---|---|
| `argocd.argoproj.io/sync-options: Prune=false` | protected; a list such as `Prune=false,ServerSideApply=true` counts too |
| `kustomize-validate/longhorn-prune-exempt: "<reason>"` | the data may be lost; the reason is required and is printed in the log |

Not checked: other StorageClasses, a StatefulSet's `volumeClaimTemplates` (their
claims are not in the render), PVCs from Helm charts, raw (non-kustomize)
manifests, and test harnesses under `tests/`.

## What it deliberately does NOT do

**No `kubectl apply --dry-run=server`.** Server-side dry-run authorizes
with the same write verbs as a real apply, and CI runners hold a
read-only cluster grant on purpose. Full-schema + admission validation
happens laptop-side in the tooling that generates manifests
(e.g. homelab `bin/vpa-rollout.py`'s pre-push gate). The two tiers here
(structural render + offline schema against the real CRDs) catch the classes
that have actually bitten: malformed lists and silently-dropped fields.

## Releasing

Consumers pin `@v1`, so moving `v1` is the release to every one of them.
It happens on purpose, never on merge:

```sh
gh workflow run release.yaml --repo dvystrcil/kustomize-validate-action -f bump=patch
```

That creates the next `vX.Y.Z` with auto-generated release notes and moves
`v1` to the same commit (`.github/workflows/release.yaml`, via
`dvystrcil/release-action`). It refuses to run from any branch but `main`.
A `major` bump creates `v2` and leaves `v1` alone. To roll back,
`git tag -f v1 <previous sha> && git push --force origin refs/tags/v1`.

## License

Code is [MIT](LICENSE).
