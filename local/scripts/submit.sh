#!/usr/bin/env bash
# Submits one onboarding run with the local defaults (small model, small eval budget).
#   local/scripts/submit.sh [extra argo submit args...]
set -euo pipefail
REPO="${HF_REPO:-Qwen/Qwen2.5-0.5B-Instruct}"
REV="${HF_REVISION:-$(curl -fsS "https://huggingface.co/api/models/$REPO" | python3 -c 'import json,sys; print(json.load(sys.stdin)["sha"])')}"
VLLM="${VLLM_VERSION:-v0.32.0}"
# The runtime repository: upstream, or the patched rebuild (local/scripts/build-runtime.sh)
VLLM_IMAGE="${VLLM_IMAGE:-registry.internal/runtimes-patched/vllm-openai}"
# Size class for the evaluation baselines (xs < 4B, s 4-15B, m 15-70B, l 70-250B, xl > 250B,
# total parameters before quantization); the 0.5B default is xs.
BASELINE_CLASS="${BASELINE_CLASS:-xs}"
# Evaluation generation budget: minerva_math500's CoT does not fit lm-eval's default 256
# tokens (a 27B scored 0/8 at 256, 7/8 at 4096). EVAL_THINKING=on needs a larger budget
# than the 27B's local max-model-len 8192 allows for math (6/8 answers empty at 6144).
# One GPU: tuning trials and the HPRD candidate need the GPU the prod release holds.
# deploy-prod brings prod back (the rendered manifest has replicas: 1); a run that stops
# earlier leaves prod at 0 until the next successful run or a manual scale.
# The original count is kept in an annotation: gitops-promote saves the release being
# replaced for rollback, and must not save this temporary 0.
for svc in $(kubectl -n model-prod get llminferenceservice -o name 2>/dev/null); do
  replicas="$(kubectl -n model-prod get "$svc" -o jsonpath='{.spec.replicas}')"
  [[ "$replicas" == 0 ]] && continue
  echo "single GPU: scaling $svc to 0 for this run (was ${replicas:-1})"
  kubectl -n model-prod annotate "$svc" --overwrite "onboarding.local/scaled-down-from=${replicas:-1}"
  kubectl -n model-prod patch "$svc" --type merge -p '{"spec":{"replicas":0}}'
done
argo submit -n model-onboarding --from workflowtemplate/model-onboarding \
  -p hf-repo="$REPO" -p hf-revision="$REV" -p vllm-version="$VLLM" -p vllm-image="$VLLM_IMAGE" \
  -p baseline-class="$BASELINE_CLASS" \
  -p gpu-profile=rtx5090x1 -p traffic-profile=rag \
  -p license-allowlist="apache-2.0,mit" \
  -p lm-eval-tasks="ifeval,minerva_math500" \
  -p eval-max-tokens="${EVAL_MAX_TOKENS:-4096}" -p eval-thinking="${EVAL_THINKING:-}" \
  "$@"
