#!/usr/bin/env python3
"""
Renders the KServe LLMInferenceService of one model deployment.

Single source of the serving spec: the tuning trials (applied to the HPRD cluster)
and the HPRD / prod releases (committed through GitOps) all come from here, so what
was tuned and evaluated is what gets deployed.

Checked against KServe v0.21.0 (serving.kserve.io/v1alpha2) and its default
LLMInferenceServiceConfig presets, which this spec is merged onto:
  - the preset runs `vllm serve /mnt/models --served-model-name <model.name> ...
    $VLLM_ADDITIONAL_ARGS`: extra vLLM flags go in that env var (shell-quoted, the
    preset evals the line);
  - model.uri s3://<bucket>/<path> (the weight store, MinIO): the storage initializer is
    turned off and vLLM streams the safetensors straight from S3 (--load-format
    runai_streamer), with the serving namespace's read-only account. The preset's
    command serves /mnt/models, so this mode runs its own `vllm serve <s3 uri>` line
    (same served name, port and access-log flags; no TLS: KServe's EnableTLS must be
    off, as the startup probe's scheme follows it). Single-node only: LWS workers run
    the preset's multi-node command, which serves /mnt/models;
  - model.uri pvc://<claim>/<path> is mounted read-only at /mnt/models (subPath), no
    storage-initializer copy;
  - the preset sets runAsNonRoot: the vllm-openai image runs as root, so a UID is set;
  - startupProbe: only the timing is set here, the preset supplies httpGet with the
    right scheme (HTTP or HTTPS depending on the cluster's TLS setting);
  - rollout maxSurge 0 / maxUnavailable 1: with full GPUs a surge pod never schedules
    and the rollout deadlocks. Side effect: the Deployment counts as Available with 0
    ready replicas, so the LLMISVC Ready condition is NOT a readiness signal.
  - instead every pod carries ONBOARDING_SPEC = hash of the rendered spec, and
    "rolled out" = all workload pods (Deployment or LWS) carry the new hash and are
    Ready (rollout_state; used by tune_vllm.py and gitops-promote).
"""
import argparse
import hashlib
import json
import math
import shlex
import sys

API_VERSION = "serving.kserve.io/v1alpha2"
MODEL_MOUNT = "/mnt/models"
# vLLM serves an object-store model only through the Run:ai streamer
S3_LOAD_FORMATS = {"runai_streamer", "runai_streamer_sharded"}
# `vllm serve` for s3:// weights, in place of the preset's (which serves /mnt/models).
# Values come from env vars, never spliced in: VLLM_ADDITIONAL_ARGS is shell-quoted
# (shlex.join) and eval'd, as the preset does.
S3_SERVE = (
    'eval "exec vllm serve \\"\\$ONBOARDING_MODEL_URI\\"'
    ' --served-model-name \\"\\$ONBOARDING_SERVED_NAME\\"'
    ' --port 8000 --disable-access-log-for-endpoints /health,/metrics,/ping'
    ' --tensor-parallel-size \\"\\$ONBOARDING_TP\\"'
    ' $VLLM_ADDITIONAL_ARGS"'
)
CACHE_MOUNT = "/vllm-cache"
RUN_AS = 2000
SPEC_ENV = "ONBOARDING_SPEC"
# labels KServe v0.21 puts on every workload pod of an LLMInferenceService
WORKLOAD_SELECTOR = "app.kubernetes.io/part-of=llminferenceservice,kserve.io/component=workload"

# best_config / trial keys that are metadata or handled as fields, not vLLM flags
IGNORED = {"model_id", "traffic_profile", "max_concurrency", "slo", "metrics", "parallelism",
           "tensor-parallel-size", "served-model-name", "port", "load-format"}
PARALLELISM_KEYS = {"tensor", "pipeline", "data", "dataLocal", "expert"}


def vllm_flags(cfg: dict) -> list:
    flags = []
    for k, v in cfg.items():
        if k in IGNORED:
            continue
        if isinstance(v, bool):
            flags.append(f"--{k}" if v else f"--no-{k}")
        else:
            flags += [f"--{k}", str(v)]
    return flags


def check_parallelism(par: dict) -> dict:
    unknown = set(par) - PARALLELISM_KEYS
    if unknown:
        raise ValueError(f"unknown parallelism keys {sorted(unknown)} (allowed: {sorted(PARALLELISM_KEYS)})")
    if "expert" in par and not isinstance(par["expert"], bool):
        raise ValueError("parallelism.expert is a boolean in LLMInferenceService")
    for k in PARALLELISM_KEYS - {"expert"}:
        if k in par and (not isinstance(par[k], int) or par[k] < 1):
            raise ValueError(f"parallelism.{k} must be a positive integer")
    return {"tensor": 1, **par}


