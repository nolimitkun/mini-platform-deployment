#!/usr/bin/env bash
# Removes everything setup.sh added and gives the GPU back to the platform.
set -euo pipefail
PROFILE=mini-platform
HERE="$(cd "$(dirname "$0")" && pwd)"
helm uninstall argo-workflows -n argo || true
kubectl delete namespace model-onboarding model-hprd model-prod onboarding-infra argo --ignore-not-found
kubectl delete clusterrole model-onboarding-gitops --ignore-not-found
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
