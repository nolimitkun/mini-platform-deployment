#!/usr/bin/env bash
# Files one onboarding request in the project registry, with the local defaults (small model).
#   local/scripts/submit.sh [--param NAME=VALUE ...] [--note TEXT]
#
# The registry is the only way to start a run: the request waits for the platform team and
# security, then the registry submits the WorkflowTemplate, runs the security and prod gates
# (decided in the portal's Onboarding tab, four-eyes) and files the release for the catalog.
# The pinned bundle carries the local run profile (local/render.py LOCAL_PARAMS: rtx5090x1,
# the patched runtime image, the small eval budget, free-gpu=true), so this names only the model.
#
# Environment:
#   HF_REPO          the model (default Qwen/Qwen2.5-0.5B-Instruct)
#   HF_REVISION      its commit (default: the repository's head, asked from huggingface.co)
#   VLLM_VERSION     the vLLM release (default v0.32.0)
#   BASELINE_CLASS   evaluation size class: xs < 4B, s 4-15B, m 15-70B, l 70-250B, xl > 250B
#                    (total parameters before quantization; default xs, the 0.5B's)
#   ONBOARDING_ID    the request's id (default: the repository's name and the revision's
#                    first 7 characters, lowercased)
#   EVAL_THINKING    on / off; on needs a larger EVAL_MAX_TOKENS than the default 4096
#   EVAL_MAX_TOKENS  the evaluation generation budget (bundle default 4096)
#   REGISTRY_URL, REGISTRY_TOKEN, KEYCLOAK_URL   see local/registry_client.py
#
# One GPU: the run scales model-prod to 0 after the security gate and gives the GPU back
# when it ends, its own prod release scaled to 0 (scripts/gpu_handover.py).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
REPO="${HF_REPO:-Qwen/Qwen2.5-0.5B-Instruct}"
REV="${HF_REVISION:-$(curl -fsS "https://huggingface.co/api/models/$REPO" | python3 -c 'import json,sys; print(json.load(sys.stdin)["sha"])')}"
VLLM="${VLLM_VERSION:-v0.32.0}"
BASELINE_CLASS="${BASELINE_CLASS:-xs}"
if [[ -z "${ONBOARDING_ID:-}" ]]; then
  name="$(tr 'A-Z._' 'a-z--' <<<"${REPO#*/}" | tr -cd 'a-z0-9-' | cut -c1-31 | sed 's/-*$//')"
  ONBOARDING_ID="${name}-${REV:0:7}"
fi
args=(--param "hf-repo=$REPO" --param "hf-revision=$REV" --param "vllm-version=$VLLM"
      --param "baseline-class=$BASELINE_CLASS")
[[ -n "${EVAL_THINKING:-}" ]] && args+=(--param "eval-thinking=$EVAL_THINKING")
[[ -n "${EVAL_MAX_TOKENS:-}" ]] && args+=(--param "eval-max-tokens=$EVAL_MAX_TOKENS")
exec python3 "$ROOT/local/registry_client.py" onboard --id "$ONBOARDING_ID" "${args[@]}" "$@"
