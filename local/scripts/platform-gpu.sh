#!/usr/bin/env bash
# Lends the platform's single GPU to the onboarding pipeline, and gives it back.
#
#   platform-gpu.sh free     save + remove Argo CD auto-sync on the root app and the
#                            vllm app, scale the platform vLLM to 0 (frees nvidia.com/gpu)
#   platform-gpu.sh restore  put the saved sync policies back; selfHeal scales vLLM up
#
# The root app must be paused too: it renders the child Applications and would
# otherwise put the vllm app's automated sync policy straight back.
set -euo pipefail
PROFILE=mini-platform
[[ "$(kubectl config current-context)" == "$PROFILE" ]] \
  || { echo "kubectl context is not $PROFILE; refusing GPU changes" >&2; exit 1; }
ARGO_NS=argocd
APPS=(mini-platform mini-platform-vllm)   # root app first
PLATFORM_NS=mini-platform
SAVE="$(cd "$(dirname "$0")/.." && pwd)/build/argocd-syncpolicy"
mkdir -p "$SAVE"

case "${1:-}" in
  free)
    for app in "${APPS[@]}"; do
      if [[ ! -s "$SAVE/$app.json" ]]; then
        kubectl -n "$ARGO_NS" get application "$app" -o jsonpath='{.spec.syncPolicy}' > "$SAVE/$app.json"
      fi
      kubectl -n "$ARGO_NS" patch application "$app" --type json \
        -p '[{"op":"remove","path":"/spec/syncPolicy/automated"}]' 2>/dev/null || true
    done
    for d in $(kubectl -n "$PLATFORM_NS" get deploy -o name | grep -i vllm | grep -viE 'router|exporter'); do
      kubectl -n "$PLATFORM_NS" scale "$d" --replicas=0
    done
    echo "waiting for the GPU to be released..."
    for _ in $(seq 60); do
      used=$(kubectl get pods -A -o json | python3 -c 'import json,sys
n=0
for p in json.load(sys.stdin)["items"]:
    if p["status"].get("phase") in ("Running","Pending"):
        for c in p["spec"]["containers"]:
            n+=int(c.get("resources",{}).get("limits",{}).get("nvidia.com/gpu",0))
print(n)')
      [[ "$used" == 0 ]] && break
      sleep 5
    done
    echo "GPUs requested by running pods: $used"
    ;;
  restore)
    for app in "${APPS[@]}"; do
      [[ -s "$SAVE/$app.json" ]] || { echo "no saved policy for $app, skipping"; continue; }
      kubectl -n "$ARGO_NS" patch application "$app" --type merge \
        -p "{\"spec\":{\"syncPolicy\":$(cat "$SAVE/$app.json")}}"
      rm -f "$SAVE/$app.json"
    done
    echo "auto-sync restored; Argo CD self-heals the platform vLLM back"
    ;;
  *) echo "usage: $0 free|restore" >&2; exit 2 ;;
esac
