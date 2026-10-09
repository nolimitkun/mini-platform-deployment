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
    monkeypatch.setattr(tv, "start_server", lambda a, params, log: calls.append(params) or FakeProc())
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
