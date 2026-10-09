#!/usr/bin/env bash
# Submits one onboarding run with the local defaults (small model, small eval budget).
#   local/scripts/submit.sh [extra argo submit args...]
set -euo pipefail
REPO="${HF_REPO:-Qwen/Qwen2.5-0.5B-Instruct}"
REV="${HF_REVISION:-$(curl -fsS "https://huggingface.co/api/models/$REPO" | python3 -c 'import json,sys; print(json.load(sys.stdin)["sha"])')}"
VLLM="${VLLM_VERSION:-v0.31.0}"
argo submit -n model-onboarding --from workflowtemplate/model-onboarding \
  -p hf-repo="$REPO" -p hf-revision="$REV" -p vllm-version="$VLLM" \
  -p gpu-profile=rtx5090x1 -p traffic-profile=rag \
  -p license-allowlist="apache-2.0,mit" \
  -p lm-eval-tasks="ifeval,minerva_math500" \
  "$@"
