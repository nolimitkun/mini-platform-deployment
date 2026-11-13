#!/usr/bin/env python3
"""Validate workflow inputs supplied as data and compute deployment identifiers."""
import hashlib
import json
import math
import os
import re
from pathlib import Path
from urllib.parse import urlsplit


# Total parameters before quantization: < 4B, 4-15B, 15-70B, 70-250B, > 250B.
BASELINE_CLASSES = ("xs", "s", "m", "l", "xl")


def validate_inputs(params):
    repo = params["hf-repo"]
    parts = repo.split("/")
    if not 1 <= len(parts) <= 2 or any(
        not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}", p)
        or p.endswith((".", "-")) or ".." in p or "--" in p for p in parts
    ):
        raise ValueError("hf-repo must be a Hugging Face repository name")
    rev = params["hf-revision"]
    if not re.fullmatch(r"[0-9a-f]{40}", rev):
        raise ValueError("hf-revision must be a full 40-char commit sha")
    for name in ("hprd-namespace", "prod-namespace", "gpu-profile"):
        value = params[name]
        if len(value) > 63 or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", value):
            raise ValueError(f"{name} must be a Kubernetes label")
    for name in ("weights-pvc-rw", "compile-cache-pvc"):
        value = params[name]
        if len(value) > 253 or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", value):
            raise ValueError(f"{name} must be a Kubernetes resource name")
    for name in ("hprd-gateway-url", "prod-gateway-url", "weights-s3-endpoint"):
        value = params[name]
        url = urlsplit(value)
        if (url.scheme not in ("http", "https") or not url.hostname or url.username
                or url.password or url.query or url.fragment or any(c.isspace() for c in value)):
            raise ValueError(f"{name} must be an HTTP(S) URL without credentials")
    for name in ("hprd-gateway-ref", "prod-gateway-ref"):
        if params[name] and not re.fullmatch(r"[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9-]*", params[name]):
            raise ValueError(f"{name} must be namespace/name")
    # a model name of the platform catalog (catalog/models.yaml), or "" for none
    if params["catalog-name"] and not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,62}", params["catalog-name"]):
        raise ValueError("catalog-name must be a catalog model name")
    for name in ("traffic-profile", "domain-set-version", "judge-version", "serving-stack",
                 "reference-device", "upstream-precision", "load-format"):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", params[name]):
            raise ValueError(f"{name} must be a single identifier")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", params["vllm-version"]):
        raise ValueError("vllm-version must be an image tag")
    # registry host[:port]/path, no tag or digest (vllm-version is the tag)
    if not re.fullmatch(r"[a-z0-9.-]+(:[0-9]+)?(/[a-z0-9]+([._-][a-z0-9]+)*)+", params["vllm-image"]):
        raise ValueError("vllm-image must be a repository (registry/path, no tag)")
    # evaluation baselines are kept per size class (workflow param baseline-class)
    if params["baseline-class"] not in BASELINE_CLASSES:
        raise ValueError(f"baseline-class must be one of {', '.join(BASELINE_CLASSES)}")
    for name in ("artifacts-bucket", "weights-bucket"):
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", params[name]):
            raise ValueError(f"{name} must be an S3 bucket name")
    if params["tune-cache"] not in ("use", "refresh"):
        raise ValueError("tune-cache must be use or refresh")
    for name in ("allow-pickle", "allow-remote-code"):
        if params[name] not in ("true", "false"):
            raise ValueError(f"{name} must be true or false")
    for name in ("tune-n-trials", "tune-max-concurrency", "vllm-startup-timeout",
                 "upstream-window-days", "upstream-max-points"):
        minimum = 0 if name == "tune-n-trials" else 1
        if not params[name].isdigit() or int(params[name]) < minimum:
            raise ValueError(f"{name} must be an integer >= {minimum}")
    for name in ("slo-ttft-p99-ms", "slo-itl-p99-ms", "upstream-perf-warn-ratio"):
        value = float(params[name])
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"{name} must be finite and positive")
    if not re.fullmatch(r"[1-9][0-9]*[smh]?", params["deploy-timeout"]):
        raise ValueError("deploy-timeout must be seconds or an integer with s/m/h suffix")
    par = json.loads(params["parallelism"])
    from render_llmisvc import check_parallelism
    check_parallelism(par)
    fixed = json.loads(params["serving-config"])
    if not isinstance(fixed, dict) or any(
            not re.fullmatch(r"[a-z][a-z0-9-]*", k) or not isinstance(v, (str, int, float, bool))
            for k, v in fixed.items()):
        raise ValueError("serving-config must be a JSON object of vLLM flag -> value")
    seeds = json.loads(params["tune-seed-config"])
    if not isinstance(seeds, (dict, list)) or isinstance(seeds, list) and any(not isinstance(s, dict) for s in seeds):
        raise ValueError("tune-seed-config must be an object or list of objects")
    if not re.fullmatch(r"[A-Za-z0-9_]+(?:,[A-Za-z0-9_]+)*", params["lm-eval-tasks"]):
        raise ValueError("lm-eval-tasks must be a comma-separated task list")
    return params


def identifiers(params):
    validate_inputs(params)
    repo, rev = params["hf-repo"], params["hf-revision"]
    base = re.sub(r"[^a-z0-9]+", "-", repo.lower()).strip("-")
    suffix = hashlib.sha256(f"{repo}@{rev}".encode()).hexdigest()[:6]
    # Leave room for the tuning resource's '-tune' suffix within DNS's 63 characters.
    slug = f"{base[:41].rstrip('-')}-{rev[:8]}-{suffix}"
    # <repo>/<revision>: the write-once prefix in the weight store (weights-uri) and,
    # under models/, the scanned copy on this cluster's work volume (weights-path)
    key = re.sub(r"[^a-z0-9._-]", "--", repo.lower()) + f"/{rev}"
    weights = f"models/{key}"
    out = {"model-id": f"{repo}@{rev}", "model-slug": slug, "weights-path": weights,
           "weights-uri": f"s3://{params['weights-bucket']}/{key}"}
    for env in ("hprd", "prod"):
        out[f"{env}-url"] = f"{params[f'{env}-gateway-url'].rstrip('/')}/{params[f'{env}-namespace']}/{slug}"
    out["tune-url"] = out["hprd-url"] + "-tune"
    return out


def main():
    params = {k.removeprefix("WF_").lower().replace("_", "-"): v
              for k, v in os.environ.items() if k.startswith("WF_")}
    try:
        out = identifiers(params)
    except (ValueError, TypeError, KeyError) as e:
        raise SystemExit(f"invalid workflow inputs: {e}") from e
    for key, value in out.items():
        Path("/tmp", key).write_text(value)
    print(json.dumps(out))


if __name__ == "__main__":
    main()
