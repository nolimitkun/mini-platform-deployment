#!/usr/bin/env bash
# Removes everything setup.sh added. KServe and the namespaces it serves in stay:
# they are the platform's (mini-platform-deployment).
set -euo pipefail
PROFILE=mini-platform
[[ "$(kubectl config current-context)" == "$PROFILE" ]] \
  || { echo "kubectl context is not $PROFILE; refusing teardown" >&2; exit 1; }
HERE="$(cd "$(dirname "$0")" && pwd)"
helm uninstall argo-workflows -n argo || true
# serving objects first, while the KServe controller can still run their finalizers
kubectl delete llminferenceservice --all -n model-hprd --ignore-not-found --wait=true || true
kubectl delete llminferenceservice --all -n model-prod --ignore-not-found --wait=true || true
# model-onboarding / model-hprd / model-prod belong to the platform (model-serving app):
# only what setup.sh put there goes.
kubectl delete workflows,workflowtemplates,cronworkflows --all -n model-onboarding --ignore-not-found || true
kubectl delete -f "$HERE/../infra/onboarding-rbac.yaml" --ignore-not-found || true
kubectl delete -f "$HERE/../infra/weights-storage.yaml" --ignore-not-found || true
kubectl delete namespace onboarding-infra argo --ignore-not-found
kubectl delete clusterrole model-onboarding-gitops --ignore-not-found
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
# The MinIO buckets are the platform's (models, argo-artifacts, model-store, model-onboarding).
