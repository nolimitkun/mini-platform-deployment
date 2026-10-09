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
  /in/security/summary.json     eval-security
  /in/intelligence/summary.json eval-intelligence
  /in/perf/summary.json         bench-perf

Outputs:
  s3://<bucket>/model-pages/<model_slug>/runs/<workflow>/<step>.json  (append-only envelopes)
  s3://<bucket>/model-pages/<model_slug>/raw/<workflow>/<step>/<file>      (raw evidence)
  s3://<bucket>/model-pages/<model_slug>/index.json                    (page data, all runs)
  <docs repo>/models/<model_slug>.md                                   (rendered page, via PR)
  Model registry: RegisteredModel / ModelVersion(variant) + custom properties

NOTE: the Kubeflow Model Registry REST paths and payloads below follow the v1alpha3 API;
check them against the version shipped with your OpenShift AI release.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import boto3

SCHEMA_VERSION = "1.0"


# ------------------------------------------------------------------ helpers
def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load(p: str):
    path = Path(p)
    return json.loads(path.read_text()) if path.exists() else None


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
    if not p.exists():
        return []
    return [{
        "name": name,
        "uri": f"s3://{ctx['bucket']}/{ctx['prefix']}/raw/{ctx['workflow']}/{step}/{p.name}",
        "sha256": sha256_file(p),
        "_local": str(p),
    }]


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
    sev = {}
    for r in raw.get("Results", []):
        for v in r.get("Vulnerabilities", []) or []:
            sev[v["Severity"]] = sev.get(v["Severity"], 0) + 1
    return envelope("scan-image", ctx, {"name": "trivy"},
                    "fail" if sev.get("CRITICAL") else "pass",
                    {f"vuln_{k.lower()}": n for k, n in sev.items()},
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
                    **(t.get("metrics") or {}), "status": t.get("status")} for t in trials],
    }


def adapt_summary(step, path, tool, metric_keys, ctx):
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
                    artifacts=art("summary", path, ctx, step))


# ------------------------------------------------------------------ storage
def put_s3(s3, bucket, key, body):
    s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType="application/json")


def store(ctx, envelopes):
    s3 = boto3.client("s3", endpoint_url=os.environ.get("S3_ENDPOINT"))
    b, pfx, wf = ctx["bucket"], ctx["prefix"], ctx["workflow"]

    for e in envelopes:
        for a in e["artifacts"]:
            s3.upload_file(a.pop("_local"), b, a["uri"].split(f"s3://{b}/", 1)[1])
        # append-only: one object per run and step, never overwritten
        put_s3(s3, b, f"{pfx}/runs/{wf}/{e['step']}.json", json.dumps(e, indent=2))

    # index.json = all runs for this model (page data source)
    try:
        index = json.loads(s3.get_object(Bucket=b, Key=f"{pfx}/index.json")["Body"].read())
    except s3.exceptions.NoSuchKey:
        index = {"schema_version": SCHEMA_VERSION, "model_id": ctx["model_id"], "runs": []}
    index["runs"].append({
        "workflow": wf, "variant_id": ctx["variant_id"], "published": now(),
        "runtime_digest": ctx["runtime_digest"], "gpu_profile": ctx["gpu_profile"],
        "status": ctx["status"],
        "steps": {e["step"]: {"verdict": e["verdict"], "metrics": e["metrics"],
                              "findings": e["findings"], "artifacts": e["artifacts"]}
                  for e in envelopes},
        "config": next((e.get("config") for e in envelopes if e["step"] == "tune"), None),
    })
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


def update_registry(ctx, envelopes):
    name = ctx["model_slug"]
    rm = find_registered_model(name) or registry_call("POST", "/registered_models", {
        "name": name,
        "description": ctx["model_id"],
        "customProperties": props({"hf_repo": ctx["hf_repo"], "hf_revision": ctx["hf_revision"]}),
    })

    verdicts = {f"verdict.{e['step']}": e["verdict"] for e in envelopes}
    body = {
        "name": ctx["variant_id"],
        "registeredModelId": rm["id"],
        "author": "model-onboarding-pipeline",
        "customProperties": props({
            "model_id": ctx["model_id"],
            "runtime_digest": ctx["runtime_digest"],
            "gpu_profile": ctx["gpu_profile"],
            "lifecycle_status": ctx["status"],
            "workflow": ctx["workflow"],
            "page_index": f"s3://{ctx['bucket']}/{ctx['prefix']}/index.json",
            **verdicts,
        }),
    }
    # Same variant re-run (same weights, runtime, config, GPU) -> update, don't duplicate.
    existing = find_version(rm["id"], ctx["variant_id"])
    if existing:
        registry_call("PATCH", f"/model_versions/{existing['id']}",
                      {"customProperties": body["customProperties"]})
    else:
        registry_call("POST", f"/registered_models/{rm['id']}/versions", body)


