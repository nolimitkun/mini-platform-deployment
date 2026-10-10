#!/usr/bin/env bash
# KServe LLMInferenceService stack for the local run. Idempotent.
#
# Same order and versions as KServe v0.21.0's own installer
# (hack/setup/quick-install/llmisvc-full-install-helm.sh + kserve-deps.env), minus
# its uninstall/reinstall paths and MetalLB (gateways are reached in-cluster).
# Then one Gateway per simulated cluster: gw-hprd, gw-prod (namespace kserve).
set -euo pipefail

CERT_MANAGER_VERSION=v1.17.0
GATEWAY_API_VERSION=v1.5.1
GIE_VERSION=v1.5.0
LLMD_ROUTER_VERSION=v0.10.0
ENVOY_GATEWAY_VERSION=v1.8.1
ENVOY_AI_GATEWAY_VERSION=v1.1.0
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

log "Envoy Gateway $ENVOY_GATEWAY_VERSION + Envoy AI Gateway $ENVOY_AI_GATEWAY_VERSION"
# Envoy Gateway's own CRDs only (the Gateway API ones are installed above)
helm show crds oci://docker.io/envoyproxy/gateway-helm --version "$ENVOY_GATEWAY_VERSION" \
  | python3 -c 'import sys,yaml; sys.stdout.write(yaml.safe_dump_all([d for d in yaml.safe_load_all(sys.stdin) if d and d["spec"]["group"]=="gateway.envoyproxy.io"]))' \
  | kubectl apply --server-side --force-conflicts -f -
AIEG=https://raw.githubusercontent.com/envoyproxy/ai-gateway/$ENVOY_AI_GATEWAY_VERSION
# No --wait here: with the InferencePool addon, Envoy Gateway cannot become ready until
# the AI Gateway chart below grants it list/watch on inferencepools (that ClusterRole
# ships in ai-gateway-helm, not in gateway-helm). Waited for after both are installed.
helm upgrade -i eg oci://docker.io/envoyproxy/gateway-helm --version "$ENVOY_GATEWAY_VERSION" \
  -n envoy-gateway-system --create-namespace --skip-crds \
  -f "$AIEG/manifests/envoy-gateway-values.yaml" \
  -f "$AIEG/examples/inference-pool/envoy-gateway-values-addon.yaml"
helm upgrade -i aieg-crd oci://docker.io/envoyproxy/ai-gateway-crds-helm --version "$ENVOY_AI_GATEWAY_VERSION" \
  -n envoy-ai-gateway-system --create-namespace
helm upgrade -i aieg oci://docker.io/envoyproxy/ai-gateway-helm --version "$ENVOY_AI_GATEWAY_VERSION" \
  -n envoy-ai-gateway-system --create-namespace
kubectl -n envoy-gateway-system rollout restart deploy/envoy-gateway
kubectl -n envoy-gateway-system rollout status deploy/envoy-gateway --timeout=300s
kubectl -n envoy-ai-gateway-system wait --timeout=180s deployment/ai-gateway-controller --for=condition=Available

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

log "GatewayClass + one Gateway per simulated cluster"
# ClusterIP envoy Services: no LoadBalancer in minikube, and the pipeline reaches the
# gateways from inside the cluster (a LoadBalancer Service never gets an address, so
# the Gateways would never be Programmed).
kubectl apply -f - <<EOF
apiVersion: gateway.envoyproxy.io/v1alpha1
kind: EnvoyProxy
metadata: {name: cluster-ip, namespace: envoy-gateway-system}
spec:
  provider:
    type: Kubernetes
    kubernetes:
      envoyService: {type: ClusterIP}
---
apiVersion: gateway.networking.k8s.io/v1
kind: GatewayClass
metadata: {name: envoy}
spec:
  controllerName: gateway.envoyproxy.io/gatewayclass-controller
  parametersRef:
    group: gateway.envoyproxy.io
    kind: EnvoyProxy
    name: cluster-ip
    namespace: envoy-gateway-system
EOF
for gw in gw-hprd gw-prod; do
  kubectl apply -f - <<EOF
apiVersion: gateway.networking.k8s.io/v1
kind: Gateway
metadata: {name: $gw, namespace: $KSERVE_NS}
spec:
  gatewayClassName: envoy
  listeners:
    - {name: http, protocol: HTTP, port: 80, allowedRoutes: {namespaces: {from: All}}}
  infrastructure:
    labels: {serving.kserve.io/gateway: $gw}
EOF
done
kubectl -n "$KSERVE_NS" wait --for=condition=Programmed gateway/gw-hprd gateway/gw-prod --timeout=300s
log "done"
