#!/usr/bin/env bash
# Removes everything setup.sh added and gives the GPU back to the platform.
set -euo pipefail
PROFILE=mini-platform
HERE="$(cd "$(dirname "$0")" && pwd)"
helm uninstall argo-workflows -n argo || true
# serving objects first, while the KServe controller can still run their finalizers
kubectl delete llminferenceservice --all -n model-hprd --ignore-not-found --wait=true || true
kubectl delete llminferenceservice --all -n model-prod --ignore-not-found --wait=true || true
kubectl delete namespace model-onboarding model-hprd model-prod onboarding-infra argo --ignore-not-found
kubectl delete clusterrole model-onboarding-gitops --ignore-not-found
kubectl delete pv onboarding-weights-rw onboarding-weights-ro-hprd onboarding-weights-ro-prod \
  vllm-compile-cache-hprd vllm-compile-cache-prod --ignore-not-found
# NAS stand-in data (/data/onboarding on the node) is kept: weights and compile caches.

# KServe LLMInferenceService stack (local/infra/kserve/install.sh), reverse order
helm uninstall kserve-runtime-configs kserve-llmisvc-resources kserve-llmisvc-crd -n kserve || true
kubectl delete gateway gw-hprd gw-prod -n kserve --ignore-not-found || true
kubectl delete gatewayclass envoy --ignore-not-found || true
kubectl delete envoyproxy cluster-ip -n envoy-gateway-system --ignore-not-found || true
helm uninstall aieg aieg-crd -n envoy-ai-gateway-system || true
helm uninstall eg -n envoy-gateway-system || true
kubectl delete -f https://github.com/kubernetes-sigs/lws/releases/download/v0.8.0/manifests.yaml --ignore-not-found || true
kubectl delete -f https://github.com/llm-d/llm-d-router/releases/download/v0.10.0/manifests.yaml --ignore-not-found || true
kubectl delete -f https://github.com/kubernetes-sigs/gateway-api-inference-extension/releases/download/v1.5.0/v1-manifests.yaml --ignore-not-found || true
kubectl get crd -o name | grep -E '\.gateway\.envoyproxy\.io$|aigateway\.envoyproxy\.io$' | xargs -r kubectl delete || true
kubectl delete -f https://github.com/kubernetes-sigs/gateway-api/releases/download/v1.5.1/standard-install.yaml --ignore-not-found || true
helm uninstall cert-manager -n cert-manager || true
kubectl delete namespace kserve envoy-gateway-system envoy-ai-gateway-system cert-manager lws-system --ignore-not-found
corefile="$(kubectl -n kube-system get configmap coredns -o jsonpath='{.data.Corefile}')"
cleaned="$(printf '%s\n' "$corefile" | grep -vE 'rewrite name (minio|registry|model-registry|judge-model)\.internal ')"
if [[ "$cleaned" != "$corefile" ]]; then
  kubectl -n kube-system patch configmap coredns --type merge \
    -p "$(python3 -c 'import json,sys; print(json.dumps({"data":{"Corefile":sys.stdin.read()}}))' <<<"$cleaned")"
  kubectl -n kube-system rollout restart deployment/coredns
fi
minikube -p "$PROFILE" ssh -- "grep -v ' registry.internal\$' /etc/hosts > /tmp/hosts.new; sudo sh -c 'cat /tmp/hosts.new > /etc/hosts'; sudo rm -rf /etc/docker/certs.d/registry.internal"
# MinIO buckets argo-artifacts / model-store / model-onboarding are left in place (results); remove by hand if wanted.
"$HERE/platform-gpu.sh" restore
