#!/usr/bin/env python3
"""
publish-model-page — collects every step's output, normalises it into the common
envelope, stores it immutably, updates the model registry and renders the model page.

Inputs (mounted by the Argo step under /in):
  /in/scan/summary.json         scan-model (scan_model.py: integrity, format, remote code,
                                 chat template, license, modelscan)
  /in/trivy.json                scan-image
  /in/tune/best_config.json     tune
  /in/tune/trials.json          tune
  /in/security/                 eval-security: summary.json + garak report.jsonl, hitlog, html
  /in/intelligence/             eval-intelligence: summary.json, scores, lm-eval per-sample
                                 logs, domain_samples.json (answers + judge verdicts)
  /in/perf/                     bench-perf: summary.json + full GuideLLM report
  /in/upstream/                 upstream comparison (vLLM CI, informational): reference.json,
                                 accuracy.json (eval-upstream), perf.json (bench-upstream);
                                 recipe.json (recipe-reference, vLLM recipe vs what we deploy)
  (the eval/bench directories are copied whole into raw/ as evidence)

Outputs:
  s3://<bucket>/model-pages/<model_slug>/runs/<workflow>/<step>.json  (append-only envelopes)
  s3://<bucket>/model-pages/<model_slug>/raw/<workflow>/<step>/<path>      (raw evidence, full tool output)
  s3://<bucket>/model-pages/<model_slug>/index.json                    (page data, all runs)
  <docs repo>/models/<model_slug>.md                                   (rendered page, via PR)
  Model registry: RegisteredModel / ModelVersion(variant) + custom properties, and the
                 version's ModelArtifact: the published weights (uri s3://models/<repo>/<rev>,
                 the SHA256SUMS digest that pins every file)

NOTE: the Kubeflow Model Registry REST paths and payloads below follow the v1alpha3 API;
check them against the version shipped with your OpenShift AI release.
"""
import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

import recipe_reference  # noqa: E402  (same ConfigMap: recipe flags vs deployed config)

SCHEMA_VERSION = "1.0"


# ------------------------------------------------------------------ helpers
def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load(p: str):
    # is_file, not exists: Argo materialises a missing optional S3 input as an empty directory
    path = Path(p)
    return json.loads(path.read_text()) if path.is_file() else None


