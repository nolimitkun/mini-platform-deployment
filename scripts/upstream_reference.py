#!/usr/bin/env python3
"""
Upstream reference: compares the HPRD candidate with vLLM's own CI results
(https://ci.vllm.ai, data from github.com/vllm-project/perf-eval).

Upstream methodology (perf-eval lib/run_lm_eval.sh, lib/run_vllm_bench.sh), which the
measurements here reproduce so the numbers are comparable:
  accuracy  lm_eval --model local-completions (/v1/completions, no chat template),
            gsm8k 5-shot, exact_match (strict-match and flexible-extract) with stderr
  perf      vllm bench serve --backend openai --dataset-name random
            --random-input-len ISL --random-output-len OSL --ignore-eos --max-concurrency C
            throughput per GPU = total throughput / effective parallel degree (TP x DP),
            latencies in seconds

Accuracy does not depend on the GPU: any upstream record of the same model and task is
a reference. Perf is only compared with records of the same model, device, parallel
degree and precision, at the same ISL / OSL / concurrency.

Informational: verdicts are pass | warn | no_reference, never fail (user decision); the
warnings go to the model page for the Gate 2 reviewer.

Subcommands
  fetch          query the API, keep a snapshot, plan the measurements
                 -> reference.json (+ has-eval / has-perf files for Argo `when`)
  bench          run the planned vllm bench points against the candidate, compare
                 -> perf.json
  compare-eval   compare an lm-eval output directory with the reference -> accuracy.json
"""
import argparse
import datetime as dt
import glob
import json
import math
import re
import statistics
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

EVAL_TASK, EVAL_SHOTS = "gsm8k", 5
EVAL_FILTERS = ("strict-match", "flexible-extract")
PERF_METRICS = ("tput_per_gpu", "output_tput_per_gpu", "median_ttft", "p99_ttft",
                "median_tpot", "p99_tpot")
LOWER_IS_BETTER = {"median_ttft", "p99_ttft", "median_tpot", "p99_tpot"}


# ------------------------------------------------------------------ inputs
def device_of(gpu_profile: str) -> str:
    """gpu-profile convention <device>x<count>: h200x8 -> h200, rtx5090x1 -> rtx5090."""
    return re.sub(r"x\d+$", "", gpu_profile.lower())


def parallel_degree(parallelism: dict) -> int:
    """GPUs serving one replica, upstream's `tp` column (TP x DP, x PP)."""
    return (int(parallelism.get("tensor", 1)) * int(parallelism.get("pipeline", 1))
            * int(parallelism.get("data", 1)))


def precision_of(config: dict) -> str:
    """Upstream precision tag from the checkpoint's config.json."""
    q = config.get("quantization_config") or {}
    method = str(q.get("quant_method", "")).lower()
    if method in ("fp8", "mxfp4", "nvfp4"):
        return method
    if method == "modelopt":
        algo = str(q.get("quant_algo", "")).lower()
        return "nvfp4" if "fp4" in algo else "fp8" if "fp8" in algo else algo
    if method == "compressed-tensors":
        for g in (q.get("config_groups") or {}).values():
            w = g.get("weights") or {}
            if w.get("type") == "float" and w.get("num_bits") == 8:
                return "fp8"
            if w.get("type") == "float" and w.get("num_bits") == 4:
                return "nvfp4"
        return "compressed-tensors"
    if method:
        return method
    dtype = str(config.get("torch_dtype") or config.get("dtype") or "").lower()
    return {"bfloat16": "bf16", "float16": "fp16", "float32": "fp32"}.get(dtype, dtype or "unknown")


def get_json(url: str, timeout: int = 120):
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "User-Agent": "model-onboarding-pipeline"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ reference selection
def eval_reference(rows: list) -> dict | None:
    """Latest upstream gsm8k 5-shot result (rows are duplicated per ingest: dedup by run)."""
    runs = {}
    for r in rows:
        if r.get("task") != EVAL_TASK or r.get("n_shot") != EVAL_SHOTS:
            continue
        m = {x["filter"]: {"value": x["value"], "stderr": x.get("stderr")}
             for x in r.get("metrics", []) if x.get("name") == "exact_match" and x.get("filter") in EVAL_FILTERS}
        if m:
            runs[r["run_date"]] = {"run_date": r["run_date"], "n_samples": r.get("n_samples"),
                                   "image": r.get("image"), "vllm_commit": r.get("vllm_commit"),
                                   "workload": r.get("workload"), "build": r.get("buildkite_build_url"),
                                   "exact_match": m}
    if not runs:
        return None
    latest = runs[max(runs)]
    return {**latest, "runs_in_window": len(runs)}