def is_multi_node(par: dict) -> bool:
    return par.get("pipeline", 1) > 1 or par.get("data", 1) > par.get("dataLocal", 1)


def gpus_per_pod(par: dict) -> int:
    return par["tensor"] * par.get("dataLocal", 1)


def render(*, model_id: str, name: str, namespace: str, image: str, weights_uri: str,
           vllm_config: dict, parallelism: dict, startup_timeout: int,
           load_format: str = "runai_streamer", compile_cache_pvc: str = "vllm-compile-cache",
           gateway_ref: str = "", api_key_secret: str = "", replicas: int = 1,
           trial: str = "", labels: dict | None = None,
           s3_endpoint: str = "", s3_secret: str = "model-weights-s3") -> dict:
    if "@sha256:" not in image:
        raise ValueError(f"runtime image must be pinned by digest, got {image!r}")
    s3 = weights_uri.startswith("s3://")
    if not (s3 or weights_uri.startswith("pvc://")):
        raise ValueError(f"weights must come from the weight store (s3://...) or the shared "
                         f"NAS claim (pvc://...), got {weights_uri!r}")
    par = check_parallelism(parallelism)
    if s3:
        if load_format not in S3_LOAD_FORMATS:
            raise ValueError(f"s3:// weights need --load-format runai_streamer, got {load_format!r}")
        if not s3_endpoint:
            raise ValueError("s3:// weights need the S3 endpoint of the weight store")
        if is_multi_node(par):
            raise ValueError("s3:// weights are single-node only (LWS workers serve /mnt/models)")

    args = []
    if load_format:
        args += ["--load-format", load_format]
    args += vllm_flags(vllm_config)
    env = [
        {"name": "VLLM_ADDITIONAL_ARGS", "value": shlex.join(args)},
        {"name": "VLLM_CACHE_ROOT", "value": CACHE_MOUNT},
    ]
    if api_key_secret:
        env.append({"name": "VLLM_API_KEY",
                    "valueFrom": {"secretKeyRef": {"name": api_key_secret, "key": "key"}}})
    if trial:
        # a new trial always rolls out, even with the same flags as the previous one
        env.append({"name": "ONBOARDING_TRIAL", "value": trial})
    if s3:
        env += [
            {"name": "ONBOARDING_MODEL_URI", "value": weights_uri},
            {"name": "ONBOARDING_SERVED_NAME", "value": model_id},
            {"name": "ONBOARDING_TP", "value": str(par["tensor"])},
            # the weight store is MinIO: path-style addressing, no instance metadata
            {"name": "AWS_ENDPOINT_URL", "value": s3_endpoint},
            {"name": "AWS_DEFAULT_REGION", "value": "us-east-1"},
            {"name": "AWS_EC2_METADATA_DISABLED", "value": "true"},
            {"name": "RUNAI_STREAMER_S3_USE_VIRTUAL_ADDRESSING", "value": "0"},
        ]

    container = {
        "name": "main",
        "image": image,
        "env": env,
        "securityContext": {"runAsUser": RUN_AS, "runAsGroup": RUN_AS},
        "resources": {"limits": {"nvidia.com/gpu": str(gpus_per_pod(par))}},
        "startupProbe": {"periodSeconds": 10,
                         "failureThreshold": max(1, math.ceil(startup_timeout / 10))},
        "volumeMounts": [{"name": "vllm-cache", "mountPath": CACHE_MOUNT}],
    }
    if s3:
        container["command"] = ["/bin/bash", "-c", S3_SERVE]
        # AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY of the read-only account
        container["envFrom"] = [{"secretRef": {"name": s3_secret}}]
    pod = {"containers": [container],
           "volumes": [{"name": "vllm-cache", "persistentVolumeClaim": {"claimName": compile_cache_pvc}}]}

    router = {"route": {}, "scheduler": {}}
    if gateway_ref:
        gw_ns, _, gw_name = gateway_ref.rpartition("/")
        router["gateway"] = {"refs": [{"name": gw_name, "namespace": gw_ns or namespace}]}

    spec = {
        "model": {"uri": weights_uri, "name": model_id},
        **({"storageInitializer": {"enabled": False}} if s3 else {}),
        "replicas": replicas,
        "parallelism": par,
        "rolloutStrategy": {"maxSurge": 0, "maxUnavailable": 1},
        "router": router,
        "template": pod,
    }
    # rollout marker, computed before it is added (so it hashes everything else)
    digest = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:16]
    env.append({"name": SPEC_ENV, "value": digest})
    if is_multi_node(par):
        spec["worker"] = json.loads(json.dumps(pod))   # same container on every node

    meta_labels = {"app.kubernetes.io/part-of": "model-onboarding", **(labels or {})}
    annotations = {"onboarding/model-id": model_id, "onboarding/weights-uri": weights_uri}
    if trial:
        annotations["onboarding/trial"] = trial
    return {"apiVersion": API_VERSION, "kind": "LLMInferenceService",
            "metadata": {"name": name, "namespace": namespace,
                         "labels": meta_labels, "annotations": annotations},
            "spec": spec}