def slug(s: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "--", s).strip("-").lower()


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def variant_id(model_id: str, runtime_digest: str, config: dict, gpu_profile: str) -> str:
    cfg = {k: v for k, v in config.items() if k not in ("metrics", "model_id")}
    raw = json.dumps({"m": model_id, "r": runtime_digest, "c": cfg, "g": gpu_profile}, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# ------------------------------------------------------------------ adapters
# Each adapter turns a step's raw output into the common envelope.
def envelope(step, ctx, tool, verdict, metrics, findings=None, baseline=None, artifacts=None):
    return {
        "schema_version": SCHEMA_VERSION,
        "step": step,
        "model_id": ctx["model_id"],
        "variant_id": ctx["variant_id"],
        "tool": tool,
        "run": {"workflow": ctx["workflow"], "published": now()},
        "verdict": verdict,
        "metrics": metrics,
        "baseline": baseline or {},
        "findings": findings or [],
        "artifacts": artifacts or [],
    }


def art(name, local, ctx, step):
    p = Path(local)
    if not p.is_file():
        return []
    return [{
        "name": name,
        "uri": f"s3://{ctx['bucket']}/{ctx['prefix']}/raw/{ctx['workflow']}/{step}/{p.name}",
        "sha256": sha256_file(p),
        "_local": str(p),
    }]


def art_dir(local_dir, ctx, step):
    """Every file of a step's output directory, keyed by its path relative to it, so the
    model page keeps the full tool output (garak report/hitlog, lm-eval per-sample logs,
    judge verdicts, GuideLLM report), not just the summary. Argo's artifact repository
    is keyed by workflow and pod names and is not a durable home for evidence."""
    root = Path(local_dir)
    if not root.is_dir():
        return []
    out = []
    for p in sorted(x for x in root.rglob("*") if x.is_file()):
        rel = p.relative_to(root).as_posix()
        out.append({
            "name": rel,
            "uri": f"s3://{ctx['bucket']}/{ctx['prefix']}/raw/{ctx['workflow']}/{step}/{rel}",
            "sha256": sha256_file(p),
            "bytes": p.stat().st_size,
            "_local": str(p),
        })
    return out


def adapt_scan(ctx):
    s = load("/in/scan/summary.json")
    if s is None:
        return None
    return envelope("scan-model", ctx, {"name": "scan_model.py+modelscan"},
                    "fail" if s["verdict"] == "fail" else "pass",
                    {"license": s.get("license"), "files": s.get("files"),
                     "allow_pickle": s.get("allow_pickle"),
                     "allow_remote_code": s.get("allow_remote_code"),
                     "warnings": len(s.get("warnings", []))},
                    findings=s.get("findings", []) + [f"WARN {w}" for w in s.get("warnings", [])],
                    artifacts=art("summary", "/in/scan/summary.json", ctx, "scan-model")
                    + art("modelscan", "/in/scan/modelscan.json", ctx, "scan-model"))


def adapt_trivy(ctx):
    raw = load("/in/trivy.json")
    if raw is None:
        return None
    sev, fixable_critical, unfixed_critical = {}, [], []
    for r in raw.get("Results", []):
        for v in r.get("Vulnerabilities", []) or []:
            sev[v["Severity"]] = sev.get(v["Severity"], 0) + 1
            if v["Severity"] == "CRITICAL":
                (fixable_critical if v.get("FixedVersion") else unfixed_critical).append(
                    f"{v['VulnerabilityID']} {v['PkgName']}")
    # Same rule as the scan-image gate (--ignore-unfixed): only a CRITICAL with an
    # available fix fails; unfixed ones are listed for the reviewer.
    return envelope("scan-image", ctx, {"name": "trivy"},
                    "fail" if fixable_critical else "pass",
                    {**{f"vuln_{k.lower()}": n for k, n in sev.items()},
                     "critical_fixable": len(fixable_critical),
                     "critical_unfixed": len(unfixed_critical)},
                    findings=[f"CRITICAL (fix available): {x}" for x in fixable_critical]
                    + [f"WARN CRITICAL (no fix yet): {x}" for x in unfixed_critical],
                    artifacts=art("trivy", "/in/trivy.json", ctx, "scan-image"))


def adapt_tune(ctx):
    best = load("/in/tune/best_config.json")
    if best is None:
        return None
    trials = load("/in/tune/trials.json") or []
    return envelope("tune", ctx, {"name": "optuna+vllm-bench"}, "pass",
                    {**best.get("metrics", {}), "n_trials": len(trials)},
                    artifacts=art("trials", "/in/tune/trials.json", ctx, "tune")
                    + art("best_config", "/in/tune/best_config.json", ctx, "tune")) | {
        "config": {k: v for k, v in best.items() if k not in ("metrics",)},
        "trials": [{"n": t["number"], "value": t.get("value"),
                    **(t.get("metrics") or {}), "status": t.get("status"),
                    "startup_s": t.get("startup_s")} for t in trials],
    }


def adapt_summary(step, path, tool, metric_keys, ctx, evidence_dir=None):
    s = load(path)
    if s is None:
        return None
    metrics = {}
    for k in metric_keys:
        v = s.get(k)
        if isinstance(v, dict):
            metrics.update({f"{k}.{kk}": vv for kk, vv in v.items()})
        elif v is not None:
            metrics[k] = v
    return envelope(step, ctx, tool, s.get("verdict", "pass"), metrics,
                    findings=s.get("findings", []) + s.get("failures", []) + s.get("warnings", []),
                    baseline=s.get("baseline") or s.get("baseline_asr") or {},
                    artifacts=art_dir(evidence_dir, ctx, step) if evidence_dir
                    else art("summary", path, ctx, step))


def adapt_upstream(ctx):
    """vLLM CI comparison (upstream_reference.py). Informational: pass | warn |
    incomplete | no_reference | unavailable, never a failing verdict (user decision)."""
    ref = load("/in/upstream/reference.json")
    if ref is None:
        return envelope("upstream-reference", ctx, {"name": "ci.vllm.ai"}, "unavailable", {},
                        findings=["upstream reference not fetched (vLLM CI API unreachable?)"])
    acc, perf = load("/in/upstream/accuracy.json"), load("/in/upstream/perf.json")
    metrics, findings = {}, []
    for r in (acc or {}).get("rows", []):
        k = f"gsm8k_5shot.{r['filter']}"
        metrics.update({f"{k}.ours": r["ours"], f"{k}.upstream": r["upstream"], f"{k}.z": r["z"]})
    for r in (perf or {}).get("rows", []):
        for m, ratio in r["ratio"].items():
            metrics[f"{r['point']}.{m}.ours"] = r["ours"].get(m)
            metrics[f"{r['point']}.{m}.upstream_median"] = r["upstream"][m]["median"]
            metrics[f"{r['point']}.{m}.ratio"] = ratio
    for part, name, missing in ((acc, "accuracy", ref.get("eval") and "eval-upstream produced no result"),
                                (perf, "perf", ref["perf"]["points"] and "bench-upstream produced no result")):
        if part:
            findings += [f"WARN {w}" for w in part.get("warnings", [])] + part.get("notes", [])
            if part.get("note"):
                findings.append(f"{name}: {part['note']}")
        elif missing:
            findings.append(f"{name}: {missing}")
    if not ref.get("eval"):
        findings.append("accuracy: no upstream gsm8k 5-shot result for this model")
    if not ref["perf"]["points"]:
        findings.append(f"perf: {ref['perf'].get('reason', 'no upstream data')}; upstream has "
                        f"{', '.join(ref['perf'].get('available') or []) or 'nothing'}")
    warned = any(f.startswith("WARN") for f in findings)
    incomplete = any("produced no result" in f for f in findings)    # planned, not measured
    verdict = "warn" if warned else "incomplete" if incomplete else ("pass" if metrics else "no_reference")
    return envelope("upstream-reference", ctx, {"name": "ci.vllm.ai", "source": ref.get("source")},
                    verdict, metrics, findings=findings,
                    baseline={"target": ref.get("target"), "since": ref.get("since"),
                              "eval_run": (acc or {}).get("upstream_run")},
                    artifacts=art("reference", "/in/upstream/reference.json", ctx, "upstream-reference")
                    + art("accuracy", "/in/upstream/accuracy.json", ctx, "upstream-reference")
                    + art("perf", "/in/upstream/perf.json", ctx, "upstream-reference"))


def adapt_recipe(ctx):
    """vLLM recipe for this model / hardware vs what we deploy (informational).
    Verdict: pass (no warning) | warn | not_found | unavailable."""
    ref = load("/in/upstream/recipe.json")
    if ref is None or ref.get("status") in ("unavailable", "not_found"):
        status = (ref or {}).get("status", "unavailable")
        why = (ref or {}).get("error") or ("no recipe for this model" if status == "not_found"
                                           else "recipe not fetched")
        return envelope("recipe", ctx, {"name": "recipes.vllm.ai"}, status, {}, findings=[why])
    deployed = {k: v for k, v in (load("/in/tune/best_config.json") or {}).items()
                if k not in ("metrics", "model_id", "parallelism")}
    d = recipe_reference.diff(ref, deployed)
    metrics = {f"{k}.recipe": v["recipe"] for k, v in d["tuned"].items()}
    metrics.update({f"{k}.ours": v["ours"] for k, v in d["tuned"].items()})
    findings = [f"WARN {c}" for c in ref.get("checks", [])]
    findings += [f"recipe flag not applied: --{k}" + ("" if v is True else f" {v}") for k, v in d["not_applied"].items()]
    findings += [f"recipe env not applied: {k}={v}" for k, v in d["env_not_applied"].items()]
    findings.append(f"recipe: {ref.get('url')} (rendered for {ref.get('rendered_for')}, updated {ref.get('date_updated')}); "
                    f"tuning seed {json.dumps(ref.get('seed') or {})}")
    return envelope("recipe", ctx, {"name": "recipes.vllm.ai", "source": ref.get("source")},
                    "warn" if ref.get("checks") else "pass", metrics, findings=findings,
                    baseline={"rendering": ref.get("rendering"), "min_vllm_version": ref.get("min_vllm_version"),
                              "hardware_status": ref.get("hardware_status")},
                    artifacts=art("recipe", "/in/upstream/recipe.json", ctx, "recipe"))


# ------------------------------------------------------------------ storage
def put_s3(s3, bucket, key, body):
    s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType="application/json")


