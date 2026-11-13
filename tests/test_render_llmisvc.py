"""Unit tests for render_llmisvc.py: the one place the serving spec is built."""
import importlib.util
import json
import shlex
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("render_llmisvc", ROOT / "scripts" / "render_llmisvc.py")
rl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rl)

IMG = "registry.internal/runtimes/vllm-openai@sha256:" + "a" * 64
URI = "pvc://model-weights/models/org--m/" + "0" * 40
BEST = {"model_id": "org/m@x", "tensor-parallel-size": 1, "max-model-len": 8192,
        "traffic_profile": "rag", "max_concurrency": 64, "slo": {"ttft_p99_ms": 2000},
        "max-num-seqs": 512, "enable-chunked-prefill": True, "kv-cache-dtype": "auto",
        "metrics": {"output_throughput": 1.0}}


def render(**kw):
    base = dict(model_id="org/m@" + "0" * 40, name="m", namespace="model-hprd", image=IMG,
                weights_uri=URI, vllm_config=BEST, parallelism={"tensor": 1}, startup_timeout=1800)
    return rl.render(**{**base, **kw})


def main(obj, key="template"):
    return obj["spec"][key]["containers"][0]


def env(obj):
    return {e["name"]: e.get("value", e.get("valueFrom")) for e in main(obj)["env"]}


def test_single_node_spec():
    o = render(api_key_secret="hprd-model-key", gateway_ref="kserve/gw-hprd")
    s = o["spec"]
    assert o["apiVersion"] == "serving.kserve.io/v1alpha2" and o["kind"] == "LLMInferenceService"
    assert s["model"] == {"uri": URI, "name": "org/m@" + "0" * 40}
    assert s["parallelism"] == {"tensor": 1} and "worker" not in s
    assert s["rolloutStrategy"] == {"maxSurge": 0, "maxUnavailable": 1}
    assert s["router"]["gateway"] == {"refs": [{"name": "gw-hprd", "namespace": "kserve"}]}
    c = main(o)
    assert c["image"] == IMG and c["resources"]["limits"]["nvidia.com/gpu"] == "1"
    assert c["securityContext"]["runAsUser"] != 0
    assert env(o)["VLLM_API_KEY"] == {"secretKeyRef": {"name": "hprd-model-key", "key": "key"}}


def test_vllm_flags_skip_metadata_and_are_shell_safe():
    args = shlex.split(env(render())["VLLM_ADDITIONAL_ARGS"])
    assert args[:2] == ["--load-format", "runai_streamer"]
    assert "--max-num-seqs" in args and "--enable-chunked-prefill" in args
    for k in ("model_id", "traffic_profile", "max_concurrency", "slo", "metrics", "tensor-parallel-size"):
        assert f"--{k}" not in args, k
    o = render(vllm_config={"enable-prefix-caching": False, "chat-template": "a b;c"})
    args = shlex.split(env(o)["VLLM_ADDITIONAL_ARGS"])
    assert "--no-enable-prefix-caching" in args and args[-1] == "a b;c"


def test_startup_probe_timing_only():
    # the preset supplies httpGet (and its HTTP/HTTPS scheme): only timing here
    probe = main(render(startup_timeout=7201))["startupProbe"]
    assert probe == {"periodSeconds": 10, "failureThreshold": 721}


def test_multi_node_adds_worker_and_gpu_per_pod():
    o = render(parallelism={"tensor": 8, "data": 4, "dataLocal": 2, "expert": True})
    s = o["spec"]
    assert "worker" in s and main(o, "worker")["image"] == IMG
    assert main(o)["resources"]["limits"]["nvidia.com/gpu"] == "16"
    assert s["parallelism"]["expert"] is True
    assert "worker" in render(parallelism={"tensor": 8, "pipeline": 2})["spec"]


@pytest.mark.parametrize("bad", [{"tensor": 0}, {"expert": 2}, {"tp": 2}])
def test_parallelism_validated(bad):
    with pytest.raises(ValueError):
        render(parallelism=bad)


def test_refuses_tag_and_unknown_weight_sources():
    with pytest.raises(ValueError, match="digest"):
        render(image="registry.internal/runtimes/vllm-openai:v0.31.0")
    for uri in ("hf://org/m", "oci://registry/m:1", "/mnt/models"):
        with pytest.raises(ValueError, match="weight store"):
            render(weights_uri=uri)


S3 = "s3://models/org--m/" + "0" * 40
EP = "http://minio.internal:9000"