def shape(r) -> tuple:
    return int(r["isl"]), int(r["osl"]), int(r["conc"])


def perf_reference(rows: list, device: str, gpus: int, precision: str, max_points: int,
                   per_point: int = 5) -> dict:
    """Upstream points on the same device / parallel degree / precision. Each point keeps
    the median of its `per_point` latest runs (upstream nightlies differ run to run) and
    their spread, so the reviewer sees how noisy the reference itself is."""
    canon = lambda d: re.sub(r"[^a-z0-9]", "", (d or "").lower())     # rtx5090 = rtx_5090
    same = [r for r in rows if canon(r.get("device")) == canon(device) and str(r.get("tp")) == str(gpus)
            and r.get("precision") == precision]
    if not same:
        available = sorted({f"{r.get('device')}/tp{r.get('tp')}/{r.get('precision')}" for r in rows})
        return {"points": [], "reason": f"no upstream run on {device}/tp{gpus}/{precision}",
                "available": available}
    by_shape = {}
    for r in sorted(same, key=lambda r: r["date"], reverse=True):
        by_shape.setdefault(shape(r), []).append(r)
    # most recently measured shapes first
    shapes = sorted(by_shape, key=lambda s: by_shape[s][0]["date"], reverse=True)[:max_points]
    points = []
    for s in sorted(shapes):
        runs = by_shape[s][:per_point]
        ref = {}
        for k in PERF_METRICS:
            vals = [v for v in (num(r.get(k)) for r in runs) if v is not None]
            if vals:
                ref[k] = {"median": statistics.median(vals), "min": min(vals), "max": max(vals)}
        points.append({"isl": s[0], "osl": s[1], "conc": s[2], "runs": len(runs),
                       "latest": runs[0]["date"], "images": sorted({r["image"] for r in runs}),
                       "reference": ref})
    return {"points": points}


def bench_prompts(conc: int) -> int:
    """Upstream workloads send ~4 x concurrency requests (10 at concurrency 1)."""
    return min(max(10, 4 * conc), 2000)


# ------------------------------------------------------------------ comparisons
def compare_accuracy(ours: dict, ref: dict, z_warn: float = 2.0) -> dict:
    """ours/ref: {filter: {value, stderr}} (0-1). Difference beyond z_warn standard errors
    of the difference -> warning (either direction: higher than upstream usually means
    the measurement differs, not a better deployment).

    Only flexible-extract (is the answer right?) warns. strict-match also requires the
    few-shot "#### N" format, and small models sit on a near-tie there: measured on
    Qwen2.5-0.5B, p("####") vs p("Therefore") ~0.3 vs ~0.3 at the final line in about
    half the samples, so kernels / hardware / batching flip greedy decoding and strict-
    match moved 6 SE while flexible-extract agreed within 1.3 SE (local/RUN_REPORT.md
    section 7). A strict-only gap is a note, not a deployment signal."""
    rows, warnings, notes = [], [], []
    for f in EVAL_FILTERS:
        if f not in ours or f not in ref:
            continue
        o, r = ours[f], ref[f]
        se = math.sqrt((o.get("stderr") or 0) ** 2 + (r.get("stderr") or 0) ** 2)
        diff = o["value"] - r["value"]
        z = diff / se if se else (0.0 if diff == 0 else math.inf)
        rows.append({"filter": f, "ours": o["value"], "ours_stderr": o.get("stderr"),
                     "upstream": r["value"], "upstream_stderr": r.get("stderr"),
                     "diff": diff, "z": z})
        if abs(z) <= z_warn:
            continue
        text = f"{EVAL_TASK} {EVAL_SHOTS}-shot {f}: {o['value']:.4f} vs upstream {r['value']:.4f} ({diff:+.4f}, {z:+.1f} SE)"
        if f == "flexible-extract":
            warnings.append(text + " — " + ("check the deployment (quantization, tokenizer, chat template, parser)"
                                            if diff < 0 else "higher than upstream: check the eval setup matches"))
        else:
            notes.append(text + " — answer FORMAT only (strict '#### N'); see flexible-extract for correctness")
    return {"rows": rows, "warnings": warnings, "notes": notes}


