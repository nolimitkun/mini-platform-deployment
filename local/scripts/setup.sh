#!/usr/bin/env bash
# Brings up everything the pipeline needs on the mini-platform minikube profile.
# Idempotent: safe to re-run after any partial failure.
#
#   local/scripts/setup.sh [--skip-images]
#
# Prerequisites: minikube profile mini-platform running, the platform GPU freed
# (local/scripts/platform-gpu.sh free), kubectl context = mini-platform.
set -euo pipefail

PROFILE=mini-platform
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
LOCAL="$ROOT/local"
BUILD="$LOCAL/build"
CA="$BUILD/ca"
INFRA_NS=onboarding-infra
WF_NS=model-onboarding
PLATFORM_NS=mini-platform
PY="$ROOT/.venv/bin/python"
SKIP_IMAGES=false
[[ "${1:-}" == "--skip-images" ]] && SKIP_IMAGES=true

log() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }

[[ "$(kubectl config current-context)" == "$PROFILE" ]] || { echo "kubectl context is not $PROFILE" >&2; exit 1; }
mkdir -p "$BUILD" "$CA"

# ------------------------------------------------------------------ 1. local CA
log "Local CA and server certificates"
if [[ ! -f "$CA/ca.crt" ]]; then
  openssl req -x509 -newkey rsa:2048 -nodes -days 365 -subj "/CN=onboarding-local-ca" \
    -keyout "$CA/ca.key" -out "$CA/ca.crt" 2>/dev/null
fi
for host in registry.internal model-registry.internal; do
  if [[ ! -f "$CA/$host.crt" ]]; then
    openssl req -newkey rsa:2048 -nodes -subj "/CN=$host" -keyout "$CA/$host.key" -out "$CA/$host.csr" 2>/dev/null
    openssl x509 -req -in "$CA/$host.csr" -CA "$CA/ca.crt" -CAkey "$CA/ca.key" -CAcreateserial -days 365 \
      -extfile <(printf "subjectAltName=DNS:%s" "$host") -out "$CA/$host.crt" 2>/dev/null
  fi
done

# ------------------------------------------------------------------ 2. namespaces, RBAC, infra
log "Namespaces, RBAC and stand-in services"
kubectl create namespace "$INFRA_NS" --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f "$LOCAL/infra/onboarding-rbac.yaml"
kubectl -n "$INFRA_NS" create secret tls registry-tls \
  --cert "$CA/registry.internal.crt" --key "$CA/registry.internal.key" --dry-run=client -o yaml | kubectl apply -f -
kubectl -n "$INFRA_NS" create secret tls model-registry-tls \
  --cert "$CA/model-registry.internal.crt" --key "$CA/model-registry.internal.key" --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f "$LOCAL/infra/registry.yaml" -f "$LOCAL/infra/stubs.yaml" -f "$LOCAL/infra/judge.yaml"
kubectl apply -k "$LOCAL/infra/model-registry"
kubectl apply -k "$LOCAL/infra/model-registry-ui"
# approval sensor identity + admission policy on approval-* records; read-only Argo UI
kubectl apply -f "$LOCAL/infra/approval-rbac.yaml" -f "$LOCAL/infra/argo-server-readonly.yaml"

# ------------------------------------------------------------------ 2b. serving stack + NAS
log "KServe LLMInferenceService stack (gateways gw-hprd / gw-prod)"
"$LOCAL/infra/kserve/install.sh"
log "Simulated NAS (hostPath) + compile caches"
minikube -p "$PROFILE" ssh -- "sudo mkdir -p /data/onboarding/weights /data/onboarding/vllm-cache-hprd /data/onboarding/vllm-cache-prod && sudo chmod 0777 /data/onboarding/vllm-cache-hprd /data/onboarding/vllm-cache-prod"
kubectl apply -f "$LOCAL/infra/weights-storage.yaml"
log "Tuning credentials: kubeconfig of onboarding-tuner (HPRD namespace only)"
for i in $(seq 1 30); do
  TOKEN="$(kubectl -n model-hprd get secret onboarding-tuner-token -o jsonpath='{.data.token}' 2>/dev/null | base64 -d)"
  [[ -n "$TOKEN" ]] && break; sleep 2
