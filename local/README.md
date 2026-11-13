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
| GitOps + ArgoCD | `gitops-promote` applying an LLMInferenceService with kubectl |
| approval sensor | `scripts/approve.sh` |

Local deviations from the base (applied by `render.py`, listed in its header):
storage class, GPU semaphore key, PyPI mirror, CA-carrying skopeo/trivy images,
smaller tuning / garak / lm-eval / GuideLLM budgets (a 27B run takes under an hour),
a looser SLO, and separate security caps for the capability-correlated categories
(encoding_bypass 0.70, data_leakage 0.60).

`submit.sh` takes `BASELINE_CLASS` (default `xs`, for the 0.5B default model);
a 27B run is `BASELINE_CLASS=m`.

Setup records the pushed tool image digests in `local/build/tool-images.json`.
Rendering uses these digests, including the reference-evaluation image in the
cache identity. Script ConfigMaps use immutable content-hashed names; keep older
bundles while their workflows are still running.

There is no gateway of the pipeline's own: KServe's routes attach to the
platform's `mini-platform/agentgateway-proxy`. The namespaces `model-onboarding`,
`model-hprd` and `model-prod`, the MinIO buckets and accounts, and the Secrets
`gateway-key`, `s3-creds`, `model-weights-s3` and `model-serving-key` all come from
the platform's `model-serving` app (mini-platform-deployment); `setup.sh` checks
for them and stops if they are missing. Weights are published to MinIO bucket
`models` and streamed from there by vLLM.

Deploy and rollback now require `--transaction <workflow-name>`. Retries retain
that transaction's first previous-release snapshot. A transaction with no previous
release removes the failed candidate on rollback; missing or mismatched snapshots
stop the operation. Deployment failures and failed smoke tests both invoke rollback.
