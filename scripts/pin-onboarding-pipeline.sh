#!/usr/bin/env bash
# Pin the model onboarding pipeline the platform runs at one commit of
# model-onboarding-pipeline: renders its template there (local/render.py, with the
# local deviations and the tool image digests setup.sh pushed) into
# minikube/gitops/model-onboarding/files/pipeline.yaml, which the model-onboarding
# application deploys. Commit the result and open a PR, as for an image bump.
#
#   scripts/pin-onboarding-pipeline.sh <commit> [<pipeline checkout>]
#
# <pipeline checkout> defaults to ../model-onboarding-pipeline next to this repo. The
# commit is rendered from a clean worktree of it; its local/build/tool-images.json
# (written by setup.sh when it builds the tool images) pins the images.
#
# The template carries annotation onboarding.mini-platform/pipeline-commit=<commit>:
# the project registry shows it and records it on each run. The script ConfigMaps are
# content-hashed and immutable; they are never pruned, so the runs submitted from an
# older pin keep theirs.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
COMMIT_ARG="${1:?usage: $0 <commit> [<pipeline checkout>]}"
PIPELINE="$(cd "${2:-$ROOT/../model-onboarding-pipeline}" && pwd)"
OUT="$ROOT/minikube/gitops/model-onboarding/files/pipeline.yaml"
NAMESPACE=model-onboarding
PY="$PIPELINE/.venv/bin/python"
[[ -x "$PY" ]] || PY=python3

COMMIT="$(git -C "$PIPELINE" rev-parse --verify "$COMMIT_ARG^{commit}")"
LOCK="$PIPELINE/local/build/tool-images.json"
[[ -f "$LOCK" ]] || { echo "no $LOCK: run the pipeline's local/scripts/setup.sh (it builds and pins the tool images)" >&2; exit 1; }

WT="$(mktemp -d "${TMPDIR:-/tmp}/pin-onboarding.XXXXXX")"
cleanup() { git -C "$PIPELINE" worktree remove --force "$WT" >/dev/null 2>&1 || true; }
trap cleanup EXIT
git -C "$PIPELINE" worktree add --detach "$WT" "$COMMIT" >/dev/null
mkdir -p "$WT/local/build"
cp "$LOCK" "$WT/local/build/tool-images.json"
PIPELINE_COMMIT="$COMMIT" "$PY" "$WT/local/render.py" >/dev/null

"$PY" - "$WT/local/build/onboarding.yaml" "$OUT" "$COMMIT" "$NAMESPACE" <<'PYEOF'
import sys
import yaml

src, out, commit, namespace = sys.argv[1:]
docs = [d for d in yaml.safe_load_all(open(src)) if d]
cluster_scoped = {"Namespace", "ClusterRole", "ClusterRoleBinding", "ClusterWorkflowTemplate"}
for d in docs:
    meta = d["metadata"]
    if d["kind"] not in cluster_scoped:
        meta["namespace"] = namespace
    if d["kind"] == "WorkflowTemplate":
        got = (meta.get("annotations") or {}).get("onboarding.mini-platform/pipeline-commit")
        if got != commit:
            sys.exit(f"render stamped {got!r}, not {commit}")
    if d["kind"] == "ConfigMap" and d.get("immutable"):
        # runs submitted from an older pin still mount their scripts
        meta.setdefault("annotations", {})["argocd.argoproj.io/sync-options"] = "Prune=false"
header = (f"# model-onboarding-pipeline at {commit}, rendered by its local/render.py.\n"
          "# Written by scripts/pin-onboarding-pipeline.sh: don't edit by hand.\n")
with open(out, "w") as f:
    f.write(header)
    yaml.safe_dump_all(docs, f, sort_keys=False, width=10_000)
print(f"{out}: {len(docs)} objects, pipeline {commit[:12]}")
PYEOF
