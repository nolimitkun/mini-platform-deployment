#!/usr/bin/env bash
# Local stand-in for the catalog half of gitops-promote: opens the platform PR that points
# a catalog model at a run's prod release. The pipeline holds no GitHub credentials
# locally, so its promote-catalog step only records the change (workflow output
# catalog-change); this script, run on the host with your git and gh logins, opens the PR.
#   local/scripts/promote-catalog.sh <workflow>
#
# DEPLOY_REPO: checkout of mini-platform-deployment (default: a sibling of this repo).
# The PR is made from a temporary worktree on a new branch from origin/main, so the
# checkout's own branch and working tree are left alone. Clients keep the previous
# release until the PR is merged and Argo CD has synced it.
set -euo pipefail
WF=${1:?usage: promote-catalog.sh <workflow>}
NS=model-onboarding
PROFILE=mini-platform
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
DEPLOY_REPO="${DEPLOY_REPO:-$ROOT/../mini-platform-deployment}"
[[ "$(kubectl config current-context)" == "$PROFILE" ]] \
  || { echo "kubectl context is not $PROFILE; refusing" >&2; exit 1; }
git -C "$DEPLOY_REPO" rev-parse --is-inside-work-tree >/dev/null 2>&1 \
  || { echo "DEPLOY_REPO is not a git checkout: $DEPLOY_REPO" >&2; exit 1; }

TMP="$(mktemp -d)"
cleanup() {
  git -C "$DEPLOY_REPO" worktree remove --force "$TMP/repo" >/dev/null 2>&1 || true
  rm -rf "$TMP"
}
trap cleanup EXIT

# Only a run that finished: its prod release was smoke-tested and marked prod.
kubectl -n "$NS" get workflow "$WF" -o json > "$TMP/wf.json"
python3 - "$TMP/wf.json" "$TMP/change.json" <<'PY'
import json, sys
wf = json.load(open(sys.argv[1]))
phase = wf["status"].get("phase")
if phase != "Succeeded":
    sys.exit(f"workflow is {phase}, not Succeeded: no catalog change to open")
params = {p["name"]: p.get("value") for p in wf["status"].get("outputs", {}).get("parameters", [])}
if not params.get("catalog-change"):
    sys.exit("the run has no catalog-change output (submitted without -p catalog-name=...)")
change = json.loads(params["catalog-change"])
if change.get("transaction") != wf["metadata"]["name"]:
    sys.exit("catalog-change belongs to another run")
json.dump(change, open(sys.argv[2], "w"))
PY
read -r MODEL DEPLOYMENT SERVED < <(python3 -c 'import json,sys; c=json.load(open(sys.argv[1])); print(c["catalog"], c["deployment"], c["servedModel"])' "$TMP/change.json")

BRANCH="catalog/$MODEL-$WF"
git -C "$DEPLOY_REPO" fetch -q origin main
git -C "$DEPLOY_REPO" worktree add -q -b "$BRANCH" "$TMP/repo" origin/main
cd "$TMP/repo"
set +e
python3 "$ROOT/local/catalog_promote.py" catalog/models.yaml "$TMP/change.json"
rc=$?
set -e
if [[ $rc == 3 ]]; then
  git -C "$DEPLOY_REPO" worktree remove --force "$TMP/repo"
  git -C "$DEPLOY_REPO" branch -q -D "$BRANCH"
  exit 0
fi
[[ $rc == 0 ]] || exit "$rc"
python3 scripts/gen-catalog.py
git add -A
git commit -q -m "catalog: $MODEL -> $DEPLOYMENT

Release of the model onboarding pipeline run $WF (prod, smoke-tested).
servedModel: $SERVED"
git push -q -u origin "$BRANCH"
gh pr create --base main --head "$BRANCH" --title "catalog: $MODEL -> $DEPLOYMENT" --body "Points catalog model \`$MODEL\` at the prod release of onboarding run \`$WF\`.

- deployment: \`$DEPLOYMENT\`
- servedModel: \`$SERVED\`

Opened by \`local/scripts/promote-catalog.sh\` from the run's \`catalog-change\` output. Clients keep calling \`$MODEL\` and move to the new release once this is merged and synced."
