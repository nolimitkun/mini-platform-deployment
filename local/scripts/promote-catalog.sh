#!/usr/bin/env bash
# Local stand-in for the catalog half of gitops-promote: files the project registry
# change that points a catalog model at a run's prod release. The pipeline holds no
# registry credentials, so its promote-catalog step only records the change (workflow
# output catalog-change); this script, run on the host, files it as you.
#   local/scripts/promote-catalog.sh <workflow>
#
# The catalog is the registry's records: the change (PATCH /models/<model>, its
# deployment and servedModel) waits for the registry's approvers, and clients keep the
# previous release until it is published. Signing in: REGISTRY_TOKEN, or a device
# login whose link this prints (local/catalog_promote.py). REGISTRY_URL: the registry
# (default http://registry.test).
set -euo pipefail
WF=${1:?usage: promote-catalog.sh <workflow>}
NS=model-onboarding
PROFILE=mini-platform
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"

[[ "$(kubectl config current-context)" == "$PROFILE" ]] \
  || { echo "kubectl context is not $PROFILE; refusing" >&2; exit 1; }

TMP="$(mktemp -d)"
trap 'rm -f "$TMP/wf.json" "$TMP/change.json"; rmdir "$TMP"' EXIT

# Only a run that finished: its prod release was smoke-tested and marked prod.
kubectl -n "$NS" get workflow "$WF" -o json > "$TMP/wf.json"
python3 - "$TMP/wf.json" "$TMP/change.json" <<'PY'
import json, sys
wf = json.load(open(sys.argv[1]))
phase = wf["status"].get("phase")
if phase != "Succeeded":
    sys.exit(f"workflow is {phase}, not Succeeded: no catalog change to file")
params = {p["name"]: p.get("value") for p in wf["status"].get("outputs", {}).get("parameters", [])}
if not params.get("catalog-change"):
    sys.exit("the run has no catalog-change output (submitted without -p catalog-name=...)")
change = json.loads(params["catalog-change"])
if change.get("transaction") != wf["metadata"]["name"]:
    sys.exit("catalog-change belongs to another run")
json.dump(change, open(sys.argv[2], "w"))
PY

set +e
python3 "$ROOT/local/catalog_promote.py" "$TMP/change.json"
rc=$?
set -e
if [[ $rc == 3 ]]; then
  exit 0                                    # already points at this release
fi
exit "$rc"