def create_s3(s3, bucket, key, body, digest, content_type):
    """Create an immutable object; callers must verify content if it already exists.

    S3 verifies the supplied checksum, including when Body is a streamed file. A
    concurrent create cannot replace another attempt's evidence. Other errors (and
    conditional-write conflicts that require retrying the request) still fail the run.
    """
    try:
        s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType=content_type,
                      IfNoneMatch="*", Metadata={"sha256": digest},
                      ChecksumSHA256=base64.b64encode(bytes.fromhex(digest)).decode())
        return True
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") not in ("PreconditionFailed", "412"):
            raise
        return False


def store_artifact(s3, bucket, artifact):
    key = artifact["uri"].split(f"s3://{bucket}/", 1)[1]
    digest = artifact["sha256"]
    with open(artifact["_local"], "rb") as body:
        created = create_s3(s3, bucket, key, body, digest, "application/octet-stream")
    if not created:
        stored = s3.get_object(Bucket=bucket, Key=key)["Body"]
        try:
            h = hashlib.sha256()
            for chunk in iter(lambda: stored.read(1 << 20), b""):
                h.update(chunk)
        finally:
            stored.close()
        if h.hexdigest() != digest:
            raise RuntimeError(f"immutable evidence differs: s3://{bucket}/{key}")


