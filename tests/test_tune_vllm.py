"""Unit tests for tune_vllm.py: seeds, best-config selection, reference pass handoff.

vLLM is never started: server lifecycle and bench are replaced by fakes.
"""
import argparse
import importlib.util
import json
import threading
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("tune_vllm", ROOT / "scripts" / "tune_vllm.py")
tv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tv)


def test_seed_keeps_only_search_space_values(capsys):
    prev_best = {"model_id": "x@y", "tensor-parallel-size": 8, "metrics": {},
                 "max-num-seqs": 256, "kv-cache-dtype": "fp8", "gpu-memory-utilization": 0.99}
    assert tv.seed_params(prev_best) == [{"max-num-seqs": 256, "kv-cache-dtype": "fp8"}]
    assert "outside the search space" in capsys.readouterr().err


def test_seed_list_and_empty():
    assert tv.seed_params({}) == []
    assert tv.seed_params([{"max-num-seqs": 64}, {"foo": 1}]) == [{"max-num-seqs": 64}]


def test_recipe_seed_is_tried_exactly(monkeypatch):
    # Kimi-K3 on Hopper: max-num-seqs 5 and gpu-memory-utilization 0.97 are outside the space
    monkeypatch.setattr(tv, "SPACE", {k: list(v) for k, v in tv.SPACE.items()})
    recipe = {"max-num-seqs": 5, "max-num-batched-tokens": 4096, "gpu-memory-utilization": 0.97}
    assert tv.add_to_space(recipe) == {"max-num-seqs": 5, "gpu-memory-utilization": 0.97}
    assert tv.seed_params(recipe) == [recipe]                 # nothing dropped any more
    assert tv.add_to_space(recipe) == {}                      # idempotent


def test_best_of_includes_the_reference_pass():
    recs = [{"number": "reference", "status": "ok", "value": 900.0, "params": {}},
            {"number": 0, "status": "ok", "value": 800.0, "params": {"max-num-seqs": 64}},
            {"number": 1, "status": "slo_violated", "value": 0.0, "params": {}},
            {"number": 2, "status": "server_failed", "value": 0.0}]
    assert tv.best_of(recs)["number"] == "reference"
    assert tv.best_of(recs[1:])["number"] == 0
    assert tv.best_of(recs[2:]) is None


class FakeProc:
    def poll(self):
        return None


def args(tmp_path, **kw):
    a = dict(model_id="org/m@abc", startup_timeout=5, reference_timeout=5,
             reference_handoff=str(tmp_path / "handoff"), slo_ttft_ms=1000, slo_itl_ms=50,
             num_prompts=500)
    a.update(kw)
    (tmp_path / "handoff").mkdir(exist_ok=True)
    return argparse.Namespace(**a)


@pytest.fixture
def fake_server(monkeypatch):
    calls = []
    def start(a, params, log):
        calls.append(params)
        a.base_url = "http://gw/model-hprd/m-tune"
        return FakeProc()
    monkeypatch.setattr(tv, "start_server", start)
    monkeypatch.setattr(tv, "wait_healthy", lambda proc, t: True)
    monkeypatch.setattr(tv, "stop_server", lambda proc: None)
    monkeypatch.setattr(tv, "run_bench", lambda a, f: {"output_throughput": 500.0,
                                                       "p99_ttft_ms": 300, "p99_itl_ms": 20,
                                                       "completed": 500, "failed": 0})
    return calls


def sidecar(hand: Path, outcome="done"):
    # what the lm-eval sidecar does: wait for ready, write scores, signal
    def run():
        while not (hand / "ready").exists():
            time.sleep(0.05)
        assert (hand / "model").read_text() == "org/m@abc"
        assert (hand / "url").read_text() == "http://gw/model-hprd/m-tune"
        (hand / "reference.json").write_text(json.dumps({"ifeval": 70.0}))
        (hand / outcome).touch()
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def test_reference_pass_uses_defaults_then_benches(tmp_path, fake_server, monkeypatch):
    monkeypatch.setattr(tv.time, "sleep", lambda s: None)
    a = args(tmp_path)
    sidecar(Path(a.reference_handoff))
    rec = tv.reference_pass(a, tmp_path / "out")
    assert fake_server == [{}]                      # one start, no tuning flags
    assert rec["status"] == "ok" and rec["value"] == 500.0 and rec["params"] == {}
    assert json.loads((tmp_path / "out" / "reference.json").read_text()) == {"ifeval": 70.0}


