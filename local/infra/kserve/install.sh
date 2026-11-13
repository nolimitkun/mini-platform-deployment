#!/usr/bin/env bash
# KServe LLMInferenceService stack for the local run. Idempotent.
#
# Same order and versions as KServe v0.21.0's own installer
# (hack/setup/quick-install/llmisvc-full-install-helm.sh + kserve-deps.env), minus
# its uninstall/reinstall paths, MetalLB and its gateway (Envoy Gateway + Envoy AI
# Gateway): every LLMInferenceService attaches its route to the platform's
# agentgateway (mini-platform/agentgateway-proxy, Gateway API inference extension
# on), which also picks the pod through the InferencePool's endpoint picker.
set -euo pipefail

CERT_MANAGER_VERSION=v1.17.0
GATEWAY_API_VERSION=v1.5.1
GIE_VERSION=v1.5.0
LLMD_ROUTER_VERSION=v0.10.0
LWS_VERSION=v0.8.0
KSERVE_VERSION=v0.21.0
KSERVE_NS=kserve

log() { printf '\n== %s\n' "$*"; }
crds() { for c in "$@"; do kubectl wait --for=condition=Established --timeout=120s "crd/$c"; done; }

log "cert-manager $CERT_MANAGER_VERSION"
helm repo add jetstack https://charts.jetstack.io --force-update >/dev/null
helm upgrade -i cert-manager jetstack/cert-manager -n cert-manager --create-namespace \
  --version "$CERT_MANAGER_VERSION" --set crds.enabled=true --wait

log "Gateway API CRDs $GATEWAY_API_VERSION"
kubectl apply --server-side -f "https://github.com/kubernetes-sigs/gateway-api/releases/download/$GATEWAY_API_VERSION/standard-install.yaml"
crds gateways.gateway.networking.k8s.io gatewayclasses.gateway.networking.k8s.io httproutes.gateway.networking.k8s.io

log "Inference extension CRDs (GIE $GIE_VERSION, llm-d-router $LLMD_ROUTER_VERSION)"
kubectl apply --server-side -f "https://github.com/kubernetes-sigs/gateway-api-inference-extension/releases/download/$GIE_VERSION/v1-manifests.yaml"
kubectl apply --server-side -f "https://github.com/llm-d/llm-d-router/releases/download/$LLMD_ROUTER_VERSION/manifests.yaml"
crds inferencepools.inference.networking.k8s.io inferenceobjectives.llm-d.ai inferencemodelrewrites.llm-d.ai

log "LWS $LWS_VERSION"
kubectl apply --server-side -f "https://github.com/kubernetes-sigs/lws/releases/download/$LWS_VERSION/manifests.yaml"
kubectl -n lws-system rollout status deploy/lws-controller-manager --timeout=180s

log "KServe $KSERVE_VERSION (LLMInferenceService only)"
# The v0.21.0 release published no v0.21.0 charts (ghcr and the release assets only
# have -rc1 names), so the charts come from the v0.21.0 git tag, which is what the
# official installer does with USE_LOCAL_CHARTS. Images: kserve.version=v0.21.0.
SRC="$(dirname "$0")/../../build/kserve-$KSERVE_VERSION"
[ -d "$SRC/charts" ] || git clone -q --depth 1 --branch "$KSERVE_VERSION" https://github.com/kserve/kserve.git "$SRC"
CHARTS="$SRC/charts"
helm upgrade -i kserve-llmisvc-crd "$CHARTS/kserve-llmisvc-crd" \
  -n "$KSERVE_NS" --create-namespace --wait
# The resources chart also ships the GIE / llm-d CRDs applied above (same versions):
# hand them to the release (upstream calls adopt_existing_crds_for_release, which the
# v0.21.0 installer never defines).
for crd in inferencepools.inference.networking.k8s.io inferenceobjectives.llm-d.ai inferencemodelrewrites.llm-d.ai; do
  kubectl label crd "$crd" app.kubernetes.io/managed-by=Helm --overwrite
  kubectl annotate crd "$crd" meta.helm.sh/release-name=kserve-llmisvc-resources \
    meta.helm.sh/release-namespace="$KSERVE_NS" --overwrite
done
helm upgrade -i kserve-llmisvc-resources "$CHARTS/kserve-llmisvc-resources" \
  -n "$KSERVE_NS" --set kserve.version="$KSERVE_VERSION" --wait
kubectl -n "$KSERVE_NS" wait --for=condition=Ready certificate/llmisvc-serving-cert --timeout=180s
# as upstream: restart so the controller picks up the issued cert, then wait until the
# webhook Service has endpoints (the config chart below goes through that webhook)
kubectl -n "$KSERVE_NS" rollout restart deploy/llmisvc-controller-manager
kubectl -n "$KSERVE_NS" rollout status deploy/llmisvc-controller-manager --timeout=300s
kubectl -n "$KSERVE_NS" wait --for=jsonpath='{.subsets[0].addresses}' endpoints/llmisvc-webhook-server-service --timeout=120s
# the first calls to a freshly started webhook can time out: retry (upstream retries too).
# Installed once only: the webhook normalises fields (cpu quantities) that Helm 4's
# server-side apply then reports as conflicts on every upgrade.
helm status kserve-runtime-configs -n "$KSERVE_NS" >/dev/null 2>&1 ||
for attempt in 1 2 3; do
  helm upgrade -i kserve-runtime-configs "$CHARTS/kserve-runtime-configs" \
    -n "$KSERVE_NS" --set kserve.version="$KSERVE_VERSION" \
    --set kserve.servingruntime.enabled=false --set kserve.llmisvcConfigs.enabled=true --wait && break
  [ "$attempt" = 3 ] && exit 1
  sleep 15
done

log "done"
