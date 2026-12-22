# Local run on minikube (`mini-platform` profile, 1× RTX 5090)

Everything needed to run the pipeline end to end on a single-node minikube,
kept out of the base so the base stays the "real" pipeline.

The platform's GitOps in this repo (mini-platform-deployment) deploys the pipeline:
- app `argo-workflows`: the workflow engine;
- app `model-onboarding`: the template rendered by `render.py` and pinned at a commit of this
  repo (`scripts/pin-onboarding-pipeline.sh <commit>` at the repo root), the pipeline's RBAC and volumes, and
  the stand-ins below in namespace `onboarding-infra`.

`scripts/setup.sh` does what Argo CD can't: the local CA (cert-manager issues
`registry.internal` from it), the node's trust in the registry, the CoreDNS rewrites,
the tool images and the test data. The project registry shows the pinned commit and
records it on each run.

```
local/
├── images/           tool images, built in the minikube docker and pushed to registry.internal
├── gitops-promote/   local implementation of gitops-promote (kubectl instead of Git + ArgoCD)
├── data/             traffic profile + domain eval set generators
├── render.py         base kustomize output -> local/build/ with local patches
├── registry_client.py  files an onboarding request in the project registry (used by submit.sh)
└── scripts/          setup.sh, submit.sh, teardown.sh, watch.py
```

| Real environment | Local stand-in |
|---|---|
| `registry.internal` | `registry:2` with TLS (local CA), node `/etc/hosts` + `certs.d` |
| `minio.internal:9000` | the platform's MinIO (CoreDNS rewrite) |
| `judge-model.internal` | judge stub (token overlap score, NOT a real judge) |
| notify webhook | echo server, logs are the notifications |
| docs repo | `git daemon` with a bare repo |
| GitOps + ArgoCD | `gitops-promote` applying an LLMInferenceService with kubectl |
| approval sensor | the project registry decides the gates (portal Onboarding tab, four-eyes) |
| catalog change in the project registry (`gitops-promote --catalog`) | the run records it (output `catalog-change`); the registry files it when the run succeeds |

Local deviations from the base (applied by `render.py`, listed in its header):
storage class, GPU semaphore key, PyPI mirror, CA-carrying skopeo/trivy images,
smaller tuning / garak / lm-eval / GuideLLM budgets (a 27B run takes under an hour),
a looser SLO, separate security caps for the capability-correlated categories
(encoding_bypass 0.70, data_leakage 0.60), and the local run profile as the
template's defaults (`rtx5090x1`, the patched runtime image, `apache-2.0,mit`,
`ifeval,minerva_math500` at 4096 tokens, `free-gpu=true`).

### Starting a run: only through the project registry

A run is an onboarding request in the project registry. Its approvers (the
platform team, and security) decide it, then the registry submits the
WorkflowTemplate, decides the security and prod gates (portal Onboarding tab,
four-eyes) and files the catalog release when the run succeeds. A request needs only
`hf-repo`, `hf-revision`, `vllm-version` and `baseline-class`; everything else is
the bundle's default. File it in the portal, or from the host:

```bash
local/scripts/submit.sh
```

`submit.sh` resolves the model's head revision and files the request through
`local/registry_client.py`: `HF_REPO` (default `Qwen/Qwen2.5-0.5B-Instruct`),
`BASELINE_CLASS` (default `xs`; a 27B run is `m`), `VLLM_VERSION`, `ONBOARDING_ID`,
and `EVAL_MAX_TOKENS` / `EVAL_THINKING` to change the evaluation budget. Any other
parameter is `--param NAME=VALUE`. To sign in it prints a Keycloak device-login link
to approve in the browser, or uses `REGISTRY_TOKEN`; `REGISTRY_URL` defaults to
`http://registry.test` (with `KEYCLOAK_URL` for a Keycloak port-forward).

### One GPU

The node's only GPU serves the prod model. With `free-gpu=true` (the local default)
the run borrows it: after the security gate, `free-gpu` scales every
LLMInferenceService in `model-prod` to 0 and records each count (annotation
`onboarding.local/scaled-down-from`, ConfigMap `gpu-handover-<workflow>`). The exit
handler's `restore-gpu` gives it back whatever the outcome: the run's own prod
release is scaled to 0 and every recorded model returns to its count
(`scripts/gpu_handover.py`). The new release stays onboarded; switch it on (and
another off) when you want it served. A run that set `catalog-name` asks the
registry to point the catalog at a release with no replicas: the registry refuses
that if it would move a project's `auto` pick onto it.

Setup records the pushed tool image digests in `local/build/tool-images.json`.
Rendering uses these digests, including the reference-evaluation image in the
cache identity. Script ConfigMaps use immutable content-hashed names; keep older
bundles while their workflows are still running.

There is no gateway of the pipeline's own: KServe's routes attach to the
platform's `mini-platform/agentgateway-proxy`. The namespaces `model-onboarding`,
`model-hprd` and `model-prod`, the MinIO buckets, and the Secrets `gateway-key`,
`s3-creds`, `model-weights-s3` and `model-serving-key` all come from the platform's
`model-serving` app (mini-platform-deployment). The pipeline's MinIO account in
`s3-creds` is the one the project registry makes for project `model-onboarding`
(its bucket's grants: `models` write without delete, `argo-artifacts` and
`model-onboarding` read and write). KServe itself
(with LWS, cert-manager and the Gateway API CRDs) from its `kserve-*` apps;
`setup.sh` checks for all of them and stops if anything is missing. Weights are published to MinIO bucket
`models` and streamed from there by vLLM.

A request with `catalog-name=<model>` (e.g. `qwen3.6-27b`, a `provider: KServe`
model in the platform's catalog) ends with `promote-catalog`: the run records the
change that points that model at the new prod release (output `catalog-change`), and
the registry files it as a change request once the run succeeds (a deployment
change: the platform team and security approve). The registry refuses a change that
would move `auto` onto a release with no replicas. Clients move to the new release
once the change is approved and published.

Deploy and rollback now require `--transaction <workflow-name>`. Retries retain
that transaction's first previous-release snapshot. A transaction with no previous
release removes the failed candidate on rollback; missing or mismatched snapshots
stop the operation. Deployment failures and failed smoke tests both invoke rollback.