def test_reference_eval_failure_fails_the_step(tmp_path, fake_server, monkeypatch):
    monkeypatch.setattr(tv.time, "sleep", lambda s: None)
    a = args(tmp_path)
    sidecar(Path(a.reference_handoff), outcome="failed")
    with pytest.raises(SystemExit, match="reference eval failed"):
        tv.reference_pass(a, tmp_path / "out")


class FakeKubectl:
    """Records kubectl calls; answers `get pods` from a scripted list of pod lists."""
    def __init__(self, pod_states):
        self.calls, self.pod_states = [], list(pod_states)

    def __call__(self, *a, input=None):
        self.calls.append((a, input))
        if "pods" in a and "get" in a:
            pods = self.pod_states.pop(0) if len(self.pod_states) > 1 else self.pod_states[0]
            return json.dumps({"items": pods})
        return ""


def llm_args(tmp_path):
    return argparse.Namespace(
        model_id="org/m@" + "0" * 40, max_model_len=8192, backend="llmisvc",
        image="registry.internal/runtimes/vllm-openai@sha256:" + "a" * 64,
        weights_uri="pvc://model-weights/models/org--m/" + "0" * 40, parallelism='{"tensor": 1}',
        llmisvc_name="m-tune", llmisvc_namespace="model-hprd", gateway_url="http://gw",
        gateway_ref="kserve/gw-hprd", api_key_secret="hprd-model-key", load_format="runai_streamer",
        compile_cache_pvc="vllm-compile-cache", startup_timeout=60, s3_endpoint="", fixed={})


def pod(h, ready=True, waiting=""):
    return {"metadata": {}, "spec": {"containers": [{"env": [{"name": "ONBOARDING_SPEC", "value": h}]}]},
            "status": {"conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
                       "containerStatuses": [{"restartCount": 0,
                                              "state": {"waiting": {"reason": waiting}} if waiting else {}}]}}


def test_llmisvc_trial_applies_rendered_spec_and_waits_for_new_pods(tmp_path, monkeypatch):
    monkeypatch.setattr(tv.time, "sleep", lambda s: None)
    a = llm_args(tmp_path)
    (tmp_path / "trial_002").mkdir()
    fk = FakeKubectl([[]])
    monkeypatch.setattr(tv, "kubectl", fk)
    srv = tv.start_server(a, {"max-num-seqs": 128}, tmp_path / "trial_002" / "server.log")
    applied = json.loads(fk.calls[0][1])
    assert fk.calls[0][0][:2] == ("apply", "-f")
    assert applied["metadata"] == {**applied["metadata"], "name": "m-tune", "namespace": "model-hprd"}
    envs = {e["name"]: e.get("value") for e in applied["spec"]["template"]["containers"][0]["env"]}
    assert envs["ONBOARDING_TRIAL"] == "trial_002" and "--max-num-seqs 128" in envs["VLLM_ADDITIONAL_ARGS"]
    assert a.base_url == "http://gw/model-hprd/m-tune"
    # old pod still serving, then new pod not ready, then new pod ready + API answers
    fk.pod_states = [[pod("old")], [pod(srv.hash, ready=False)], [pod(srv.hash)]]
    monkeypatch.setattr(srv, "_api_ok", lambda: True)
    assert tv.wait_healthy(srv, 60) is True
    assert srv.poll() is None


def test_llmisvc_trial_crashloop_fails_fast(tmp_path, monkeypatch):
    monkeypatch.setattr(tv.time, "sleep", lambda s: None)
    (tmp_path / "trial_000").mkdir()
    fk = FakeKubectl([[]])
    monkeypatch.setattr(tv, "kubectl", fk)
    srv = tv.start_server(llm_args(tmp_path), {}, tmp_path / "trial_000" / "server.log")
    fk.pod_states = [[pod(srv.hash, ready=False, waiting="CrashLoopBackOff")]]
    assert tv.wait_healthy(srv, 60) is False and srv.poll() == 1


def test_invalid_combo_is_rejected_before_a_start():
    assert tv.invalid_reason({"enable-chunked-prefill": False, "max-num-batched-tokens": 4096}, 8192)
    assert tv.invalid_reason({"enable-chunked-prefill": False, "max-num-batched-tokens": 8192}, 8192) is None
    assert tv.invalid_reason({"enable-chunked-prefill": True, "max-num-batched-tokens": 2048}, 8192) is None


