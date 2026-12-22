"""recipe_reference.py on recipe JSON shaped like recipes.vllm.ai (Kimi-K3, Qwen3-1.7B)."""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("recipe_reference", ROOT / "scripts" / "recipe_reference.py")
rr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rr)

K3 = {
    "meta": {"hardware": {"h200": "verified", "b300": "verified", "mi355x": "verified", "ascend_910c": "unsupported"},
             "date_updated": "2026-09-25"},
    "model": {"min_vllm_version": "0.29.0"},
    "recommended_command": {"hardware": "b300", "docker_image": "vllm/vllm-openai:latest",
                            "argv": ["vllm", "serve", "moonshotai/Kimi-K3", "--tensor-parallel-size", "8"]},
    "strategy_hardware": {"multi_node_dep": {"h200": "unsupported"}},
    "strategy_min_gpus": {"single_node_tp": 8, "multi_node_dep": 16, "h100": 32, "gb200": {"multi_node_tp": 16}},
}
K3_MI355X = {
    "hardware": "mi355x", "strategy": "single_node_tp", "docker_image": "vllm/vllm-openai-rocm:nightly-rocm100",
    "env": {"VLLM_ROCM_USE_AITER": "1"},
    "argv": ["vllm", "serve", "moonshotai/Kimi-K3", "--trust-remote-code", "--tensor-parallel-size", "8",
             "--max-num-seqs", "128", "--max-num-batched-tokens", "4096",
             "--compilation-config", '{"cudagraph_mode":"FULL_DECODE_ONLY"}', "--load-format", "fastsafetensors",
             "--gpu-memory-utilization", "0.9", "--enable-prefix-caching", "--kv-cache-dtype", "fp8",
             "--reasoning-parser", "kimi_k3"],
}


def api(monkeypatch, pages):
    monkeypatch.setattr(rr, "get_json", lambda url: pages.get(url))


def test_parse_argv():
    f = rr.parse_argv(["vllm", "serve", "m", "-tp", "8", "--max-num-seqs", "128", "--enable-prefix-caching",
                       "--no-enable-chunked-prefill", "--attention-config", '{"a":1}', "--x=1"])
    assert f == {"tensor-parallel-size": "8", "max-num-seqs": "128", "enable-prefix-caching": True,
                 "enable-chunked-prefill": False, "attention-config": '{"a":1}', "x": "1"}


def test_strategy_and_min_gpus():
    assert rr.strategy_of({"tensor": 8}) == "single_node_tp"
    assert rr.strategy_of({"tensor": 8, "pipeline": 2}) == "multi_node_tp_pp"
    assert rr.strategy_of({"tensor": 1, "data": 16, "dataLocal": 8, "expert": True}) == "multi_node_dep"
    assert rr.strategy_of({"tensor": 1, "data": 8, "expert": True}) == "single_node_dep"
    assert rr.min_gpus(K3, "single_node_tp", "h100") == 32          # hardware-wide override
    assert rr.min_gpus(K3, "multi_node_tp", "gb200") == 16          # per (hardware, strategy)
    assert rr.min_gpus(K3, "single_node_tp", "h200") == 8


def test_device_names_match_without_punctuation():
    assert rr.recipe_hardware({"meta": {"hardware": {"rtx_5090": "verified"}}}, "rtx5090") == "rtx_5090"


def test_fetch_uses_our_hardware_rendering_as_seed(monkeypatch):
    base = "https://r"
    api(monkeypatch, {f"{base}/moonshotai/Kimi-K3.json": K3, f"{base}/moonshotai/Kimi-K3/hw/mi355x.json": K3_MI355X})
    ref = rr.fetch(base, "moonshotai/Kimi-K3", "mi355x", {"tensor": 8}, "v0.31.0", allow_remote_code=False)
    assert ref["status"] == "found" and ref["rendered_for"] == "mi355x"
    assert ref["seed"] == {"max-num-seqs": 128, "max-num-batched-tokens": 4096,
                           "gpu-memory-utilization": 0.9, "kv-cache-dtype": "fp8"}
    assert any("dedicated image vllm/vllm-openai-rocm" in c for c in ref["checks"])
    assert any("trust-remote-code" in c for c in ref["checks"])
    assert not any("requires vLLM" in c for c in ref["checks"])     # 0.31.0 >= 0.29.0


def test_no_seed_from_another_hardware(monkeypatch):
    base = "https://r"
    api(monkeypatch, {f"{base}/moonshotai/Kimi-K3.json": {**K3, "recommended_command": {
        **K3["recommended_command"], "argv": K3_MI355X["argv"]}}})
    ref = rr.fetch(base, "moonshotai/Kimi-K3", "rtx5090", {"tensor": 1}, "v0.28.1", allow_remote_code=True)
    assert ref["seed"] == {} and "no seed" in ref["rendered_for"]
    text = " ".join(ref["checks"])
    assert "rtx5090 is not in the recipe's hardware list" in text
    assert "at least" not in text or "rtx5090" in text
    assert "requires vLLM >= 0.29.0, runtime is v0.28.1" in text


def test_checks_gpu_count_and_unsupported_strategy():
    rendering = {"hardware": "h200", "docker_image": "vllm/vllm-openai:v0.31.0", "argv": []}
    c = rr.checks(K3, rendering, "h200", "multi_node_dep", 8, "v0.31.0", False)
    assert any("unsupported on h200" in x for x in c) and any("at least 16 GPUs" in x for x in c)
    assert not any("dedicated image" in x for x in c)                # a release tag is not "dedicated"


def test_missing_recipe_and_unreachable_api(monkeypatch, tmp_path):
    api(monkeypatch, {})
    assert rr.fetch("https://r", "Qwen/Qwen2.5-0.5B-Instruct", "rtx5090", {}, "v0.31.0", False)["status"] == "not_found"

    def boom(url):
        raise OSError("no route to host")
    monkeypatch.setattr(rr, "get_json", boom)
    monkeypatch.setattr("sys.argv", ["x", "fetch", "--hf-repo", "a/b", "--gpu-profile", "h200x8",
                                     "--out-dir", str(tmp_path)])
    rr.main()                                                          # never fails the run
    assert json.loads((tmp_path / "recipe.json").read_text())["status"] == "unavailable"
    assert (tmp_path / "seed").read_text() == "{}" and "unavailable" in (tmp_path / "summary").read_text()


def test_diff_for_the_model_page():
    ref = {"flags": rr.parse_argv(K3_MI355X["argv"]), "seed": {"max-num-seqs": 128, "kv-cache-dtype": "fp8"},
           "env": K3_MI355X["env"]}
    d = rr.diff(ref, {"max-num-seqs": 256, "kv-cache-dtype": "fp8", "enable-prefix-caching": True})
    assert d["tuned"]["max-num-seqs"] == {"recipe": 128, "ours": 256}
    assert d["tuned"]["gpu-memory-utilization"]["ours"] == "(vLLM default)"
    assert "enable-prefix-caching" not in d["tuned"] and "enable-prefix-caching" not in d["not_applied"]
    assert set(d["not_applied"]) == {"trust-remote-code", "compilation-config", "reasoning-parser"}
    assert "tensor-parallel-size" not in d["not_applied"] and "load-format" not in d["not_applied"]
    assert d["env_not_applied"] == {"VLLM_ROCM_USE_AITER": "1"}
