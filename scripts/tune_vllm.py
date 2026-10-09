#!/usr/bin/env python3
"""
vLLM config tuner — runs inside ONE GPU pod (Argo step "tune").

Each vLLM start is a full weights load + compile + CUDA graph capture: for a
TB-class model that is the dominant cost of the whole pipeline, so starts are
budgeted explicitly (1 + --n-trials):

Reference pass (with --reference-handoff), on vLLM DEFAULT settings:
  1. start `vllm serve` with no tuning flags = the reference config
  2. hand the server over to the lm-eval sidecar (handoff dir: ready -> done|failed);
     its scores become the served-vs-reference baseline of eval-intelligence
  3. then bench it like a trial: the defaults are a candidate too

Each Optuna trial:
  1. start `vllm serve` with candidate params (weights from local PVC cache)
  2. wait for /health
  3. run `vllm bench serve` against it
  4. score = output throughput at --max-concurrency, constrained by p99 TTFT / ITL SLO
  5. kill server, next trial
--seed-config enqueues known-good configs first (e.g. the previous prod
best_config.json): with a good seed a handful of trials is enough.
--n-trials 0 = reference pass only (keep the defaults).

Outputs:
  /out/best_config.json   -> consumed by the "deploy-hprd" step (Helm values)
  /out/trials.json        -> reference pass + all trials, pushed to the model page
  /out/reference.json     -> reference scores {"task": score_0_100}

Parallel mode: run N pods with the same --study-name and --storage (Postgres URL),
Optuna coordinates trials across pods.

Workload: pass --dataset-path with the traffic profile's prompts (same profile and
SLO as the formal GuideLLM bench), so the config is tuned for the load it will be
validated on. Without it, a fixed-length random dataset is used (smoke tests only).

NOTE: `vllm bench serve` flags and result JSON keys change between vLLM versions.
Check them against the runtime image you pinned in "vllm runtime sync".
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

PORT = 8000


# ---------- search space ----------
SPACE = {
    "max-num-seqs": [64, 128, 256, 512],
    "max-num-batched-tokens": [2048, 4096, 8192, 16384],
    "gpu-memory-utilization": [0.85, 0.90, 0.95],
    "enable-chunked-prefill": [True, False],
    "kv-cache-dtype": ["auto", "fp8"],
}


def suggest_params(trial) -> dict:
    return {k: trial.suggest_categorical(k, v) for k, v in SPACE.items()}


def seed_params(seed) -> list:
    """Starting points from --seed-config: a JSON object or a list of them.

    Only search-space keys with a value inside the space are kept (a previous
    best_config.json also carries model_id, metrics, tp...); Optuna samples the
    missing keys. Seeds left empty after filtering are dropped.
    """
    seeds = seed if isinstance(seed, list) else [seed]
    out = []
    for cfg in seeds:
        kept = {}
        for k, v in (cfg or {}).items():
            if k not in SPACE:
                continue
            if v in SPACE[k]:
                kept[k] = v
            else:
                print(f"seed: {k}={v!r} is outside the search space {SPACE[k]}, ignored",
                      file=sys.stderr)
        if kept:
            out.append(kept)
    return out


# ---------- server lifecycle ----------
def start_server(args, params: dict, log_path: Path) -> subprocess.Popen:
    cmd = [
        "vllm", "serve", args.model_path,
        "--served-model-name", args.model_id,
        "--port", str(PORT),
        "--tensor-parallel-size", str(args.tp),
        "--max-model-len", str(args.max_model_len),
    ]
    for k, v in params.items():
        if isinstance(v, bool):
            if v:
                cmd.append(f"--{k}")
        else:
            cmd += [f"--{k}", str(v)]
    log = open(log_path, "w")
    return subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)


def wait_healthy(proc: subprocess.Popen, timeout: int) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:  # crashed (OOM, bad combo...)
            return False
        try:
            with urllib.request.urlopen(f"http://localhost:{PORT}/health", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(5)
    return False


def stop_server(proc: subprocess.Popen):
    if proc.poll() is None:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        try:
            proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    time.sleep(10)  # let GPU memory free up


# ---------- benchmark ----------
def run_bench(args, result_file: Path) -> dict:
    cmd = [
        "vllm", "bench", "serve",
        "--backend", "vllm",
        "--model", args.model_id,
        "--tokenizer", args.model_path,
        "--port", str(PORT),
        "--num-prompts", str(args.num_prompts),
        "--request-rate", str(args.request_rate),
        # Fixed concurrency = the expected production load. With an unbounded burst
        # (rate inf, no cap) p99 TTFT is pure queueing: every config misses the SLO
        # and throughput itself degrades under overload.
        "--max-concurrency", str(args.max_concurrency),
        "--percentile-metrics", "ttft,itl,e2el",
        "--metric-percentiles", "50,99",
        "--save-result",
        "--result-dir", str(result_file.parent),
        "--result-filename", result_file.name,
    ]
    if args.dataset_path:
        # jsonl, one {"prompt": ..., "output_tokens": ...} per line, generated from the
        # same traffic profile as the GuideLLM trace. Check the custom dataset flags
        # of your pinned vLLM version (`vllm bench serve --help`).
        # --custom-output-len -1: use each row's output_tokens (default 256 overrides
        # them, which would tune for a different output profile than GuideLLM replays).
        cmd += ["--dataset-name", "custom", "--dataset-path", args.dataset_path,
                "--custom-output-len", "-1"]
    else:
        cmd += ["--dataset-name", "random",
                "--random-input-len", str(args.input_len),
                "--random-output-len", str(args.output_len)]
    subprocess.run(cmd, check=True, timeout=args.bench_timeout)
    return json.loads(result_file.read_text())


def score(args, res: dict) -> tuple:
    """(value, metrics, status) of one bench result: throughput if the SLO holds, else 0."""
    tput = res.get("output_throughput", 0.0)
    ttft = res.get("p99_ttft_ms", float("inf"))
    itl = res.get("p99_itl_ms", float("inf"))
    metrics = {"output_throughput": tput, "p99_ttft_ms": ttft, "p99_itl_ms": itl}
    slo_ok = ttft <= args.slo_ttft_ms and itl <= args.slo_itl_ms
    return (tput if slo_ok else 0.0), metrics, ("ok" if slo_ok else "slo_violated")


# ---------- reference pass ----------
def wait_handoff(hand: Path, proc: subprocess.Popen, timeout: int) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        for state in ("done", "failed"):
            if (hand / state).exists():
                return state
        if proc.poll() is not None:
            return "server_died"
        time.sleep(10)
    return "timeout"


def reference_pass(args, out_dir: Path) -> dict:
    """One server on vLLM defaults: lm-eval reference scores, then a bench."""
    hand = Path(args.reference_handoff)
    tdir = out_dir / "reference"
    tdir.mkdir(parents=True, exist_ok=True)
    rec = {"number": "reference", "value": 0.0, "params": {}}
    t0 = time.time()
    proc = start_server(args, {}, tdir / "server.log")
    try:
        if not wait_healthy(proc, args.startup_timeout):
            sys.exit(f"reference server did not become healthy within {args.startup_timeout}s "
                     f"(see {tdir / 'server.log'})")
        rec["startup_s"] = round(time.time() - t0)
        (hand / "model").write_text(args.model_id)
        (hand / "ready").touch()
        state = wait_handoff(hand, proc, args.reference_timeout)
        if state != "done":
            sys.exit(f"reference eval {state} (see the reference-eval sidecar log)")
        (out_dir / "reference.json").write_text((hand / "reference.json").read_text())
        try:
            rec["value"], rec["metrics"], rec["status"] = score(args, run_bench(args, tdir / "bench.json"))
        except Exception as e:
            rec["status"] = f"bench_failed: {e}"
    finally:
        stop_server(proc)
    return rec


def best_of(records: list):
    """Highest-scoring record that met the SLO (reference pass included), or None."""
    ok = [r for r in records if r.get("status") == "ok" and (r.get("value") or 0) > 0]
    return max(ok, key=lambda r: r["value"]) if ok else None


# ---------- objective ----------
def make_objective(args, out_dir: Path):
    def objective(trial) -> float:
        params = suggest_params(trial)
        tdir = out_dir / f"trial_{trial.number:03d}"
        tdir.mkdir(parents=True, exist_ok=True)
        trial.set_user_attr("params", params)

        t0 = time.time()
        proc = start_server(args, params, tdir / "server.log")
        try:
            if not wait_healthy(proc, args.startup_timeout):
                trial.set_user_attr("status", "server_failed")
                return 0.0
            trial.set_user_attr("startup_s", round(time.time() - t0))
            res = run_bench(args, tdir / "bench.json")
        except Exception as e:
            trial.set_user_attr("status", f"bench_failed: {e}")
            return 0.0
        finally:
            stop_server(proc)

        value, metrics, status = score(args, res)
        trial.set_user_attr("metrics", metrics)
        trial.set_user_attr("status", status)
        return value

    return objective


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--model-id", required=True)
    p.add_argument("--model-path", required=True, help="local path (PVC cache)")
    p.add_argument("--tp", type=int, default=1, help="fixed per hardware profile")
    p.add_argument("--max-model-len", type=int, default=8192)
    p.add_argument("--dataset-path", default=None, help="traffic profile prompts (jsonl)")
    p.add_argument("--profile-name", default="random")
    p.add_argument("--input-len", type=int, default=1024)
    p.add_argument("--output-len", type=int, default=256)
    p.add_argument("--num-prompts", type=int, default=500)
    p.add_argument("--request-rate", default="inf")
    p.add_argument("--max-concurrency", type=int, default=64,
                   help="in-flight requests during the bench (expected production concurrency)")
    p.add_argument("--slo-ttft-ms", type=float, default=1000)
    p.add_argument("--slo-itl-ms", type=float, default=50)
    p.add_argument("--n-trials", type=int, default=20,
                   help="Optuna trials after the reference pass (0 = keep the defaults)")
    p.add_argument("--seed-config", default="{}",
                   help="JSON object or list: configs to try first (e.g. previous prod best_config)")
    p.add_argument("--reference-handoff", default=None,
                   help="shared dir with the lm-eval sidecar; enables the reference pass")
    p.add_argument("--reference-timeout", type=int, default=6 * 3600)
    p.add_argument("--startup-timeout", type=int, default=1800,
                   help="one vLLM start (load + compile + CUDA graphs); hours for TB-class models")
    p.add_argument("--bench-timeout", type=int, default=1800)
    p.add_argument("--study-name", default=None)
    p.add_argument("--storage", default=None, help="e.g. postgresql://... for parallel pods")
    p.add_argument("--out-dir", default="/out")
    args = p.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    trials = [reference_pass(args, out_dir)] if args.reference_handoff else []

    if args.n_trials > 0:
        import optuna   # not needed for a reference-only run
        study = optuna.create_study(
            study_name=args.study_name or f"tune-{args.model_id}",
            storage=args.storage,
            direction="maximize",
            load_if_exists=True,
            sampler=optuna.samplers.TPESampler(seed=42),
        )
        for params in seed_params(json.loads(args.seed_config)):
            study.enqueue_trial(params, skip_if_exists=True)
        study.optimize(make_objective(args, out_dir), n_trials=args.n_trials)
        trials += [{"number": t.number, "value": t.value, **t.user_attrs} for t in study.trials]
    (out_dir / "trials.json").write_text(json.dumps(trials, indent=2))

    # A trial scores 0 both when the config misses the SLO and when the bench
    # itself is broken (missing deps, wrong flags). Only the first is a tuning
    # result: if no trial produced a measurement, report a tool failure.
    measured = [t for t in trials if t.get("status") in ("ok", "slo_violated")]
    if not measured:
        statuses = sorted({str(t.get("status")) for t in trials})
        print(f"No trial produced a benchmark result (tool or runtime problem): {statuses}",
              file=sys.stderr)
        sys.exit(3)

    best_rec = best_of(trials)
    if best_rec is None:
        print("No config met the SLO", file=sys.stderr)
        sys.exit(2)  # fails the Argo step -> human looks at trials.json

    best = {
        "model_id": args.model_id,
        "tensor-parallel-size": args.tp,
        "max-model-len": args.max_model_len,
        "traffic_profile": args.profile_name,
        "max_concurrency": args.max_concurrency,
        "slo": {"ttft_p99_ms": args.slo_ttft_ms, "itl_p99_ms": args.slo_itl_ms},
        **best_rec["params"],
        "metrics": best_rec["metrics"],
    }
    (out_dir / "best_config.json").write_text(json.dumps(best, indent=2))
    print(json.dumps(best, indent=2))


if __name__ == "__main__":
    main()
