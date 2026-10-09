#!/usr/bin/env python3
"""
vLLM config tuner — runs inside ONE GPU pod (Argo step "tune").

Each Optuna trial:
  1. start `vllm serve` with candidate params (weights from local PVC cache)
  2. wait for /health
  3. run `vllm bench serve` against it
  4. score = output throughput at --max-concurrency, constrained by p99 TTFT / ITL SLO
  5. kill server, next trial

Outputs:
  /out/best_config.json   -> consumed by the "deploy-hprd" step (Helm values)
  /out/trials.json        -> all trials, pushed to the model page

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

import optuna

PORT = 8000


# ---------- search space ----------
def suggest_params(trial: optuna.Trial) -> dict:
    return {
        "max-num-seqs": trial.suggest_categorical("max-num-seqs", [64, 128, 256, 512]),
        "max-num-batched-tokens": trial.suggest_categorical(
            "max-num-batched-tokens", [2048, 4096, 8192, 16384]
        ),
        "gpu-memory-utilization": trial.suggest_categorical(
            "gpu-memory-utilization", [0.85, 0.90, 0.95]
        ),
        "enable-chunked-prefill": trial.suggest_categorical("enable-chunked-prefill", [True, False]),
        "kv-cache-dtype": trial.suggest_categorical("kv-cache-dtype", ["auto", "fp8"]),
    }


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


# ---------- objective ----------
def make_objective(args, out_dir: Path):
    def objective(trial: optuna.Trial) -> float:
        params = suggest_params(trial)
        tdir = out_dir / f"trial_{trial.number:03d}"
        tdir.mkdir(parents=True, exist_ok=True)
        trial.set_user_attr("params", params)

        proc = start_server(args, params, tdir / "server.log")
        try:
            if not wait_healthy(proc, args.startup_timeout):
                trial.set_user_attr("status", "server_failed")
                return 0.0
            res = run_bench(args, tdir / "bench.json")
        except Exception as e:
            trial.set_user_attr("status", f"bench_failed: {e}")
            return 0.0
        finally:
            stop_server(proc)

        tput = res.get("output_throughput", 0.0)
        ttft = res.get("p99_ttft_ms", float("inf"))
        itl = res.get("p99_itl_ms", float("inf"))
        trial.set_user_attr("metrics", {"output_throughput": tput, "p99_ttft_ms": ttft, "p99_itl_ms": itl})

        slo_ok = ttft <= args.slo_ttft_ms and itl <= args.slo_itl_ms
        trial.set_user_attr("status", "ok" if slo_ok else "slo_violated")
        return tput if slo_ok else 0.0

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
    p.add_argument("--n-trials", type=int, default=20)
    p.add_argument("--startup-timeout", type=int, default=900)
    p.add_argument("--bench-timeout", type=int, default=1800)
    p.add_argument("--study-name", default=None)
    p.add_argument("--storage", default=None, help="e.g. postgresql://... for parallel pods")
    p.add_argument("--out-dir", default="/out")
    args = p.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    study = optuna.create_study(
        study_name=args.study_name or f"tune-{args.model_id}",
        storage=args.storage,
        direction="maximize",
        load_if_exists=True,
        sampler=optuna.samplers.TPESampler(seed=42),
    )
    study.optimize(make_objective(args, out_dir), n_trials=args.n_trials)

    trials = [
        {"number": t.number, "value": t.value, **t.user_attrs}
        for t in study.trials
    ]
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

    if not study.best_trial or study.best_value <= 0:
        print("No config met the SLO", file=sys.stderr)
        sys.exit(2)  # fails the Argo step -> human looks at trials.json

    best = {
        "model_id": args.model_id,
        "tensor-parallel-size": args.tp,
        "max-model-len": args.max_model_len,
        "traffic_profile": args.profile_name,
        "max_concurrency": args.max_concurrency,
        "slo": {"ttft_p99_ms": args.slo_ttft_ms, "itl_p99_ms": args.slo_itl_ms},
        **study.best_trial.user_attrs["params"],
        "metrics": study.best_trial.user_attrs["metrics"],
    }
    (out_dir / "best_config.json").write_text(json.dumps(best, indent=2))
    print(json.dumps(best, indent=2))


if __name__ == "__main__":
    main()
