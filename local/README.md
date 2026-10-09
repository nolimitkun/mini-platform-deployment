# Local run on minikube (`mini-platform` profile, 1× RTX 5090)

Everything needed to run the pipeline end to end on a single-node minikube,
kept out of the base so the base stays the "real" pipeline.

```
local/
├── infra/            stand-ins for internal services (namespace onboarding-infra)
├── images/           tool images, built in the minikube docker and pushed to registry.internal
├── gitops-promote/   local implementation of gitops-promote (kubectl instead of Git + ArgoCD)
├── data/             traffic profile + domain eval set generators
├── render.py         base kustomize output -> local/build/ with local patches
└── scripts/          setup.sh, submit.sh, approve.sh, teardown.sh
```

| Real environment | Local stand-in |
|---|---|
| `registry.internal` | `registry:2` with TLS (local CA), node `/etc/hosts` + `certs.d` |
| `minio.internal:9000` | the platform's MinIO (CoreDNS rewrite) |
| `model-registry.internal` (https) | Kubeflow Model Registry + nginx TLS proxy |
| `judge-model.internal` | judge stub (token overlap score, NOT a real judge) |
| notify webhook | echo server, logs are the notifications |
| docs repo | `git daemon` with a bare repo |
| GitOps + ArgoCD | `gitops-promote` applying a Deployment/Service with kubectl |
| approval sensor | `scripts/approve.sh` |

Local deviations from the base (applied by `render.py`, listed in its header):
storage class, GPU semaphore key, PyPI mirror, CA-carrying skopeo/trivy images,
and smaller tuning / garak / GuideLLM budgets.
