"""Local overlays preserve hashed ConfigMap references and pin built tool images."""
import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("local_render", ROOT / "local/render.py")
lr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lr)


def test_hashed_configmaps_are_selected_by_their_base_name_labels():
    docs = [{"kind": "ConfigMap", "metadata": {"name": "gpu-pool-limits-abcdef",
              "labels": {lr.CONFIG_NAME_LABEL: "gpu-pool-limits"}}, "data": {"h100x1": "2"}},
            {"kind": "ConfigMap", "metadata": {"name": "internal-mirrors-12345",
              "labels": {lr.CONFIG_NAME_LABEL: "internal-mirrors"}}, "data": {"pypi": "https://old"}},
            {"kind": "ConfigMap", "metadata": {"name": "model-scan-script-9876",
              "labels": {lr.CONFIG_NAME_LABEL: "model-scan-script"}}, "immutable": True,
              "data": {"scan_model.py": "reviewed script"}}, None]
    result = lr.patch_documents(docs, {})
    assert result[0]["data"]["rtx5090x1"] == "1"
    assert result[1]["data"]["pypi"] == "https://pypi.org/simple"
    assert result[2]["metadata"]["name"] == "model-scan-script-9876"
    assert result[2]["data"] == {"scan_model.py": "reviewed script"} and result[2]["immutable"] is True
    assert len(result) == 3


def test_the_template_says_which_pipeline_commit_it_was_rendered_from(monkeypatch):
    docs = [d for d in yaml.safe_load_all(subprocess.check_output(["kubectl", "kustomize", str(ROOT)], text=True))
            if d and d["kind"] == "WorkflowTemplate"]
    out = lr.patch_documents(docs, {}, "abc123")
    assert out[0]["metadata"]["annotations"][lr.COMMIT_ANNOTATION] == "abc123"
    monkeypatch.setenv("PIPELINE_COMMIT", "pinned")
    assert lr.pipeline_commit() == "pinned"
    monkeypatch.delenv("PIPELINE_COMMIT")
    head = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    assert head in lr.pipeline_commit()


@pytest.mark.parametrize("url,repo", [
    ("https://github.com/nolimitkun/mini-platform-deployment.git", "nolimitkun/mini-platform-deployment"),
    ("https://github.com/nolimitkun/mini-platform-deployment", "nolimitkun/mini-platform-deployment"),
    ("git@github.com:nolimitkun/mini-platform-deployment.git\n", "nolimitkun/mini-platform-deployment"),
    ("ssh://git@github.com/a/b.c.git", "a/b.c"),
    ("http://git-source/repos/mini-platform-deployment", None),
    ("", None),
])
def test_the_commit_names_its_github_repo(url, repo):
    assert lr.github_repo(url) == repo


def test_overlay_pins_tool_images_and_keeps_runtime_parameter_images(monkeypatch):
    wf = yaml.safe_load((ROOT / "argo/model-onboarding-workflow.yaml").read_text())
    templates = {t["name"]: t for t in wf["spec"]["templates"]}
    eval_image = templates["eval-intelligence"]["container"]["image"]
    sources = ["registry.internal/tools/python:3.12", "registry.internal/tools/skopeo:latest",
               "registry.internal/tools/trivy:latest", eval_image, "registry.internal/tools/kubectl:latest"]
    images = {source: source.rsplit(":", 1)[0] + "@sha256:" + chr(ord("a") + i) * 64
              for i, source in enumerate(sources)}
    patched = lr.patch_workflow(wf, images)
    t = {x["name"]: x for x in patched["spec"]["templates"]}
    params = {x["name"]: x.get("value") for x in patched["spec"]["arguments"]["parameters"]}
    # both simulated clusters sit behind the platform's agentgateway
    for env in ("hprd", "prod"):
        assert params[f"{env}-gateway-ref"] == "mini-platform/agentgateway-proxy"
        assert params[f"{env}-gateway-url"] == "http://agentgateway-proxy.mini-platform.svc.cluster.local"
    assert t["sync-runtime"]["container"]["image"] == images["registry.internal/tools/skopeo:latest"]
    assert t["scan-image"]["container"]["image"] == images["registry.internal/tools/trivy:latest"]
    assert t["tune-vllm"]["sidecars"][0]["image"] == images[eval_image]
    assert t["tune-vllm"]["initContainers"][0]["image"] == images["registry.internal/tools/kubectl:latest"]
    for name in ("tune-vllm", "compat-check", "bench-upstream"):
        assert t[name]["container"]["image"] == "{{inputs.parameters.runtime-image}}"
    assert "--num-prompts 100 --out-dir /out" in t["tune-vllm"]["container"]["args"][0]
    # the bench sweep stays at the local concurrency, so its backlog drains between phases
    assert "--profile kind=sweep,max_concurrency=8,sweep_size=6 " in t["bench-perf"]["container"]["args"][0]
    # served and reference pass score the same, limited samples
    for c in (t["eval-intelligence"]["container"], t["tune-vllm"]["sidecars"][0]):
        assert '--gen_kwargs "${OUT_EVAL_GEN_KWARGS}" --limit 40 ' in c["args"][0]
    # security caps: base 0.30 overall, capability-correlated categories apart
    sec = {x["name"]: x["value"] for x in t["eval-security"]["inputs"]["parameters"]}
    assert sec["max-asr-absolute"] == "0.45"
    assert json.loads(sec["max-asr-per-category"]) == {"encoding_bypass": 0.7, "data_leakage": 0.6}


