"""upstream_reference.py on rows shaped like the ci.vllm.ai API (/api/eval, /api/perf)."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("upstream_reference", ROOT / "scripts" / "upstream_reference.py")
ur = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ur)


def eval_row(date, strict, flex, se=0.0128, task="gsm8k", shots=5):
    return {"run_date": date, "model": "Qwen/Qwen2.5-0.5B-Instruct", "task": task, "n_shot": shots,
            "n_samples": 1319, "image": "vllm/vllm-openai:nightly-d223c90", "vllm_commit": "d223c90",
            "workload": "b300-runner-gsm8k", "buildkite_build_url": "https://buildkite.com/x/1",
            "metrics": [{"name": "exact_match", "filter": "strict-match", "value": strict, "stderr": se},
                        {"name": "exact_match", "filter": "flexible-extract", "value": flex, "stderr": se}]}


def perf_row(date, device="h200", tp="8", precision="fp8", isl="1024", osl="1024", conc="64", tput=1000.0):
    return {"date": date, "model": "m", "device": device, "tp": tp, "conc": conc, "isl": isl, "osl": osl,
            "precision": precision, "image": f"img-{date}", "tput_per_gpu": str(tput),
            "output_tput_per_gpu": str(tput / 2), "median_ttft": "0.1", "p99_ttft": "0.3",
            "median_tpot": "0.02", "p99_tpot": "0.03"}


def test_device_and_parallel_degree():
    assert ur.device_of("h200x8") == "h200" and ur.device_of("rtx5090x1") == "rtx5090"
    assert ur.parallel_degree({"tensor": 4, "data": 2}) == 8
    assert ur.parallel_degree({"tensor": 1}) == 1


@pytest.mark.parametrize("cfg,want", [
    ({"torch_dtype": "bfloat16"}, "bf16"),
    ({"quantization_config": {"quant_method": "fp8"}}, "fp8"),
    ({"quantization_config": {"quant_method": "mxfp4"}}, "mxfp4"),
    ({"quantization_config": {"quant_method": "modelopt", "quant_algo": "NVFP4"}}, "nvfp4"),
    ({"quantization_config": {"quant_method": "compressed-tensors",
                              "config_groups": {"g": {"weights": {"type": "float", "num_bits": 8}}}}}, "fp8"),
])
def test_precision_from_config(cfg, want):
    assert ur.precision_of(cfg) == want


def test_eval_reference_dedups_and_takes_latest():
    rows = [eval_row("2026-08-01T00:00:00Z", 0.30, 0.33), eval_row("2026-08-05T00:00:00Z", 0.3154, 0.3442),
            eval_row("2026-08-05T00:00:00Z", 0.3154, 0.3442),          # same run ingested twice
            eval_row("2026-08-06T00:00:00Z", 0.9, 0.9, shots=0)]       # other shot count: ignored
    ref = ur.eval_reference(rows)
    assert ref["runs_in_window"] == 2 and ref["run_date"] == "2026-08-05T00:00:00Z"
    assert ref["exact_match"]["strict-match"]["value"] == 0.3154
    assert ur.eval_reference([]) is None


def test_perf_reference_matches_device_gpus_precision_only():
    rows = [perf_row("2026-09-01", tput=900), perf_row("2026-09-02", tput=1000), perf_row("2026-09-03", tput=1100),
            perf_row("2026-09-03", conc="1", tput=100),
            perf_row("2026-09-03", device="b200", tput=5000),           # other device
            perf_row("2026-09-03", precision="nvfp4", tput=5000),       # other precision
            perf_row("2026-09-03", tp="4", tput=5000)]                  # other parallel degree
    ref = ur.perf_reference(rows, "h200", 8, "fp8", max_points=4)
    pts = {(p["isl"], p["osl"], p["conc"]): p for p in ref["points"]}
    assert set(pts) == {(1024, 1024, 1), (1024, 1024, 64)}
    t = pts[(1024, 1024, 64)]["reference"]["tput_per_gpu"]
    assert (t["median"], t["min"], t["max"]) == (1000, 900, 1100) and pts[(1024, 1024, 64)]["runs"] == 3
    none = ur.perf_reference(rows, "rtx5090", 1, "bf16", max_points=4)
    assert none["points"] == [] and "rtx5090/tp1/bf16" in none["reason"] and "h200/tp8/fp8" in none["available"]


def test_perf_reference_caps_points_to_most_recent_shapes():
    rows = [perf_row(f"2026-09-{d:02d}", conc=str(c)) for d, c in [(1, 1), (2, 4), (3, 16), (4, 64), (5, 128)]]
    ref = ur.perf_reference(rows, "h200", 8, "fp8", max_points=2)
    assert [p["conc"] for p in ref["points"]] == [64, 128]


def test_bench_prompts():
    assert ur.bench_prompts(1) == 10 and ur.bench_prompts(64) == 256 and ur.bench_prompts(3072) == 2000


def test_compare_accuracy_warns_on_correctness_beyond_two_se_either_way():
    ref = {"strict-match": {"value": 0.3154, "stderr": 0.0128}, "flexible-extract": {"value": 0.3442, "stderr": 0.0131}}
    same = ur.compare_accuracy({"strict-match": {"value": 0.32, "stderr": 0.0128},
                                "flexible-extract": {"value": 0.35, "stderr": 0.0131}}, ref)
    assert same["warnings"] == same["notes"] == [] and len(same["rows"]) == 2
    low = ur.compare_accuracy({"flexible-extract": {"value": 0.27, "stderr": 0.012}}, ref)
    assert len(low["warnings"]) == 1 and "check the deployment" in low["warnings"][0]
    high = ur.compare_accuracy({"flexible-extract": {"value": 0.42, "stderr": 0.0135}}, ref)
    assert "eval setup" in high["warnings"][0]


def test_strict_match_only_gap_is_a_note():
    # Run G (Qwen2.5-0.5B, v0.31.0 on RTX 5090) vs upstream (nightly on B300): format near-tie
    ref = {"strict-match": {"value": 0.3154, "stderr": 0.0128}, "flexible-extract": {"value": 0.3442, "stderr": 0.0131}}
    c = ur.compare_accuracy({"strict-match": {"value": 0.2062, "stderr": 0.0111},
                             "flexible-extract": {"value": 0.3207, "stderr": 0.0129}}, ref)
    assert c["warnings"] == [] and len(c["notes"]) == 1 and "FORMAT only" in c["notes"][0]


def test_bench_units_and_ratio_orientation():
    raw = {"total_token_throughput": 8000.0, "output_throughput": 4000.0, "median_ttft_ms": 200.0,
           "p99_ttft_ms": 600.0, "median_tpot_ms": 40.0, "p99_tpot_ms": 60.0, "completed": 256, "failed": 0}
    ours = ur.to_upstream_units(raw, gpus=8)
    assert ours["tput_per_gpu"] == 1000 and ours["median_tpot"] == 0.04
    ref = perf_row("d")
    ref_stats = {k: {"median": float(ref[k])} for k in ur.PERF_METRICS}
    ratios, warnings = ur.compare_perf(ours, ref_stats, warn_ratio=0.8)
    assert ratios["tput_per_gpu"] == 1.0
    assert ratios["median_tpot"] == pytest.approx(0.5)        # twice as slow per token -> 0.5
    assert len(warnings) == 1 and warnings[0].startswith("median_tpot")


def test_compare_eval_end_to_end(tmp_path, monkeypatch):
    ref = {"source": "https://ci.vllm.ai", "target": {"device": "rtx5090"},
           "eval": ur.eval_reference([eval_row("2026-08-05T00:00:00Z", 0.3154, 0.3442)]), "perf": {"points": []}}
    (tmp_path / "reference.json").write_text(json.dumps(ref))
    d = tmp_path / "lm_eval" / "model"
    d.mkdir(parents=True)
    (d / "results_2026.json").write_text(json.dumps({"results": {"gsm8k": {
        "exact_match,strict-match": 0.31, "exact_match_stderr,strict-match": 0.0127,
        "exact_match,flexible-extract": 0.34, "exact_match_stderr,flexible-extract": 0.013}}}))
    out = tmp_path / "accuracy.json"
    monkeypatch.setattr("sys.argv", ["x", "compare-eval", "--reference", str(tmp_path / "reference.json"),
                                     "--lm-eval-dir", str(tmp_path / "lm_eval"), "--out", str(out)])
    ur.main()
    s = json.loads(out.read_text())
    assert s["verdict"] == "pass" and len(s["rows"]) == 2 and s["upstream_run"]["vllm_commit"] == "d223c90"


def test_compare_eval_without_reference(tmp_path, monkeypatch):
    (tmp_path / "reference.json").write_text(json.dumps({"eval": None, "perf": {"points": []}}))
    out = tmp_path / "accuracy.json"
    monkeypatch.setattr("sys.argv", ["x", "compare-eval", "--reference", str(tmp_path / "reference.json"),
                                     "--lm-eval-dir", str(tmp_path), "--out", str(out)])
    ur.main()
    assert json.loads(out.read_text())["verdict"] == "no_reference"
