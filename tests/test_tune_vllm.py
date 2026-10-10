"""Unit tests for tune_vllm.py: seeds, best-config selection, reference pass handoff.

vLLM is never started: server lifecycle and bench are replaced by fakes.
"""
import argparse
import importlib.util
import json
import threading
import time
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
             reference_handoff=str(tmp_path / "handoff"), slo_ttft_ms=1000, slo_itl_ms=50)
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
                                                       "p99_ttft_ms": 300, "p99_itl_ms": 20})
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
        compile_cache_pvc="vllm-compile-cache", startup_timeout=60)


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
    a = argparse.Namespace(backend="local", model_path="/m", model_id="o/m", tp=1, max_model_len=8192)
    tv.start_server(a, {"enable-chunked-prefill": False, "max-num-seqs": 64}, tmp_path / "log")
    assert "--no-enable-chunked-prefill" in seen["cmd"] and "--max-num-seqs" in seen["cmd"]