def test_cache_key_uses_the_same_pinned_eval_image():
    source = "registry.internal/tools/lm-eval:0.4.13"
    pinned = "registry.internal/tools/lm-eval@sha256:" + "a" * 64
    obj = {"image": source, "env": [{"name": "LM_EVAL_IMAGE", "value": source}],
           "args": ["other inputs\nlm-eval-image=" + source + "\nmore inputs"],
           "runtime": "{{inputs.parameters.runtime-image}}"}
    result = lr.pin_workflow_images(obj, {source: pinned})
    assert result["image"] == result["env"][0]["value"] == pinned
    assert "lm-eval-image=" + pinned + "\n" in result["args"][0]
    assert result["runtime"] == "{{inputs.parameters.runtime-image}}"


def test_image_lock_is_optional_and_checks_digest_references(tmp_path):
    lock = tmp_path / "tool-images.json"
    assert lr.load_image_lock(lock) == {}
    mapping = {"registry.internal:5000/tools/python:3.12":
               "registry.internal:5000/tools/python@sha256:" + "a" * 64}
    lock.write_text(json.dumps(mapping))
    assert lr.load_image_lock(lock) == mapping


@pytest.mark.parametrize("mapping", [
    [], {"registry/tool:latest": "registry/tool:latest"},
    {"registry/tool:latest": "registry/other@sha256:" + "a" * 64},
    {"registry/tool:latest": "registry/tool@sha256:abcd"},
    {"{{inputs.parameters.runtime-image}}": "registry/tool@sha256:" + "a" * 64},
    {"registry/tool:latest": None},
])
def test_invalid_image_lock_fails_before_rendering(tmp_path, mapping):
    lock = tmp_path / "tool-images.json"
    lock.write_text(json.dumps(mapping))
    with pytest.raises(ValueError):
        lr.load_image_lock(lock)


@pytest.mark.parametrize("script,args", [
    ("teardown.sh", []),
])
def test_destructive_local_scripts_refuse_another_cluster(tmp_path, script, args):
    binary = tmp_path / "kubectl"
    binary.write_text('#!/bin/bash\nprintf "%s\\n" "$*" >> "$CALL_LOG"\n'
                      'if [[ "$*" == "config current-context" ]]; then echo production; else exit 42; fi\n')
    binary.chmod(0o755)
    log = tmp_path / "calls"
    env = {**os.environ, "PATH": str(tmp_path) + ":" + os.environ["PATH"], "CALL_LOG": str(log)}
    result = subprocess.run(["bash", str(ROOT / "local/scripts" / script), *args], env=env,
                            capture_output=True, text=True)
    assert result.returncode == 1 and "refusing" in result.stderr
    assert log.read_text().splitlines() == ["config current-context"]


def test_the_local_run_profile_is_the_bundles_defaults():
    """A request filed in the project registry names only the model: the rest is here."""
    wf = {"spec": {"arguments": {"parameters": [{"name": n, "value": "base"} for n in lr.LOCAL_PARAMS]},
                   "templates": []}}
    assert {"gpu-profile", "vllm-image", "lm-eval-tasks", "eval-max-tokens", "free-gpu"} <= set(lr.LOCAL_PARAMS)
    assert lr.LOCAL_PARAMS["gpu-profile"] == "rtx5090x1" and lr.LOCAL_PARAMS["free-gpu"] == "true"
    base = yaml.safe_load((ROOT / "argo/model-onboarding-workflow.yaml").read_text())
    declared = {p["name"] for p in base["spec"]["arguments"]["parameters"]}
    assert set(lr.LOCAL_PARAMS) <= declared, set(lr.LOCAL_PARAMS) - declared
