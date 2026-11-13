#!/usr/bin/env bash
# Brings up everything the pipeline needs on the mini-platform minikube profile.
# Idempotent: safe to re-run after any partial failure.
#
#   local/scripts/setup.sh [--skip-images]
#
# Prerequisites: minikube profile mini-platform running with the platform deployed
# (mini-platform-deployment), including its KServe apps (the LLMInferenceService
# controller, LWS, cert-manager) and its model-serving app: the namespaces
# model-onboarding / model-hprd / model-prod, the weight store's buckets and accounts,
# and the pipeline's credentials there come from it. kubectl context = mini-platform.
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
log "Platform credentials, RBAC and stand-in services"
# From the platform (Vault -> VSO): the pipeline's gateway key and MinIO account, and in
# each serving namespace the weight store's read-only account and the vLLM key.
for ns_secret in "$WF_NS/gateway-key" "$WF_NS/s3-creds" \
                 model-hprd/model-weights-s3 model-hprd/model-serving-key \
                 model-prod/model-weights-s3 model-prod/model-serving-key; do
  kubectl -n "${ns_secret%%/*}" get secret "${ns_secret#*/}" >/dev/null 2>&1 \
    || { echo "missing Secret $ns_secret: deploy the platform's model-serving app first" >&2; exit 1; }
done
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
log "KServe LLMInferenceService stack (the platform's, routes on its agentgateway)"
if ! { kubectl wait --for=condition=Established --timeout=10s crd/llminferenceservices.serving.kserve.io \
          crd/inferencepools.inference.networking.k8s.io crd/leaderworkersets.leaderworkerset.x-k8s.io &&
        kubectl -n kserve wait --for=condition=Available --timeout=10s deploy/llmisvc-controller-manager &&
        kubectl -n kserve get llminferenceserviceconfig kserve-config-llm-template; } >/dev/null; then
  echo "KServe is not ready: deploy the platform's kserve-* apps first (mini-platform-deployment)" >&2
  exit 1
fi
log "Work volume (hostPath) + compile caches"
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
  declare -A TAGS=([garak]=0.17.0 [lm-eval]=0.4.13 [python]=3.12)
  IMAGE_LOCK_TMP="$(mktemp "$BUILD/tool-images.XXXXXX")"
  printf '{}\n' > "$IMAGE_LOCK_TMP"
  for d in "$LOCAL"/images/*/; do
    name="$(basename "$d")"
    img="registry.internal/tools/$name:${TAGS[$name]:-latest}"
    # host network: bridge-network builds have no DNS inside the rootless minikube node
    docker build -q --network host -t "$img" "$d"
    docker push -q "$img"
    # Inspect after push: RepoDigests is the registry manifest digest, not a local image ID.
    docker image inspect "$img" --format '{{json .RepoDigests}}' \
      | "$PY" -c 'import json,re,sys
source, destination = sys.argv[1:]
repo = source.rsplit(":", 1)[0]
digests = json.load(sys.stdin) or []
matches = [ref for ref in digests if re.fullmatch(re.escape(repo) + r"@sha256:[0-9a-f]{64}", ref)]
if len(matches) != 1:
    raise SystemExit(f"expected one pushed repo digest for {source}, got {matches}")
with open(destination) as f:
    lock = json.load(f)
lock[source] = matches[0]
with open(destination, "w") as f:
    json.dump(lock, f, indent=2, sort_keys=True)
    f.write("\n")' "$img" "$IMAGE_LOCK_TMP"
  done
  mv "$IMAGE_LOCK_TMP" "$BUILD/tool-images.json"
  eval "$(minikube -p "$PROFILE" docker-env --unset)"
fi

# ------------------------------------------------------------------ 6. test data
# The buckets are the platform's (minio-values.yaml); the pipeline's own account writes.
log "Test data -> s3://argo-artifacts"
S3_USER="$(kubectl -n "$WF_NS" get secret s3-creds -o jsonpath='{.data.access-key}' | base64 -d)"
S3_PASS="$(kubectl -n "$WF_NS" get secret s3-creds -o jsonpath='{.data.secret-key}' | base64 -d)"
[[ -d "$LOCAL/data/out" ]] || python3 "$LOCAL/data/make_data.py"
kubectl -n "$PLATFORM_NS" port-forward svc/minio 19000:9000 >/dev/null 2>&1 &
PF=$!; trap 'kill $PF 2>/dev/null || true' EXIT
sleep 3
AWS_ACCESS_KEY_ID="$S3_USER" AWS_SECRET_ACCESS_KEY="$S3_PASS" "$PY" - "$LOCAL/data/out" <<'PYEOF'
import sys, boto3
from pathlib import Path
s3 = boto3.client("s3", endpoint_url="http://127.0.0.1:19000", region_name="us-east-1")
root = Path(sys.argv[1])
for f in root.rglob("*"):
    if f.is_file():
        s3.upload_file(str(f), "argo-artifacts", str(f.relative_to(root)))
        print("uploaded", f.relative_to(root))
PYEOF
kill $PF 2>/dev/null || true

# ------------------------------------------------------------------ 7. secrets
# gateway-key, s3-creds, model-weights-s3 and model-serving-key come from the platform
# (checked in 2.); these are the local stand-ins' own.
log "Secrets of the local stand-ins"
rand() { python3 -c 'import secrets; print(secrets.token_urlsafe(24))'; }
secret() {  # ns name key=value...
  local ns=$1 name=$2; shift 2
  local args=(); for kv in "$@"; do args+=(--from-literal="$kv"); done
  kubectl -n "$ns" create secret generic "$name" "${args[@]}" --dry-run=client -o yaml | kubectl apply -f -
}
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