def store_envelope(s3, bucket, key, candidate):
    body = json.dumps(candidate, indent=2).encode()
    if create_s3(s3, bucket, key, body, hashlib.sha256(body).hexdigest(), "application/json"):
        return candidate
    response = s3.get_object(Bucket=bucket, Key=key)
    try:
        raw = response["Body"].read()
    finally:
        response["Body"].close()
    digest = response.get("Metadata", {}).get("sha256")
    if digest and hashlib.sha256(raw).hexdigest() != digest:
        raise RuntimeError(f"immutable envelope checksum differs: s3://{bucket}/{key}")
    existing = json.loads(raw)
    # Adapters stamp the publication time anew on every process invocation. Reuse
    # the first successful write's timestamp; every other field must match exactly.
    comparable = {**candidate, "run": {**candidate["run"], "published": existing["run"]["published"]}}
    if comparable != existing:
        raise RuntimeError(f"immutable envelope differs: s3://{bucket}/{key}")
    return existing


def store(ctx, envelopes):
    s3 = boto3.client("s3", endpoint_url=os.environ.get("S3_ENDPOINT"))
    b, pfx, wf = ctx["bucket"], ctx["prefix"], ctx["workflow"]

    stored_envelopes = []
    for e in envelopes:
        for a in e["artifacts"]:
            store_artifact(s3, b, a)
        public = {**e, "artifacts": [{k: v for k, v in a.items() if k != "_local"}
                                    for a in e["artifacts"]]}
        stored_envelopes.append(store_envelope(s3, b, f"{pfx}/runs/{wf}/{e['step']}.json", public))

    # index.json = all runs for this model (page data source)
    try:
        index = json.loads(s3.get_object(Bucket=b, Key=f"{pfx}/index.json")["Body"].read())
    except s3.exceptions.NoSuchKey:
        index = {"schema_version": SCHEMA_VERSION, "model_id": ctx["model_id"], "runs": []}
    entry = {
        "workflow": wf, "variant_id": ctx["variant_id"],
        "published": min((e["run"]["published"] for e in stored_envelopes), default=now()),
        "runtime_digest": ctx["runtime_digest"], "gpu_profile": ctx["gpu_profile"],
        "status": ctx["status"],
        "steps": {e["step"]: {"verdict": e["verdict"], "metrics": e["metrics"],
                              "findings": e["findings"], "artifacts": e["artifacts"]}
                  for e in stored_envelopes},
        "config": next((e.get("config") for e in stored_envelopes if e["step"] == "tune"), None),
    }
    matches = [i for i, r in enumerate(index["runs"]) if r["workflow"] == wf]
    if matches:
        last_match = matches[-1]
        previous = index["runs"][last_match]
        # A retry must neither duplicate history nor undo a subsequent lifecycle
        # transition. Also collapse duplicate entries left by older publishers.
        entry.update(published=previous["published"], status=previous["status"])
        if any(previous.get(k) != v for k, v in entry.items()):
            raise RuntimeError(f"published workflow {wf} differs from its stored index entry")
        index["runs"] = [entry if i == last_match else r for i, r in enumerate(index["runs"])
                         if r["workflow"] != wf or i == last_match]
    else:
        index["runs"].append(entry)
    put_s3(s3, b, f"{pfx}/index.json", json.dumps(index, indent=2))
    return index