def test_local_backend_passes_false_flags(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(tv.subprocess, "Popen", lambda cmd, **kw: seen.setdefault("cmd", cmd))
    a = argparse.Namespace(backend="local", model_path="/m", model_id="o/m", tp=1, max_model_len=8192,
                           fixed={"enforce-eager": True})
    tv.start_server(a, {"enable-chunked-prefill": False, "max-num-seqs": 64}, tmp_path / "log")
    assert "--no-enable-chunked-prefill" in seen["cmd"] and "--max-num-seqs" in seen["cmd"]


def benchmark_result(**extra):
    return {"completed": 500, "failed": 0, "output_throughput": 500.0,
            "p99_ttft_ms": 300, "p99_itl_ms": 20, **extra}


@pytest.mark.parametrize("extra", [
    {"completed": 1, "failed": 499}, {"completed": 499}, {"failed": 1},
    {"completed": 0}, {"completed": True}, {"failed": None},
    {"output_throughput": 0}, {"output_throughput": -1},
    {"p99_ttft_ms": float("nan")}, {"p99_itl_ms": float("inf")},
    {"p99_itl_ms": None}, {"p99_ttft_ms": "300"}, {"p99_itl_ms": True},
    {"errors": ["connection reset"]}, {"errors": "invalid error list"},
])
def test_score_rejects_incomplete_failed_or_invalid_benchmarks(tmp_path, extra):
    value, metrics, status = tv.score(args(tmp_path), benchmark_result(**extra))
    assert value == 0 and status.startswith("bench_invalid:")
    json.dumps(metrics, allow_nan=False)


def test_score_keeps_slo_failures_distinct_from_benchmark_errors(tmp_path):
    value, metrics, status = tv.score(args(tmp_path), benchmark_result(p99_ttft_ms=1100))
    assert value == 0 and status == "slo_violated"
    assert metrics["completed"] == 500


def test_score_accepts_legacy_vllm_per_request_error_list(tmp_path):
    result = benchmark_result(errors=[""] * 500)
    del result["failed"]
    assert tv.score(args(tmp_path), result)[2] == "ok"
    result["errors"][0] = "HTTP 503"
    result["completed"] = 499
    assert tv.score(args(tmp_path), result)[2].startswith("bench_invalid:")


def test_invalid_metrics_never_emit_nan_or_infinity(tmp_path):
    _, metrics, status = tv.score(args(tmp_path), benchmark_result(
        p99_ttft_ms=float("nan"), p99_itl_ms=float("inf"), completed=float("nan")))
    assert status.startswith("bench_invalid:")
    json.dumps(metrics, allow_nan=False)


def study_args(tmp_path, **changes):
    dataset = tmp_path / "prompts.jsonl"
    if not dataset.exists():
        dataset.write_text('{"prompt":"hello","output_tokens":16}\n')
    values = dict(
        model_id="org/m@abc", backend="llmisvc", model_path="/weights/org/m",
        image="registry/vllm@sha256:" + "a" * 64, weights_uri="pvc://weights/org/m",
        tp=1, max_model_len=8192, parallelism='{"tensor":1}',
        llmisvc_name="m-tune", llmisvc_namespace="hprd", gateway_url="http://gateway",
        gateway_ref="kserve/gw", load_format="runai_streamer", compile_cache_pvc="cache",
        profile_name="rag", input_len=1024, output_len=256, num_prompts=500,
        request_rate="inf", max_concurrency=64, slo_ttft_ms=1000, slo_itl_ms=50,
        bench_timeout=1800, dataset_path=str(dataset), experiment_context='{"gpu_profile":"h200x8"}',
        reference_handoff=None, n_trials=1, recipe_seed="{}", seed_config="{}",
        study_name="production-tuning", storage="postgresql://example/test")
    return argparse.Namespace(**{**values, **changes})


@pytest.mark.parametrize("change", [
    {"slo_ttft_ms": 500}, {"max_concurrency": 32}, {"parallelism": '{"tensor":2}'},
    {"image": "registry/vllm@sha256:" + "b" * 64},
    {"experiment_context": '{"gpu_profile":"a100x8"}'}, {"profile_name": "chat"},
])
def test_experiment_identity_changes_with_measurement_inputs(tmp_path, change):
    assert tv.experiment_hash(study_args(tmp_path)) != tv.experiment_hash(study_args(tmp_path, **change))


def test_experiment_identity_uses_prompt_content_not_only_path(tmp_path):
    a = study_args(tmp_path)
    before = tv.experiment_hash(a)
    Path(a.dataset_path).write_text('{"prompt":"different workload","output_tokens":256}\n')
    assert tv.experiment_hash(a) != before


def test_persisted_study_requires_hardware_context_before_starting_reference(tmp_path, monkeypatch):
    a = study_args(tmp_path, experiment_context="{}", reference_handoff="/handoff")
    monkeypatch.setattr(tv, "reference_pass", lambda *args: pytest.fail("reference must not start"))
    with pytest.raises(ValueError, match="identifying hardware"):
        tv.run_study(a, tmp_path)


def test_persisted_study_name_and_trials_are_scoped_to_experiment(tmp_path, monkeypatch):
    a = study_args(tmp_path)
    seen = {}
    old = types.SimpleNamespace(number=0, value=9999, user_attrs={
        "experiment_hash": "another-experiment", "params": {}, "status": "ok"})

    class Study:
        trials = [old]

        def enqueue_trial(self, params, **kwargs):
            pass

        def optimize(self, objective, n_trials):
            self.trials = [old, types.SimpleNamespace(number=1, value=500, user_attrs={
                "experiment_hash": a.experiment_hash, "params": {}, "status": "ok",
                "metrics": {"output_throughput": 500}})]

    def create_study(**kwargs):
        seen.update(kwargs)
        return Study()

    fake = types.SimpleNamespace(create_study=create_study,
                                 samplers=types.SimpleNamespace(TPESampler=lambda **kw: None))
    monkeypatch.setitem(__import__("sys").modules, "optuna", fake)
    records = tv.run_study(a, tmp_path)
    assert seen["study_name"] == f"production-tuning-{a.experiment_hash[:24]}"
    assert [r["number"] for r in records] == [1]
    assert tv.best_of(records)["value"] == 500


def test_all_invalid_benchmarks_are_reported_as_tool_failure(tmp_path):
    with pytest.raises(SystemExit) as error:
        tv.finalize(study_args(tmp_path), tmp_path, [{
            "number": 0, "value": 0, "params": {}, "status": "bench_invalid: failed requests"}])
    assert error.value.code == 3
    assert not (tmp_path / "best_config.json").exists()


def test_serving_config_is_fixed_flags_only():
    assert tv.serving_config('{"enforce-eager": true, "reasoning-parser": "qwen3"}') == {
        "enforce-eager": True, "reasoning-parser": "qwen3"}
    for bad in ('[]', '{"--enforce-eager": true}', '{"max-num-seqs": 64}',
                '{"load-format": "auto"}', '{"x": {"a": 1}}'):
        with pytest.raises(ValueError):
            tv.serving_config(bad)


def test_serving_config_reaches_every_start(tmp_path, monkeypatch):
    fake = FakeKubectl([[]])
    monkeypatch.setattr(tv, "kubectl", fake)
    a = llm_args(tmp_path)
    a.fixed = {"enforce-eager": True}
    (tmp_path / "t1").mkdir()
    tv.LlmisvcServer(a, {"max-num-seqs": 64}, tmp_path / "t1" / "server.log")
    applied = json.loads(fake.calls[0][1])
    import shlex
    args = shlex.split(next(e["value"] for e in applied["spec"]["template"]["containers"][0]["env"]
                            if e["name"] == "VLLM_ADDITIONAL_ARGS"))
    assert "--enforce-eager" in args and "--max-num-seqs" in args


@pytest.mark.parametrize("fixed,trusted", [({"trust-remote-code": True}, True), ({}, False)])
def test_bench_loads_the_tokenizer_as_the_server_does(tmp_path, monkeypatch, fixed, trusted):
    # a model whose chat template lives in its own tokenizer code (Qwen4) has no template
    # in a client that doesn't run that code: every benchmark prompt failed
    ran = []
    monkeypatch.setattr(tv.subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    out = tmp_path / "r.json"
    out.write_text("{}")
    a = args(tmp_path, model_path="/weights/m", base_url="http://gw/m", request_rate="inf",
             max_concurrency=8, dataset_path=None, input_len=10, output_len=10,
             bench_timeout=5, fixed=fixed)
    tv.run_bench(a, out)
    assert ("--trust-remote-code" in ran[0]) is trusted
