#!/usr/bin/env python3
"""
vLLM config tuner (Argo step "tune").

Backends:
  --backend llmisvc (pipeline): runs as a CPU pod in the tools cluster. Each start is a
      rollout of ONE trial LLMInferenceService (<slug>-tune) in the HPRD cluster, through
      a kubeconfig scoped to the HPRD trial namespace, rendered by render_llmisvc.py: the
      exact serving path (KServe, gateway, scheduler, weight store) the release will use.
      Bench and reference eval go through the HPRD gateway. The object is deleted at the end.
  --backend local: `vllm serve` subprocesses in this pod (needs a GPU; local experiments).

Each vLLM start is a full weights load + compile + CUDA graph capture: for a
TB-class model that is the dominant cost of the whole pipeline, so starts are
budgeted explicitly (1 + --n-trials):

Reference pass (with --reference-handoff), on vLLM DEFAULT settings:
  1. start `vllm serve` with no tuning flags = the reference config
  2. hand the server over to the lm-eval sidecar (handoff dir: ready -> done|failed);
     its scores become the served-vs-reference baseline of eval-intelligence
  3. then bench it like a trial: the defaults are a candidate too

Each Optuna trial:
  1. start the server with candidate params
  2. wait until it is up (llmisvc: every workload pod on the new spec and Ready, and
     /v1/models answering through the gateway)
  3. run `vllm bench serve` against it
  4. score = output throughput at --max-concurrency, constrained by p99 TTFT / ITL SLO
  5. stop (local) / roll out the next trial (llmisvc), next trial
--seed-config enqueues known-good configs first (e.g. the previous prod
best_config.json): with a good seed a handful of trials is enough.
--recipe-seed (the vLLM recipe for this model and hardware, recipe_reference.py) is
enqueued next; its values outside the search space are ADDED to it, so the recipe's
config is tried exactly. Neither is trusted: the measured best wins.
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
import hashlib
import importlib.metadata
import json
import re
import math
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import render_llmisvc  # noqa: E402  (same ConfigMap as this script)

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


def serving_config(text: str) -> dict:
    """--serving-config: fixed vLLM flags of this model on this hardware, applied to every
    start (reference pass, trials, releases) and never searched: e.g. enforce-eager where
    CUDA graphs do not fit, a reasoning or tool-call parser, max-model-len."""
    cfg = json.loads(text or "{}")
    if not isinstance(cfg, dict):
        raise ValueError("--serving-config must be a JSON object of vLLM flags")
    for k, v in cfg.items():
        if not re.fullmatch(r"[a-z][a-z0-9-]*", k):
            raise ValueError(f"--serving-config: {k!r} is not a vLLM flag name (no leading --)")
        if k in SPACE:
            raise ValueError(f"--serving-config: {k} is tuned; seed it with --seed-config instead")
        if k in render_llmisvc.IGNORED:
            raise ValueError(f"--serving-config: {k} is set by the pipeline itself")
        if not isinstance(v, (str, int, float, bool)):
            raise ValueError(f"--serving-config: {k} must be a string, number or boolean")
    return cfg


def invalid_reason(params: dict, max_model_len: int):
    """Combinations vLLM refuses at startup: rejected before spending a cold start
    (tens of minutes for a TB-class model) on a server that cannot come up."""
    if (params.get("enable-chunked-prefill") is False
            and params.get("max-num-batched-tokens", max_model_len) < max_model_len):
        return (f"chunked prefill off needs max-num-batched-tokens >= max-model-len "
                f"({params['max-num-batched-tokens']} < {max_model_len})")
    return None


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


def add_to_space(seed: dict) -> dict:
    """Recipe values outside the space become candidates (a verified config, e.g.
    max-num-seqs 5 for Kimi-K3 on Hopper, must be tried as is, not dropped)."""
    added = {}
    for k, v in (seed or {}).items():
        if k in SPACE and v not in SPACE[k]:
            SPACE[k] = SPACE[k] + [v]
            added[k] = v
    if added:
        print(f"recipe seed: added to the search space {added}", file=sys.stderr)
    return added


# ---------- server lifecycle ----------
def kubectl(*a, input=None) -> str:
    return subprocess.run(["kubectl", *a], input=input, text=True, check=True,
                          capture_output=True).stdout


class LlmisvcServer:
    """One trial = one rollout of the trial LLMInferenceService in the HPRD cluster."""

    def __init__(self, args, params: dict, log_path: Path):
        self.args, self.log_path = args, log_path
        self.name, self.ns = args.llmisvc_name, args.llmisvc_namespace
        obj = render_llmisvc.render(
            model_id=args.model_id, name=self.name, namespace=self.ns, image=args.image,
            weights_uri=args.weights_uri,
            vllm_config={"max-model-len": args.max_model_len, **args.fixed, **params},
            parallelism=json.loads(args.parallelism), startup_timeout=args.startup_timeout,
            load_format=args.load_format, compile_cache_pvc=args.compile_cache_pvc,
            gateway_ref=args.gateway_ref, api_key_secret=args.api_key_secret,
            trial=log_path.parent.name, labels={"onboarding/role": "tune"},
            s3_endpoint=args.s3_endpoint)
        self.hash = render_llmisvc.spec_hash(obj)
        self.base_url = render_llmisvc.served_url(args.gateway_url, self.ns, self.name)
        self.failed = False
        kubectl("apply", "-f", "-", input=json.dumps(obj))

    def poll(self):
        return 1 if self.failed else None

    def _api_ok(self) -> bool:
        req = urllib.request.Request(f"{self.base_url}/v1/models", headers={
            "Authorization": f"Bearer {os.environ.get('OPENAI_API_KEY', '')}"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                ids = [m["id"] for m in json.load(r).get("data", [])]
                return self.args.model_id in ids
        except Exception:
            return False

    def wait_healthy(self, timeout: int) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            pods = json.loads(kubectl("-n", self.ns, "get", "pods", "-o", "json",
                                      "-l", render_llmisvc.pod_selector(self.name)))["items"]
            state = render_llmisvc.rollout_state(pods, self.hash, 1)
            if state == "failed":
                self.failed = True
                return False
            if state == "ready" and self._api_ok():
                return True
            time.sleep(10)
        return False

    def stop(self):
        # trials replace each other by rollout: keep this trial's server log now (it is
        # exported with the tuning results); a crash-looping container's last attempt too
        sel = render_llmisvc.pod_selector(self.name)
        parts = []
        for extra in ([], ["--previous"]):
            try:
                parts.append(kubectl("-n", self.ns, "logs", "--tail=2000", "-c", "main", "-l", sel, *extra))
            except subprocess.CalledProcessError as e:
                if not extra:
                    parts.append(f"could not read logs: {e.stderr}")
        self.log_path.write_text("\n--- previous container ---\n".join(p for p in parts if p))



def delete_llmisvc(ns: str, name: str):
    subprocess.run(["kubectl", "-n", ns, "delete", "llminferenceservice", name,
                    "--ignore-not-found", "--wait=false"], check=False)


def start_server(args, params: dict, log_path: Path):
    if args.backend == "llmisvc":
        srv = LlmisvcServer(args, params, log_path)
        args.base_url = srv.base_url
        return srv
    args.base_url = f"http://localhost:{PORT}"
    cmd = [
        "vllm", "serve", args.model_path,
        "--served-model-name", args.model_id,
        "--port", str(PORT),
        "--tensor-parallel-size", str(args.tp),
        "--max-model-len", str(args.max_model_len),
    ]
    # same flag semantics as the releases: False = --no-<flag> (dropping it kept the
    # vLLM default, so "chunked prefill off" was never actually tried)
    cmd += render_llmisvc.vllm_flags({**args.fixed, **params})
    log = open(log_path, "w")
    return subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)


def wait_healthy(proc, timeout: int) -> bool:
    if isinstance(proc, LlmisvcServer):
        return proc.wait_healthy(timeout)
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


def stop_server(proc):
    if isinstance(proc, LlmisvcServer):
        proc.stop()
        return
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
        "--base-url", args.base_url,      # OPENAI_API_KEY from the env (llmisvc: HPRD key)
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
    if (getattr(args, "fixed", None) or {}).get("trust-remote-code"):
        # the server runs the model's own tokenizer code (an audited exception,
        # allow-remote-code); the client must load the same tokenizer, or a model whose
        # chat template lives in that code has none and every prompt fails
        cmd.append("--trust-remote-code")
    subprocess.run(cmd, check=True, timeout=args.bench_timeout)
    return json.loads(result_file.read_text())


def score(args, res: dict) -> tuple:
    """(value, metrics, status) of one bench result: throughput if the SLO holds, else 0."""
    keys = ("output_throughput", "p99_ttft_ms", "p99_itl_ms")
    if not isinstance(res, dict):
        return 0.0, {}, "bench_invalid: result must be an object"
    metrics = {k: (res.get(k) if type(res.get(k)) in (int, float)
                   and math.isfinite(res[k]) else None) for k in keys}
    completed = res.get("completed")
    failed = res.get("failed")
    # Older vLLM releases report one error string per request instead of a
    # `failed` count. Both forms must establish that every request succeeded.
    errors = res.get("errors")
    if failed is None and isinstance(errors, list) and all(isinstance(e, str) for e in errors):
        failed = sum(bool(e) for e in errors)
        if type(completed) is int and len(errors) != completed + failed:
            return 0.0, metrics, "bench_invalid: request/error counts disagree"
    metrics.update(completed=completed if type(completed) is int else None,
                   failed=failed if type(failed) is int else None)
    if type(completed) is not int or completed != args.num_prompts or completed < 1:
        return 0.0, metrics, "bench_invalid: incomplete benchmark request count"
    if errors is not None and (not isinstance(errors, list) or not all(isinstance(e, str) for e in errors)):
        return 0.0, metrics, "bench_invalid: errors must be a list of strings"
    if type(failed) is not int or failed != 0 or (isinstance(errors, list) and any(errors)):
        return 0.0, metrics, "bench_invalid: failed requests or missing failure count"
    for key in keys:
        value = metrics[key]
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            # Nonfinite values must not leak into the JSON artifacts.
            metrics[key] = None
            return 0.0, metrics, f"bench_invalid: {key} must be a finite nonnegative number"
    tput, ttft, itl = (metrics[k] for k in keys)
    if tput == 0:
        return 0.0, metrics, "bench_invalid: output throughput must be positive"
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
        (hand / "url").write_text(args.base_url)          # sidecar: <url>/v1/chat/completions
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
        trial.set_user_attr("experiment_hash", args.experiment_hash)
        reason = invalid_reason(params, args.max_model_len)
        if reason:
            trial.set_user_attr("status", f"invalid_config: {reason}")
            return 0.0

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
    p.add_argument("--model-path", required=True,
                   help="weights dir: served by the local backend, tokenizer for the bench")
    p.add_argument("--backend", choices=["local", "llmisvc"], default="local")
    # --- llmisvc backend: the trial LLMInferenceService in the HPRD cluster ---
    p.add_argument("--image", help="runtime image@sha256")
    p.add_argument("--weights-uri", help="s3://<bucket>/<repo>/<rev> (or pvc://<claim>/<path>)")
    p.add_argument("--s3-endpoint", default="", help="weight store endpoint, for s3:// weights")
    p.add_argument("--parallelism", default='{"tensor": 1}')
    p.add_argument("--llmisvc-name")
    p.add_argument("--llmisvc-namespace")
    p.add_argument("--gateway-url", help="HPRD gateway base URL")
    p.add_argument("--gateway-ref", default="", help="namespace/name of the HPRD Gateway")
    p.add_argument("--api-key-secret", default="", help="Secret (in the HPRD namespace) with the API key")
    p.add_argument("--load-format", default="runai_streamer")
    p.add_argument("--compile-cache-pvc", default="vllm-compile-cache")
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
    p.add_argument("--serving-config", default="{}",
                   help="JSON object: fixed vLLM flags for every start and the releases (not searched)")
    p.add_argument("--recipe-seed", default="{}",
                   help="JSON object: the vLLM recipe's values of search-space keys (tried after --seed-config)")
    p.add_argument("--reference-handoff", default=None,
                   help="shared dir with the lm-eval sidecar; enables the reference pass")
    p.add_argument("--reference-timeout", type=int, default=6 * 3600)
    p.add_argument("--startup-timeout", type=int, default=1800,
                   help="one vLLM start (load + compile + CUDA graphs); hours for TB-class models")
    p.add_argument("--bench-timeout", type=int, default=1800)
    p.add_argument("--study-name", default=None)
    p.add_argument("--storage", default=None, help="e.g. postgresql://... for parallel pods")
    p.add_argument("--experiment-context", default="{}",
                   help="JSON object identifying hardware/serving stack for persisted studies")
    p.add_argument("--out-dir", default="/out")
    args = p.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        args.fixed = serving_config(args.serving_config)
    except ValueError as e:
        p.error(str(e))

    if args.backend == "llmisvc":
        missing = [k for k in ("image", "weights_uri", "llmisvc_name", "llmisvc_namespace", "gateway_url")
                   if not getattr(args, k)]
        if missing:
            p.error(f"--backend llmisvc needs {', '.join('--' + m.replace('_', '-') for m in missing)}")
        args.tp = json.loads(args.parallelism).get("tensor", 1)
    try:
        trials = run_study(args, out_dir)
    finally:
        if args.backend == "llmisvc":    # frees the HPRD GPUs whatever happened
            delete_llmisvc(args.llmisvc_namespace, args.llmisvc_name)
    finalize(args, out_dir, trials)


def experiment_hash(args) -> str:
    """A persisted study can share measurements only for identical experiment inputs."""
    def file_hash(path):
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    context = json.loads(args.experiment_context)
    if not isinstance(context, dict):
        raise ValueError("--experiment-context must be a JSON object")
    if args.storage and not context:
        raise ValueError("--storage requires --experiment-context identifying hardware and serving stack")
    try:
        vllm_version = importlib.metadata.version("vllm")
    except importlib.metadata.PackageNotFoundError:
        vllm_version = None
    fields = ("model_id", "backend", "model_path", "image", "weights_uri", "tp", "max_model_len",
              "llmisvc_name", "llmisvc_namespace", "gateway_url", "gateway_ref", "load_format",
              "compile_cache_pvc", "profile_name", "input_len", "output_len", "num_prompts",
              "request_rate", "max_concurrency", "slo_ttft_ms", "slo_itl_ms", "bench_timeout")
    inputs = {k: getattr(args, k, None) for k in fields}
    inputs.update(context=context, parallelism=json.loads(args.parallelism),
                  search_space=SPACE, vllm_version=vllm_version,
                  dataset_sha256=file_hash(args.dataset_path) if args.dataset_path else None,
                  tuner_sha256=file_hash(__file__), renderer_sha256=file_hash(render_llmisvc.__file__))
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, allow_nan=False).encode()).hexdigest()


def run_study(args, out_dir: Path) -> list:
    if args.n_trials > 0:
        recipe = json.loads(args.recipe_seed)
        add_to_space(recipe)
        args.experiment_hash = experiment_hash(args)
    trials = [reference_pass(args, out_dir)] if args.reference_handoff else []
    if args.n_trials > 0:
        import optuna   # not needed for a reference-only run
        study = optuna.create_study(
            study_name=f"{args.study_name or f'tune-{args.model_id}'}-{args.experiment_hash[:24]}",
            storage=args.storage,
            direction="maximize",
            load_if_exists=True,
            sampler=optuna.samplers.TPESampler(seed=42),
        )
        for params in seed_params(json.loads(args.seed_config)) + seed_params(recipe):
            study.enqueue_trial(params, skip_if_exists=True)
        study.optimize(make_objective(args, out_dir), n_trials=args.n_trials)
        trials += [{"number": t.number, "value": t.value, **t.user_attrs} for t in study.trials
                   if t.user_attrs.get("experiment_hash") == args.experiment_hash]
    return trials


def finalize(args, out_dir: Path, trials: list):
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
        "parallelism": json.loads(args.parallelism) if args.backend == "llmisvc" else {"tensor": args.tp},
        "max-model-len": args.max_model_len,
        "traffic_profile": args.profile_name,
        "max_concurrency": args.max_concurrency,
        "slo": {"ttft_p99_ms": args.slo_ttft_ms, "itl_p99_ms": args.slo_itl_ms},
        **args.fixed,
        **best_rec["params"],
        "metrics": best_rec["metrics"],
    }
    (out_dir / "best_config.json").write_text(json.dumps(best, indent=2))
    print(json.dumps(best, indent=2))


if __name__ == "__main__":
    main()