done
[[ -n "$TOKEN" ]] || { echo "onboarding-tuner token not issued" >&2; exit 1; }
KCA="$(kubectl -n model-hprd get secret onboarding-tuner-token -o jsonpath='{.data.ca\.crt}')"
cat > "$BUILD/hprd-tune-kubeconfig" <<EOF
apiVersion: v1
kind: Config
clusters: [{name: hprd, cluster: {server: "https://kubernetes.default.svc", certificate-authority-data: "$KCA"}}]
users: [{name: onboarding-tuner, user: {token: "$TOKEN"}}]
contexts: [{name: hprd, context: {cluster: hprd, user: onboarding-tuner, namespace: model-hprd}}]
current-context: hprd
EOF
kubectl -n "$WF_NS" create secret generic hprd-tune-kubeconfig --from-file=config="$BUILD/hprd-tune-kubeconfig" \
  --dry-run=client -o yaml | kubectl apply -f -

# ------------------------------------------------------------------ 3. DNS for *.internal
log "CoreDNS rewrites for *.internal"
declare -A REWRITES=(
  [minio.internal]="minio.$PLATFORM_NS.svc.cluster.local"
  [registry.internal]="registry.$INFRA_NS.svc.cluster.local"
  [model-registry.internal]="model-registry-tls.$INFRA_NS.svc.cluster.local"
  [judge-model.internal]="judge-model.$INFRA_NS.svc.cluster.local"
)
corefile="$(kubectl -n kube-system get configmap coredns -o jsonpath='{.data.Corefile}')"
patched="$corefile"
for name in "${!REWRITES[@]}"; do
  rule="rewrite name $name ${REWRITES[$name]}"
  [[ "$patched" == *"$rule"* ]] && continue
  patched="$(printf '%s\n' "$patched" | awk -v rule="    $rule" '{ print } !done && /^\.:53 \{/ { print rule; done = 1 }')"
done
if [[ "$patched" != "$corefile" ]]; then
  kubectl -n kube-system patch configmap coredns --type merge \
    -p "$(python3 -c 'import json,sys; print(json.dumps({"data":{"Corefile":sys.stdin.read()}}))' <<<"$patched")"
  kubectl -n kube-system rollout restart deployment/coredns
  kubectl -n kube-system rollout status deployment/coredns --timeout=180s
fi

# ------------------------------------------------------------------ 4. node trusts registry.internal
log "Node: registry.internal -> ClusterIP, CA in docker certs.d"
kubectl -n "$INFRA_NS" rollout status deploy/registry --timeout=300s
REG_IP="$(kubectl -n "$INFRA_NS" get svc registry -o jsonpath='{.spec.clusterIP}')"
# /etc/hosts is a bind mount in the node container: rewrite in place (no sed -i rename)
minikube -p "$PROFILE" ssh -- "grep -v ' registry.internal\$' /etc/hosts > /tmp/hosts.new; echo '$REG_IP registry.internal' >> /tmp/hosts.new; sudo sh -c 'cat /tmp/hosts.new > /etc/hosts'"
minikube -p "$PROFILE" cp "$CA/ca.crt" /tmp/onboarding-ca.crt
minikube -p "$PROFILE" ssh -- "sudo mkdir -p /etc/docker/certs.d/registry.internal && sudo cp /tmp/onboarding-ca.crt /etc/docker/certs.d/registry.internal/ca.crt"