def to_upstream_units(raw: dict, gpus: int) -> dict:
    """vllm bench serve result -> upstream's columns (ingest_perf.py): per GPU, seconds."""
    total = float(raw.get("total_token_throughput") or 0)
    out = float(raw.get("output_throughput") or 0)
    m = {"tput_per_gpu": total / gpus, "output_tput_per_gpu": out / gpus}
    for k in ("median_ttft", "p99_ttft", "median_tpot", "p99_tpot"):
        if raw.get(f"{k}_ms") is not None:
            m[k] = float(raw[f"{k}_ms"]) / 1000
    m["completed"] = raw.get("completed")
    m["failed"] = raw.get("failed", 0)
    return m


def compare_perf(ours: dict, ref: dict, warn_ratio: float) -> tuple[dict, list]:
    """ratio = ours / upstream median, oriented so that < 1 is worse for every metric.
    Only throughput and median TPOT (decode speed) warn: TTFT through the gateway is not
    what upstream measured (client next to the server)."""
    ratios, warnings = {}, []
    for k, r in ref.items():
        if k not in ours or not r["median"]:
            continue
        ratio = (r["median"] / ours[k]) if k in LOWER_IS_BETTER else (ours[k] / r["median"])
        ratios[k] = ratio
        if k in ("tput_per_gpu", "median_tpot") and ratio < warn_ratio:
            warnings.append(f"{k}: {ours[k]:.4g} vs upstream median {r['median']:.4g} "
                            f"(x{ratio:.2f} of upstream, warn below x{warn_ratio})")
    return ratios, warnings


# ------------------------------------------------------------------ subcommands
def cmd_fetch(a):
    base = a.api.rstrip("/")
    q = urllib.parse.quote(a.hf_repo, safe="")
    cfg = json.loads((Path(a.model_dir) / "config.json").read_text())
    device = a.device if a.device != "auto" else device_of(a.gpu_profile)
    precision = a.precision if a.precision != "auto" else precision_of(cfg)
    gpus = parallel_degree(json.loads(a.parallelism))
    start = (dt.date.today() - dt.timedelta(days=a.window_days)).isoformat()
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)

    eval_rows = get_json(f"{base}/api/eval?model={q}&task={EVAL_TASK}").get("rows", [])
    perf_rows = get_json(f"{base}/api/perf?model={q}&start={start}").get("rows", [])
    eval_rows = [r for r in eval_rows if r.get("run_date", "") >= start]
    (out / "snapshot.json").write_text(json.dumps(
        {"source": base, "fetched": dt.datetime.now(dt.timezone.utc).isoformat(),
         "model": a.hf_repo, "since": start, "eval": eval_rows, "perf": perf_rows}, indent=1))

    ev = eval_reference(eval_rows)
    perf = perf_reference(perf_rows, device, gpus, precision, a.max_points)
    for p in perf["points"]:
        p["num_prompts"] = bench_prompts(p["conc"])
    ref = {"source": base, "model": a.hf_repo, "since": start,
           "target": {"device": device, "gpus": gpus, "precision": precision,
                      "vllm_version": a.vllm_version},
           "eval": ev, "perf": perf}
    (out / "reference.json").write_text(json.dumps(ref, indent=2))
    (out / "has-eval").write_text("true" if ev else "false")
    (out / "has-perf").write_text("true" if perf["points"] else "false")
    print(json.dumps({"eval": bool(ev), "perf_points": len(perf["points"]),
                      "perf_reason": perf.get("reason"), "target": ref["target"]}, indent=2))


def summary(kind: str, ref: dict, rows: list, warnings: list, note: str = "") -> dict:
    return {"kind": kind, "verdict": "warn" if warnings else ("pass" if rows else "no_reference"),
            "source": ref.get("source"), "target": ref.get("target"), "rows": rows,
            "warnings": warnings, **({"note": note} if note else {})}


def cmd_compare_eval(a):
    ref = json.loads(Path(a.reference).read_text())
    if not ref.get("eval"):
        s = summary("accuracy", ref, [], [], "no upstream gsm8k 5-shot result for this model")
    else:
        res = json.loads(Path(sorted(glob.glob(f"{a.lm_eval_dir}/**/results_*.json", recursive=True))[-1]).read_text())
        r = res["results"][EVAL_TASK]
        ours = {f: {"value": r[f"exact_match,{f}"], "stderr": r.get(f"exact_match_stderr,{f}")}
                for f in EVAL_FILTERS if f"exact_match,{f}" in r}
        c = compare_accuracy(ours, ref["eval"]["exact_match"], a.z_warn)
        s = summary("accuracy", ref, c["rows"], c["warnings"])
        s["notes"] = c["notes"]
        s["upstream_run"] = {k: ref["eval"].get(k) for k in ("run_date", "image", "vllm_commit", "workload", "build")}
    Path(a.out).write_text(json.dumps(s, indent=2))
    print(json.dumps(s, indent=2))