def test_s3_weights_stream_from_the_store():
    o = render(weights_uri=S3, s3_endpoint=EP, api_key_secret="model-serving-key",
               gateway_ref="mini-platform/agentgateway-proxy")
    s, c, e = o["spec"], main(o), env(o)
    assert s["model"]["uri"] == S3 and s["storageInitializer"] == {"enabled": False}
    assert s["router"]["gateway"] == {"refs": [{"name": "agentgateway-proxy", "namespace": "mini-platform"}]}
    # its own serve line (the preset serves /mnt/models), values only through env vars
    assert c["command"][:2] == ["/bin/bash", "-c"] and "$ONBOARDING_MODEL_URI" in c["command"][2]
    assert S3 not in c["command"][2] and "org/m" not in c["command"][2]
    assert e["ONBOARDING_MODEL_URI"] == S3 and e["ONBOARDING_SERVED_NAME"] == "org/m@" + "0" * 40
    assert e["AWS_ENDPOINT_URL"] == EP and e["RUNAI_STREAMER_S3_USE_VIRTUAL_ADDRESSING"] == "0"
    assert c["envFrom"] == [{"secretRef": {"name": "model-weights-s3"}}]
    assert e["VLLM_API_KEY"] == {"secretKeyRef": {"name": "model-serving-key", "key": "key"}}
    # NAS mode keeps the preset's command and the storage defaults
    n = render()
    assert "command" not in main(n) and "storageInitializer" not in n["spec"]


def test_s3_serve_line_runs_the_values_as_data(tmp_path):
    import subprocess
    cmd = rl.S3_SERVE.replace("exec vllm", "exec printf '%s\\n' vllm")
    out = subprocess.run(["/bin/bash", "-c", cmd], capture_output=True, text=True, env={
        "PATH": "/usr/bin:/bin", "ONBOARDING_MODEL_URI": "s3://b/a b", "ONBOARDING_SERVED_NAME": "o/m@1",
        "ONBOARDING_TP": "2", "VLLM_ADDITIONAL_ARGS": shlex.join(["--x", "y; touch " + str(tmp_path / "p")])})
    assert out.stdout.split("\n")[:3] == ["vllm", "serve", "s3://b/a b"]
    assert "y; touch " + str(tmp_path / "p") in out.stdout.split("\n")
    assert not (tmp_path / "p").exists()


@pytest.mark.parametrize("kw,match", [
    ({"load_format": "safetensors"}, "runai_streamer"),
    ({"s3_endpoint": ""}, "endpoint"),
    ({"parallelism": {"tensor": 8, "pipeline": 2}}, "single-node"),
])
def test_s3_weights_preconditions(kw, match):
    with pytest.raises(ValueError, match=match):
        render(**{"weights_uri": S3, "s3_endpoint": EP, **kw})


def test_trial_forces_rollout_and_is_annotated():
    o = render(trial="3")
    assert env(o)["ONBOARDING_TRIAL"] == "3" and o["metadata"]["annotations"]["onboarding/trial"] == "3"
    assert "ONBOARDING_TRIAL" not in env(render())


def test_served_url_is_the_default_route():
    assert rl.served_url("http://gw/", "model-hprd", "m") == "http://gw/model-hprd/m"


def test_cli_writes_json(tmp_path, monkeypatch, capsys):
    out = tmp_path / "x.json"
    monkeypatch.setattr("sys.argv", ["r", "--model-id", "o/m@x", "--name", "m", "--namespace", "n",
                                     "--image", IMG, "--weights-uri", URI, "--vllm-config", json.dumps(BEST),
                                     "--startup-timeout", "60", "--out", str(out)])
    rl.main()
    assert json.loads(out.read_text())["spec"]["model"]["uri"] == URI


def _pod(h, ready=True, waiting="", restarts=0, deleting=False):
    p = {"metadata": {}, "spec": {"containers": [{"name": "main", "env": [{"name": "ONBOARDING_SPEC", "value": h}]}]},
         "status": {"conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
                    "containerStatuses": [{"restartCount": restarts,
                                           "state": {"waiting": {"reason": waiting}} if waiting else {}}]}}
    if deleting:
        p["metadata"]["deletionTimestamp"] = "now"
    return p


def test_spec_hash_tracks_the_spec():
    a, b = render(), render(vllm_config={**BEST, "max-num-seqs": 64})
    assert rl.spec_hash(a) == rl.spec_hash(render()) and rl.spec_hash(a) != rl.spec_hash(b)
    assert rl.spec_hash(render(trial="1")) != rl.spec_hash(render(trial="2"))


def test_rollout_state():
    # the LLMISVC Ready condition is useless with maxUnavailable=1: judge the pods
    assert rl.rollout_state([_pod("old")], "new", 1) == "pending"                 # not rolled yet
    assert rl.rollout_state([_pod("old", deleting=True), _pod("new", ready=False)], "new", 1) == "pending"
    assert rl.rollout_state([_pod("old"), _pod("new")], "new", 1) == "pending"    # old still serving
    assert rl.rollout_state([_pod("old", deleting=True), _pod("new")], "new", 1) == "ready"
    assert rl.rollout_state([_pod("new", ready=False, waiting="CrashLoopBackOff")], "new", 1) == "failed"
    assert rl.rollout_state([], "new", 1) == "pending"
