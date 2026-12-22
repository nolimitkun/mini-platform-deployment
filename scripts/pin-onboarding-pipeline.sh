#!/usr/bin/env bash
# Pin the model onboarding pipeline the platform runs at one commit of this repo:
# renders model-onboarding-pipeline/ at that commit (its local/render.py, with the
# local deviations and the tool image digests setup.sh pushed) into
# minikube/gitops/model-onboarding/files/pipeline.yaml, which the model-onboarding
# application deploys. Commit the result and open a PR, as for an image bump.
#
#   scripts/pin-onboarding-pipeline.sh [<commit>]
#
# <commit> defaults to origin/main and must be on it: PRs are squash-merged, so a
# branch commit would leave the template stamped with a commit main never has.
# Change the pipeline in one PR, then pin the merged commit in the next. The commit
# is rendered from a clean worktree; model-onboarding-pipeline/local/build/
# tool-images.json in this checkout (written by setup.sh when it builds the tool
# images, git-ignored) pins the images.
#
# The template carries annotation onboarding.mini-platform/pipeline-commit=
# <owner>/<repo>@<commit> (the repo from origin's GitHub URL): the project registry
# shows it, links it to that repo and records it on each run. The script ConfigMaps are
# content-hashed and immutable; they are never pruned, so the runs submitted from an
# older pin keep theirs.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PIPELINE="$ROOT/model-onboarding-pipeline"
OUT="$ROOT/minikube/gitops/model-onboarding/files/pipeline.yaml"
NAMESPACE=model-onboarding
PY="$PIPELINE/.venv/bin/python"
[[ -x "$PY" ]] || PY=python3

COMMIT="$(git -C "$ROOT" rev-parse --verify "${1:-origin/main}^{commit}")"
git -C "$ROOT" merge-base --is-ancestor "$COMMIT" origin/main \
  || { echo "$COMMIT is not on origin/main: merge the pipeline change first, then pin it (git fetch if it just merged)" >&2; exit 1; }
git -C "$ROOT" cat-file -e "$COMMIT:model-onboarding-pipeline/local/render.py" 2>/dev/null \
  || { echo "$COMMIT has no model-onboarding-pipeline/: it predates the pipeline's move into this repo" >&2; exit 1; }
REPO="$(git -C "$ROOT" remote get-url origin | sed -E 's#^(https://github\.com/|git@github\.com:|ssh://git@github\.com/)##; s#\.git/?$##; s#/$##')"
[[ "$REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || { echo "origin is not a GitHub repo ($REPO): the registry links the pinned commit there" >&2; exit 1; }
STAMP="$REPO@$COMMIT"
LOCK="$PIPELINE/local/build/tool-images.json"
[[ -f "$LOCK" ]] || { echo "no $LOCK: run model-onboarding-pipeline/local/scripts/setup.sh (it builds and pins the tool images)" >&2; exit 1; }

WT="$(mktemp -d "${TMPDIR:-/tmp}/pin-onboarding.XXXXXX")"
cleanup() { git -C "$ROOT" worktree remove --force "$WT" >/dev/null 2>&1 || true; }
trap cleanup EXIT
git -C "$ROOT" worktree add --detach "$WT" "$COMMIT" >/dev/null
mkdir -p "$WT/model-onboarding-pipeline/local/build"
cp "$LOCK" "$WT/model-onboarding-pipeline/local/build/tool-images.json"
PIPELINE_COMMIT="$STAMP" "$PY" "$WT/model-onboarding-pipeline/local/render.py" >/dev/null

"$PY" - "$WT/model-onboarding-pipeline/local/build/onboarding.yaml" "$OUT" "$STAMP" "$NAMESPACE" <<'PYEOF'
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
header = (f"# model-onboarding-pipeline/ at {commit}, rendered by its local/render.py.\n"
          "# Written by scripts/pin-onboarding-pipeline.sh: don't edit by hand.\n")
with open(out, "w") as f:
    f.write(header)
    yaml.safe_dump_all(docs, f, sort_keys=False, width=10_000)
print(f"{out}: {len(docs)} objects, pipeline {commit}")
PYEOF