# ------------------------------------------------------------------ registry
def registry_call(method, path, body=None, not_found_ok=False):
    url = os.environ["MODEL_REGISTRY_URL"].rstrip("/") + "/api/model_registry/v1alpha3" + path
    req = urllib.request.Request(url, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json",
                                          "Authorization": f"Bearer {os.environ.get('MODEL_REGISTRY_TOKEN', '')}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        if e.code == 404 and not_found_ok:
            return None
        raise RuntimeError(f"model registry {method} {path}: HTTP {e.code} {e.read()[:300]!r}") from e


def find_registered_model(name):
    rm = registry_call("GET", f"/registered_model?name={urllib.parse.quote(name)}", not_found_ok=True)
    return rm if rm and rm.get("id") else None


def find_version(rm_id, name):
    v = registry_call("GET", f"/model_version?name={urllib.parse.quote(name)}&parentResourceId={rm_id}",
                      not_found_ok=True)
    return v if v and v.get("id") else None


def props(d: dict) -> dict:
    return {k: {"metadataType": "MetadataStringValue", "string_value": str(v)} for k, v in d.items()}


def update_registry(ctx, envelopes, index=None):
    name = ctx["model_slug"]
    rm = find_registered_model(name) or registry_call("POST", "/registered_models", {
        "name": name,
        "description": ctx["model_id"],
        "customProperties": props({"hf_repo": ctx["hf_repo"], "hf_revision": ctx["hf_revision"]}),
    })

    verdicts = {f"verdict.{e['step']}": e["verdict"] for e in envelopes}
    lifecycle = (variant_status(index, ctx["variant_id"], ctx["status"])
                 if index is not None else ctx["status"])
    body = {
        "name": ctx["variant_id"],
        "registeredModelId": rm["id"],
        "author": "model-onboarding-pipeline",
        "customProperties": props({
            "model_id": ctx["model_id"],
            "runtime_digest": ctx["runtime_digest"],
            "gpu_profile": ctx["gpu_profile"],
            **({"weights_uri": ctx["weights_uri"]} if ctx.get("weights_uri") else {}),
            "lifecycle_status": lifecycle,
            "workflow": ctx["workflow"],
            "page_index": f"s3://{ctx['bucket']}/{ctx['prefix']}/index.json",
            **verdicts,
        }),
    }
    # Same variant re-run (same weights, runtime, config, GPU) -> update, don't duplicate.
    existing = find_version(rm["id"], ctx["variant_id"])
    if existing:
        registry_call("PATCH", f"/model_versions/{existing['id']}",
                      {"customProperties": {**(existing.get("customProperties") or {}),
                                             **body["customProperties"]}})
        version = existing
    else:
        version = registry_call("POST", f"/registered_models/{rm['id']}/versions", body)
    if ctx.get("weights_uri"):
        register_weights(version["id"], ctx)


def register_weights(version_id, ctx):
    """The version's ModelArtifact: where its weights are and which bytes they are.
    One per version, named after the variant; a re-run updates it in place. Its uri is
    the published prefix (write-once); manifest_sha256 pins every file through
    SHA256SUMS, so the registry entry can be checked against the store."""
    body = {
        "artifactType": "model-artifact",
        "name": ctx["variant_id"],
        "uri": ctx["weights_uri"],
        "modelFormatName": "safetensors",
        "customProperties": props({
            "manifest": ctx["weights_uri"].rstrip("/") + "/SHA256SUMS",
            "manifest_sha256": ctx.get("weights_manifest_sha256", ""),
        }),
    }
    listed = registry_call("GET", f"/model_versions/{version_id}/artifacts", not_found_ok=True) or {}
    current = next((a for a in listed.get("items") or [] if a.get("name") == body["name"]), None)
    if current is None:
        registry_call("POST", f"/model_versions/{version_id}/artifacts", body)
    elif current.get("uri") != body["uri"]:
        raise RuntimeError(f"registry: {body['name']} points at {current.get('uri')}, "
                           f"not {body['uri']}: a variant's weights never move")
    else:
        registry_call("PATCH", f"/model_artifacts/{current['id']}",
                      {"customProperties": body["customProperties"]})


# ------------------------------------------------------------------ lifecycle status
def set_status(ctx, status, note, only_if=None):
    """Lifecycle update after the page was published (e.g. hprd -> prod, prod -> rolled_back,
    hprd -> withdrawn). Updates the registry version and appends an event to index.json;
    the page re-renders from index.json.

    The run (and its variant) is looked up in index.json by workflow name, so the exit
    handler can call this without the tune outputs. Returns None (no-op) when this
    workflow never published a page, or when only_if is set and the run's current
    status differs (e.g. never turn rolled_back into withdrawn)."""
    s3 = boto3.client("s3", endpoint_url=os.environ.get("S3_ENDPOINT"))
    b, pfx = ctx["bucket"], ctx["prefix"]
    try:
        index = json.loads(s3.get_object(Bucket=b, Key=f"{pfx}/index.json")["Body"].read())
    except s3.exceptions.NoSuchKey:
        index = {"runs": []}
    run = next((r for r in reversed(index["runs"]) if r["workflow"] == ctx["workflow"]), None)
    if run is None:
        print(f"{ctx['workflow']} published no model page: nothing to update")
        return None
    if only_if and run["status"] not in (only_if, status):
        print(f"{ctx['workflow']} is '{run['status']}', not '{only_if}': left unchanged")
        return None
    ctx["variant_id"] = run["variant_id"]

    events = index.setdefault("events", [])
    previous = next((e for e in reversed(events) if e["workflow"] == ctx["workflow"]), None)
    if (run["status"] == status and previous and previous["status"] == status
            and previous.get("note", "") == note):
        event = previous
    else:
        event = {"at": now(), "workflow": ctx["workflow"], "variant_id": ctx["variant_id"],
                 "status": status, "note": note}
        events.append(event)
    if status == "prod":
        # one prod release per model: the run it replaces is superseded, not "prod" forever
        for r in index["runs"]:
            if r is not run and r["status"] == "prod":
                r["status"] = "superseded"
                events.append({**event, "workflow": r["workflow"], "variant_id": r["variant_id"],
                               "status": "superseded", "note": f"replaced by {ctx['workflow']}"})
    run["status"] = status
    put_s3(s3, b, f"{pfx}/index.json", json.dumps(index, indent=2))

    if os.environ.get("MODEL_REGISTRY_URL"):
        rm = find_registered_model(ctx["model_slug"])
        # Supersession events survive a partial registry failure. Reconcile them
        # again on retry even though the S3 runs are already marked superseded.
        affected = {ctx["variant_id"]}
        if status == "prod":
            affected.update(e["variant_id"] for e in events
                            if e["at"] == event["at"] and e["status"] == "superseded"
                            and e.get("note") == f"replaced by {ctx['workflow']}")
        # Retire replaced variants before marking the new one prod.
        for variant in sorted(affected, key=lambda v: (v == ctx["variant_id"], v)):
            v = find_version(rm["id"], variant) if rm else None
            if not v:
                raise RuntimeError(f"variant {variant} not registered; publish first")
            # PATCH replaces the whole map: keep verdicts, digest and page links.
            merged = {**(v.get("customProperties") or {}),
                      **props({"lifecycle_status": variant_status(index, variant, status),
                               "lifecycle_updated": event["at"]})}
            registry_call("PATCH", f"/model_versions/{v['id']}", {"customProperties": merged})
    return index


def variant_status(index, variant, fallback):
    """The registry tracks a VARIANT, which several runs can share (same weights, runtime,
    config, GPU). Its status is derived from all of them, so withdrawing one run's HPRD
    candidate cannot mark a variant that another run put in prod as withdrawn."""
    statuses = {r["status"] for r in index["runs"] if r["variant_id"] == variant}
    for live in ("prod", "hprd"):
        if live in statuses:
            return live
    # Once no run is live, use the most recent lifecycle transition. It can
    # belong to an older run (for example, superseding the previous prod release).
    event = next((e for e in reversed(index.get("events", [])) if e.get("variant_id") == variant), None)
    if event:
        return event["status"]
    return next((r["status"] for r in reversed(index["runs"]) if r["variant_id"] == variant), fallback)


# ------------------------------------------------------------------ page
def fmt(v):
    if isinstance(v, float):
        return f"{v:.4g}"
    return str(v)


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def render_page(ctx, index) -> str:
    last = index["runs"][-1]
    steps = last["steps"]
    L = []
    L.append(f"# {ctx['model_id']}\n")
    L.append(f"_Generated by `{last['workflow']}` on {last['published']} — do not edit by hand._\n")

    L.append("## Identity\n")
    L.append("| Field | Value |\n|---|---|")
    for k, v in [("HF repo", ctx["hf_repo"]), ("Revision", ctx["hf_revision"]),
                 ("Variant", last["variant_id"]), ("Runtime digest", last["runtime_digest"]),
                 ("GPU profile", last["gpu_profile"]), ("Lifecycle status", last["status"])]:
        L.append(f"| {k} | `{v}` |")
    L.append("")

    L.append("## Verdicts\n")
    L.append("| Step | Verdict | Findings |\n|---|---|---|")
    for s, d in steps.items():
        L.append(f"| {s} | **{d['verdict']}** | {len(d['findings'])} |")
    L.append("")

    if last.get("config"):
        L.append("## Serving config (tuned)\n")
        L.append("```json\n" + json.dumps(last["config"], indent=2) + "\n```\n")

    for s, d in steps.items():
        L.append(f"## {s}\n")
        if d["metrics"]:
            L.append("| Metric | Value |\n|---|---|")
            for k, v in d["metrics"].items():
                L.append(f"| {k} | {fmt(v)} |")
            L.append("")
        if d["findings"]:
            L.append("Findings:\n")
            L += [f"- {f}" for f in d["findings"]]
            L.append("")
        if d["artifacts"]:
            L.append("Evidence:\n")
            L += [f"- `{a['name']}`{' (' + human(a['bytes']) + ')' if a.get('bytes') else ''} — {a['uri']}"
                  f" (sha256 `{a['sha256'][:12]}…`)" for a in d["artifacts"]]
            L.append("")

    if index.get("events"):
        L.append("## Lifecycle events\n")
        L.append("| When | Run | Status | Note |\n|---|---|---|---|")
        for ev in reversed(index["events"]):
            L.append(f"| {ev['at']} | {ev['workflow']} | **{ev['status']}** | {ev.get('note') or ''} |")
        L.append("")

    L.append("## History\n")
    L.append("| Run | Variant | Status | Published |\n|---|---|---|---|")
    for r in reversed(index["runs"]):
        L.append(f"| {r['workflow']} | `{r['variant_id']}` | {r['status']} | {r['published']} |")
    L.append("")
    return "\n".join(L)


def publish_page(ctx, markdown: str):
    repo = Path(tempfile.mkdtemp(prefix="docs-"))     # fresh clone per publish
    subprocess.run(["git", "clone", "--depth", "1", os.environ["DOCS_REPO_URL"], str(repo)], check=True)
    page = repo / "models" / f"{ctx['model_slug']}.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(markdown)
    # unique per publish: the same run publishes again on status changes (prod, rollback)
    stamp = f"{dt.datetime.now(dt.timezone.utc):%Y%m%d%H%M%S}-{os.urandom(3).hex()}"   # unique even within a second
    branch = f"model-page/{ctx['model_slug']}/{ctx['workflow']}-{stamp}"
    for cmd in (["checkout", "-b", branch], ["add", str(page)],
                ["-c", "user.name=model-onboarding", "-c", "user.email=noreply@internal",
                 "commit", "-m", f"model page: {ctx['model_id']} ({ctx['workflow']})"],
                ["push", "origin", branch]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True)
    # Open the PR / MR with your forge CLI or API here (gh, glab, Bitbucket...).


# ------------------------------------------------------------------ main
def main():
    p = argparse.ArgumentParser()
    p.add_argument("--hf-repo", required=True)
    p.add_argument("--hf-revision", required=True)
    p.add_argument("--runtime-digest", default="", help="required to publish; unused with --set-status")
    p.add_argument("--gpu-profile", default="")
    p.add_argument("--weights-uri", default="", help="the published weights (publish-weights)")
    p.add_argument("--weights-manifest-sha256", default="",
                   help="sha256 of the published SHA256SUMS (publish-weights)")
    p.add_argument("--workflow", required=True)
    p.add_argument("--status", default="hprd", help="lifecycle status after this run")
    p.add_argument("--bucket", default=os.environ.get("MODEL_PAGES_BUCKET", "model-onboarding"))
    p.add_argument("--skip-registry", action="store_true")
    p.add_argument("--skip-docs", action="store_true")
    p.add_argument("--set-status", default=None,
                   help="only update the lifecycle status of this run's variant (e.g. prod, rolled_back)")
    p.add_argument("--note", default="")
    p.add_argument("--report-only", default="",
                   help="comma-separated steps whose fail/missing verdict is reported, not blocking")
    p.add_argument("--only-if-status", default=None,
                   help="with --set-status: only change a run currently in this status")
    a = p.parse_args()
    if not a.set_status and not (a.runtime_digest and a.gpu_profile):
        p.error("--runtime-digest and --gpu-profile are required to publish")

    model_id = f"{a.hf_repo}@{a.hf_revision}"
    best = load("/in/tune/best_config.json") or {}
    ctx = {
        "model_id": model_id,
        "model_slug": slug(f"{a.hf_repo}-{a.hf_revision[:12]}"),
        "hf_repo": a.hf_repo,
        "hf_revision": a.hf_revision,
        "runtime_digest": a.runtime_digest,
        "gpu_profile": a.gpu_profile,
        "weights_uri": a.weights_uri,
        "weights_manifest_sha256": a.weights_manifest_sha256,
        "variant_id": variant_id(model_id, a.runtime_digest, best, a.gpu_profile),
        "workflow": a.workflow,
        "status": a.status,
        "bucket": a.bucket,
    }
    ctx["prefix"] = f"model-pages/{ctx['model_slug']}"

    if a.set_status:
        index = set_status(ctx, a.set_status, a.note, only_if=a.only_if_status)
        if index is None:
            return
        page = render_page(ctx, index)
        Path("/out").mkdir(exist_ok=True)
        Path("/out/model_page.md").write_text(page)
        if not a.skip_docs:
            publish_page(ctx, page)
        print(json.dumps({"variant_id": ctx["variant_id"], "status": a.set_status}))
        return

    envelopes = [e for e in (
        adapt_scan(ctx),
        adapt_trivy(ctx),
        adapt_tune(ctx),
        adapt_summary("eval-security", "/in/security/summary.json",
                      {"name": "garak"}, ["asr"], ctx, evidence_dir="/in/security"),
        adapt_summary("eval-intelligence", "/in/intelligence/summary.json",
                      {"name": "lm-eval-harness+judge"}, ["scores", "domain"], ctx,
                      evidence_dir="/in/intelligence"),
        adapt_summary("probe-serving", "/in/serving/summary.json", {"name": "serving_probe"},
                      ["invalid_rate", "requests", "invalid", "kinds"], ctx, evidence_dir="/in/serving"),
        adapt_summary("bench-perf", "/in/perf/summary.json",
                      {"name": "guidellm"}, ["max_sustainable_req_per_s", "slo"], ctx,
                      evidence_dir="/in/perf"),
        adapt_upstream(ctx),
        adapt_recipe(ctx),
    ) if e is not None]

    # Every step's evidence is required for Gate 2: a step that crashed before writing
    # its summary (e.g. bench-perf) must stop the pipeline, not silently vanish.
    REQUIRED = ["scan-model", "scan-image", "tune", "eval-security", "eval-intelligence",
                "probe-serving", "bench-perf"]
    present = {e["step"] for e in envelopes}
    envelopes += [envelope(s, ctx, {"name": "n/a"}, "missing", {},
                           findings=["no result: the step failed before producing its summary"])
                  for s in REQUIRED if s not in present]

    index = store(ctx, envelopes)
    if not a.skip_registry:
        update_registry(ctx, envelopes, index)
    page = render_page(ctx, index)
    Path("/out").mkdir(exist_ok=True)
    Path("/out/model_page.md").write_text(page)
    if not a.skip_docs:
        publish_page(ctx, page)

    verdicts = {e["step"]: e["verdict"] for e in envelopes}
    print(json.dumps({"model_id": model_id, "variant_id": ctx["variant_id"],
                      "verdicts": verdicts}, indent=2))

    # The page is published either way; a failed step stops the pipeline here,
    # before the HPRD notification and Gate 2. (recipe / upstream-reference never fail:
    # their warnings are for the reviewers.)
    failed, reported = blocking_failures(verdicts, a.report_only)
    if reported:
        print(f"Report-only steps that did not pass (not blocking): {', '.join(reported)}",
              file=sys.stderr)
    if failed:
        print(f"Failing steps: {', '.join(failed)}", file=sys.stderr)
        sys.exit(1)


def blocking_failures(verdicts: dict, report_only: str = "") -> tuple:
    """(blocking, reported): steps whose fail/missing verdict stops the pipeline, and
    those of the --report-only steps, which the page and the gate still show."""
    soft = {s.strip() for s in report_only.split(",") if s.strip()}
    bad = [s for s, v in verdicts.items() if v in ("fail", "missing")]
    return [s for s in bad if s not in soft], [s for s in bad if s in soft]


if __name__ == "__main__":
    main()