# ------------------------------------------------------------------ lifecycle status
def set_status(ctx, status, note):
    """Lifecycle update after the page was published (e.g. hprd -> prod, prod -> rolled_back).
    Updates the registry version and appends an event to index.json; the page
    re-renders from index.json."""
    s3 = boto3.client("s3", endpoint_url=os.environ.get("S3_ENDPOINT"))
    b, pfx = ctx["bucket"], ctx["prefix"]
    index = json.loads(s3.get_object(Bucket=b, Key=f"{pfx}/index.json")["Body"].read())
    event = {"at": now(), "workflow": ctx["workflow"], "variant_id": ctx["variant_id"],
             "status": status, "note": note}
    index.setdefault("events", []).append(event)
    for r in index["runs"]:
        if r["workflow"] == ctx["workflow"]:
            r["status"] = status
    put_s3(s3, b, f"{pfx}/index.json", json.dumps(index, indent=2))

    if os.environ.get("MODEL_REGISTRY_URL"):
        rm = find_registered_model(ctx["model_slug"])
        v = find_version(rm["id"], ctx["variant_id"]) if rm else None
        if not v:
            raise RuntimeError(f"variant {ctx['variant_id']} not registered; publish first")
        registry_call("PATCH", f"/model_versions/{v['id']}",
                      {"customProperties": props({"lifecycle_status": status,
                                                  "lifecycle_updated": event["at"]})})
    return index


# ------------------------------------------------------------------ page
def fmt(v):
    if isinstance(v, float):
        return f"{v:.4g}"
    return str(v)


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
            L += [f"- `{a['name']}` — {a['uri']} (sha256 `{a['sha256'][:12]}…`)" for a in d["artifacts"]]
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
    repo = Path("/tmp/docs")
    subprocess.run(["git", "clone", "--depth", "1", os.environ["DOCS_REPO_URL"], str(repo)], check=True)
    page = repo / "models" / f"{ctx['model_slug']}.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(markdown)
    # unique per publish: the same run publishes again on status changes (prod, rollback)
    branch = f"model-page/{ctx['model_slug']}/{ctx['workflow']}-{dt.datetime.now(dt.timezone.utc):%Y%m%d%H%M%S}"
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
    p.add_argument("--runtime-digest", required=True)
    p.add_argument("--gpu-profile", required=True)
    p.add_argument("--workflow", required=True)
    p.add_argument("--status", default="hprd", help="lifecycle status after this run")
    p.add_argument("--bucket", default=os.environ.get("MODEL_PAGES_BUCKET", "model-onboarding"))
    p.add_argument("--skip-registry", action="store_true")
    p.add_argument("--skip-docs", action="store_true")
    p.add_argument("--set-status", default=None,
                   help="only update the lifecycle status of this run's variant (e.g. prod, rolled_back)")
    p.add_argument("--note", default="")
    a = p.parse_args()

    model_id = f"{a.hf_repo}@{a.hf_revision}"
    best = load("/in/tune/best_config.json") or {}
    ctx = {
        "model_id": model_id,
        "model_slug": slug(f"{a.hf_repo}-{a.hf_revision[:12]}"),
        "hf_repo": a.hf_repo,
        "hf_revision": a.hf_revision,
        "runtime_digest": a.runtime_digest,
        "gpu_profile": a.gpu_profile,
        "variant_id": variant_id(model_id, a.runtime_digest, best, a.gpu_profile),
        "workflow": a.workflow,
        "status": a.status,
        "bucket": a.bucket,
    }
    ctx["prefix"] = f"model-pages/{ctx['model_slug']}"

    if a.set_status:
        index = set_status(ctx, a.set_status, a.note)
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
                      {"name": "garak"}, ["asr"], ctx),
        adapt_summary("eval-intelligence", "/in/intelligence/summary.json",
                      {"name": "lm-eval-harness+judge"}, ["scores", "domain"], ctx),
        adapt_summary("bench-perf", "/in/perf/summary.json",
                      {"name": "guidellm"}, ["max_sustainable_req_per_s", "slo"], ctx),
    ) if e is not None]

    index = store(ctx, envelopes)
    if not a.skip_registry:
        update_registry(ctx, envelopes)
    page = render_page(ctx, index)
    Path("/out").mkdir(exist_ok=True)
    Path("/out/model_page.md").write_text(page)
    if not a.skip_docs:
        publish_page(ctx, page)

    verdicts = {e["step"]: e["verdict"] for e in envelopes}
    print(json.dumps({"model_id": model_id, "variant_id": ctx["variant_id"],
                      "verdicts": verdicts}, indent=2))

    # The page is published either way; a failed step stops the pipeline here,
    # before the HPRD notification and Gate 2.
    failed = [s for s, v in verdicts.items() if v == "fail"]
    if failed:
        print(f"Failing steps: {', '.join(failed)}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
