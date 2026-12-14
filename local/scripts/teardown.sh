#!/usr/bin/env bash
# Removes what setup.sh and the pipeline's runs added: the models the runs deployed,
# the runs, the CA and tuner-kubeconfig Secrets, the CoreDNS rewrites and the node's trust in registry.internal.
# Argo Workflows and the pipeline itself (template, RBAC, volumes, onboarding-infra) are
# the platform's apps argo-workflows and model-onboarding (mini-platform-deployment):
# remove them there. KServe and the namespaces it serves in stay too.
set -euo pipefail
PROFILE=mini-platform
[[ "$(kubectl config current-context)" == "$PROFILE" ]] \
  || { echo "kubectl context is not $PROFILE; refusing teardown" >&2; exit 1; }
# serving objects first, while the KServe controller can still run their finalizers
kubectl delete llminferenceservice --all -n model-hprd --ignore-not-found --wait=true || true
kubectl delete llminferenceservice --all -n model-prod --ignore-not-found --wait=true || true
kubectl delete workflows --all -n model-onboarding --ignore-not-found || true
kubectl -n onboarding-infra delete secret onboarding-ca --ignore-not-found || true
kubectl -n model-onboarding delete secret hprd-tune-kubeconfig --ignore-not-found || true
# Work volume data (/data/onboarding on the node) is kept: scanned weights and compile
# caches. Published weights stay in the platform's weight store (MinIO bucket models).

corefile="$(kubectl -n kube-system get configmap coredns -o jsonpath='{.data.Corefile}')"
cleaned="$(printf '%s\n' "$corefile" | grep -vE 'rewrite name (minio|registry|model-registry|judge-model)\.internal ')"
if [[ "$cleaned" != "$corefile" ]]; then
  kubectl -n kube-system patch configmap coredns --type merge \
    -p "$(python3 -c 'import json,sys; print(json.dumps({"data":{"Corefile":sys.stdin.read()}}))' <<<"$cleaned")"
  kubectl -n kube-system rollout restart deployment/coredns
fi
minikube -p "$PROFILE" ssh -- "grep -v ' registry.internal\$' /etc/hosts > /tmp/hosts.new; sudo sh -c 'cat /tmp/hosts.new > /etc/hosts'; sudo rm -rf /etc/docker/certs.d/registry.internal"
# The MinIO buckets are the platform's (models, argo-artifacts, model-onboarding).