def cmd_bench(a):
    ref = json.loads(Path(a.reference).read_text())
    gpus = ref["target"]["gpus"]
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    rows, warnings = [], []
    for p in ref["perf"]["points"]:
        name = f"isl{p['isl']}-osl{p['osl']}-conc{p['conc']}"
        cmd = ["vllm", "bench", "serve", "--backend", "openai", "--base-url", a.base_url,
               "--endpoint", "/v1/completions", "--model", a.model, "--tokenizer", a.tokenizer,
               "--dataset-name", "random", "--random-input-len", str(p["isl"]),
               "--random-output-len", str(p["osl"]), "--ignore-eos",
               "--num-prompts", str(p["num_prompts"]), "--max-concurrency", str(p["conc"]),
               "--num-warmups", str(p["conc"]), "--percentile-metrics", "ttft,tpot,itl,e2el",
               "--metric-percentiles", "50,99", "--save-result", "--result-dir", str(out),
               "--result-filename", f"{name}.json"]
        if a.trust_remote_code:              # allow-remote-code: the model's tokenizer is its own code
            cmd.append("--trust-remote-code")
        print("+", " ".join(cmd), flush=True)
        rc = subprocess.run(cmd).returncode
        f = out / f"{name}.json"
        if rc != 0 or not f.is_file():
            warnings.append(f"{name}: vllm bench serve failed (exit {rc})")
            continue
        ours = to_upstream_units(json.loads(f.read_text()), gpus)
        ratios, w = compare_perf(ours, p["reference"], a.warn_ratio)
        if ours.get("failed"):
            w.append(f"{ours['failed']} failed requests")
        warnings += [f"{name} {x}" for x in w]
        rows.append({"point": name, "ours": ours, "upstream": p["reference"],
                     "upstream_runs": p["runs"], "upstream_latest": p["latest"],
                     "upstream_images": p["images"], "ratio": ratios})
    note = ("measured through the HPRD gateway (upstream: client next to the server); "
            "ratio < 1 = worse than upstream")
    if not ref["perf"]["points"]:
        note = ref["perf"].get("reason", "no upstream perf data")
    s = summary("perf", ref, rows, warnings, note)
    s["available"] = ref["perf"].get("available")
    (out / "perf.json").write_text(json.dumps(s, indent=2))
    print(json.dumps(s, indent=2))


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--api", default="https://ci.vllm.ai")
    f.add_argument("--hf-repo", required=True)
    f.add_argument("--model-dir", required=True, help="published weights (config.json -> precision)")
    f.add_argument("--gpu-profile", required=True)
    f.add_argument("--parallelism", default='{"tensor": 1}')
    f.add_argument("--device", default="auto", help="upstream device tag; auto = from gpu-profile")
    f.add_argument("--precision", default="auto", help="upstream precision tag; auto = from config.json")
    f.add_argument("--vllm-version", default="")
    f.add_argument("--window-days", type=int, default=60)
    f.add_argument("--max-points", type=int, default=4)
    f.add_argument("--out-dir", default="/out")
    e = sub.add_parser("compare-eval")
    e.add_argument("--reference", required=True)
    e.add_argument("--lm-eval-dir", required=True)
    e.add_argument("--z-warn", type=float, default=2.0)
    e.add_argument("--out", required=True)
    b = sub.add_parser("bench")
    b.add_argument("--reference", required=True)
    b.add_argument("--base-url", required=True)
    b.add_argument("--model", required=True)
    b.add_argument("--tokenizer", required=True)
    b.add_argument("--warn-ratio", type=float, default=0.8)
    b.add_argument("--trust-remote-code", action="store_true",
                   help="load the tokenizer's own code (only with allow-remote-code)")
    b.add_argument("--out-dir", default="/out")
    a = p.parse_args()
    {"fetch": cmd_fetch, "compare-eval": cmd_compare_eval, "bench": cmd_bench}[a.cmd](a)


if __name__ == "__main__":
    main()
