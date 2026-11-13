#!/usr/bin/env bash
# Builds the patched vLLM runtime in the minikube docker and pushes it to
#   registry.internal/runtimes-patched/vllm-openai:<version>
# then checks it with the pipeline's own gate (CRITICAL with a fix -> fail).
#   local/scripts/build-runtime.sh v0.32.0
# Run with -p vllm-version=<version> -p vllm-image=registry.internal/runtimes-patched/vllm-openai
set -euo pipefail
VERSION=${1:?usage: build-runtime.sh <vllm version>}
HERE="$(cd "$(dirname "$0")" && pwd)"
IMG=registry.internal/runtimes-patched/vllm-openai:$VERSION
eval "$(minikube -p mini-platform docker-env)"
docker build --network host --build-arg VLLM_VERSION="$VERSION" -t "$IMG" "$HERE/../runtimes/vllm-openai"
docker run --rm --network host -v /var/run/docker.sock:/var/run/docker.sock aquasec/trivy:latest \
  image --quiet --scanners vuln --severity CRITICAL --ignore-unfixed --exit-code 1 "$IMG"
docker push "$IMG"
echo "pushed $IMG"