# ------------------------------------------------------------------ 5. tool images
if ! $SKIP_IMAGES; then
  log "Tool images -> registry.internal/tools"
  eval "$(minikube -p "$PROFILE" docker-env)"
  cp "$LOCAL/gitops-promote/gitops-promote" "$ROOT/scripts/render_llmisvc.py" "$LOCAL/images/gitops-cli/"
  for d in skopeo trivy model-page-publisher; do cp "$CA/ca.crt" "$LOCAL/images/$d/"; done
  declare -A TAGS=([garak]=0.17.0 [lm-eval]=0.4.x [python]=3.12)
  for d in "$LOCAL"/images/*/; do
    name="$(basename "$d")"
    img="registry.internal/tools/$name:${TAGS[$name]:-latest}"
    # host network: bridge-network builds have no DNS inside the rootless minikube node
    docker build -q --network host -t "$img" "$d"
    docker push -q "$img"
  done
  eval "$(minikube -p "$PROFILE" docker-env --unset)"
fi

# ------------------------------------------------------------------ 6. MinIO buckets + data
log "MinIO buckets and test data"
MINIO_USER="$(kubectl -n "$PLATFORM_NS" get secret minio-root-credentials -o jsonpath='{.data.rootUser}' | base64 -d)"
MINIO_PASS="$(kubectl -n "$PLATFORM_NS" get secret minio-root-credentials -o jsonpath='{.data.rootPassword}' | base64 -d)"
[[ -d "$LOCAL/data/out" ]] || python3 "$LOCAL/data/make_data.py"
kubectl -n "$PLATFORM_NS" port-forward svc/minio 19000:9000 >/dev/null 2>&1 &
PF=$!; trap 'kill $PF 2>/dev/null || true' EXIT
sleep 3
AWS_ACCESS_KEY_ID="$MINIO_USER" AWS_SECRET_ACCESS_KEY="$MINIO_PASS" "$PY" - "$LOCAL/data/out" <<'EOF'
import sys, boto3
from pathlib import Path
s3 = boto3.client("s3", endpoint_url="http://127.0.0.1:19000", region_name="us-east-1")
have = {b["Name"] for b in s3.list_buckets()["Buckets"]}
for b in ("argo-artifacts", "model-store", "model-onboarding"):
    if b not in have:
        s3.create_bucket(Bucket=b)
root = Path(sys.argv[1])
for f in root.rglob("*"):
    if f.is_file():
        s3.upload_file(str(f), "argo-artifacts", str(f.relative_to(root)))
        print("uploaded", f.relative_to(root))
EOF
kill $PF 2>/dev/null || true

# ------------------------------------------------------------------ 7. secrets
log "Secrets"
rand() { python3 -c 'import secrets; print(secrets.token_urlsafe(24))'; }
secret() {  # ns name key=value...
  local ns=$1 name=$2; shift 2
  local args=(); for kv in "$@"; do args+=(--from-literal="$kv"); done
  kubectl -n "$ns" create secret generic "$name" "${args[@]}" --dry-run=client -o yaml | kubectl apply -f -
}
existing() { kubectl -n "$1" get secret "$2" -o jsonpath="{.data.$3}" 2>/dev/null | base64 -d || true; }
HPRD_KEY="$(existing $WF_NS hprd-model-key key)"; HPRD_KEY="${HPRD_KEY:-$(rand)}"
PROD_KEY="$(existing $WF_NS prod-model-key key)"; PROD_KEY="${PROD_KEY:-$(rand)}"
for ns in "$WF_NS" model-hprd model-prod; do
  secret "$ns" s3-creds access-key="$MINIO_USER" secret-key="$MINIO_PASS"
  secret "$ns" hprd-model-key key="$HPRD_KEY"
  secret "$ns" prod-model-key key="$PROD_KEY"
done
secret "$WF_NS" hf-token token=""          # public model; a fake token would make HF answer 401
secret "$WF_NS" model-registry-token token="$(rand)"
secret "$WF_NS" docs-repo url="git://docs-git.$INFRA_NS.svc.cluster.local/docs.git"
secret "$WF_NS" notify-webhook url="http://notify-webhook.$INFRA_NS.svc.cluster.local/"

# ------------------------------------------------------------------ 8. Argo Workflows
log "Argo Workflows"
helm repo add argo https://argoproj.github.io/argo-helm >/dev/null 2>&1 || true
helm upgrade --install argo-workflows argo/argo-workflows --version 2.0.11 \
  -n argo --create-namespace -f "$LOCAL/infra/argo-workflows-values.yaml" --wait

# ------------------------------------------------------------------ 9. pipeline
log "Pipeline (rendered base + local deviations)"
"$PY" "$LOCAL/render.py"
kubectl -n "$WF_NS" apply -f "$BUILD/onboarding.yaml"

log "Waiting for stand-in services"
for d in notify-webhook judge-model docs-git model-registry-deployment model-registry-db model-registry-tls-proxy model-registry-ui; do
  kubectl -n "$INFRA_NS" rollout status "deploy/$d" --timeout=300s
done
echo "setup complete"