def spec_hash(obj: dict) -> str:
    return next(e["value"] for e in obj["spec"]["template"]["containers"][0]["env"]
                if e["name"] == SPEC_ENV)


def pod_selector(name: str) -> str:
    return f"{WORKLOAD_SELECTOR},app.kubernetes.io/name={name}"


def rollout_state(pods: list, want_hash: str, replicas: int) -> str:
    """'ready' | 'pending' | 'failed' from the workload pods (kubectl get pods -o json items).

    ready  = at least `replicas` pods, all on the new spec hash, all Ready (old pods gone);
    failed = a new-spec container crash-looping, or a config/image error (bad flags, OOM...).
    """
    def env_hash(pod):
        for c in pod["spec"]["containers"]:
            for e in c.get("env", []):
                if e["name"] == SPEC_ENV:
                    return e.get("value")
        return None

    def ready(pod):
        return any(c["type"] == "Ready" and c["status"] == "True"
                   for c in pod.get("status", {}).get("conditions", []))

    live = [p for p in pods if not p["metadata"].get("deletionTimestamp")]
    new = [p for p in live if env_hash(p) == want_hash]
    for p in new:
        for cs in p.get("status", {}).get("containerStatuses", []):
            waiting = (cs.get("state", {}).get("waiting") or {}).get("reason", "")
            if waiting in ("CrashLoopBackOff", "CreateContainerConfigError", "ErrImagePull",
                           "ImagePullBackOff") or cs.get("restartCount", 0) >= 2:
                return "failed"
    if len(new) >= replicas and len(new) == len(live) and all(ready(p) for p in new):
        return "ready"
    return "pending"


def served_url(gateway_url: str, namespace: str, name: str) -> str:
    """Default KServe route: <gateway>/<namespace>/<name>/v1/..."""
    return f"{gateway_url.rstrip('/')}/{namespace}/{name}"


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--model-id", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--namespace", required=True)
    p.add_argument("--image", required=True)
    p.add_argument("--weights-uri", required=True)
    p.add_argument("--vllm-config", required=True, help="JSON: best_config.json or trial params")
    p.add_argument("--parallelism", default='{"tensor": 1}')
    p.add_argument("--startup-timeout", type=int, required=True, help="seconds")
    p.add_argument("--load-format", default="runai_streamer")
    p.add_argument("--compile-cache-pvc", default="vllm-compile-cache")
    p.add_argument("--gateway-ref", default="", help="namespace/name; default gateway if empty")
    p.add_argument("--api-key-secret", default="")
    p.add_argument("--replicas", type=int, default=1)
    p.add_argument("--s3-endpoint", default="", help="weight store endpoint, for s3:// weights")
    p.add_argument("--s3-secret", default="model-weights-s3",
                   help="Secret (serving namespace) with the weight store's read-only account")
    p.add_argument("--out", default="-")
    a = p.parse_args()
    try:
        obj = render(model_id=a.model_id, name=a.name, namespace=a.namespace, image=a.image,
                     weights_uri=a.weights_uri, vllm_config=json.loads(a.vllm_config),
                     parallelism=json.loads(a.parallelism), startup_timeout=a.startup_timeout,
                     load_format=a.load_format, compile_cache_pvc=a.compile_cache_pvc,
                     gateway_ref=a.gateway_ref, api_key_secret=a.api_key_secret,
                     replicas=a.replicas, s3_endpoint=a.s3_endpoint, s3_secret=a.s3_secret)
    except ValueError as e:
        sys.exit(f"render_llmisvc: {e}")
    text = json.dumps(obj, indent=2)          # JSON is valid YAML; kubectl reads both
    if a.out == "-":
        print(text)
    else:
        with open(a.out, "w") as f:
            f.write(text + "\n")


if __name__ == "__main__":
    main()
