"""Untrusted workflow inputs cannot become executable code or resource paths."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from prepare_inputs import identifiers, validate_inputs


@pytest.fixture
def params():
    wf = yaml.safe_load((ROOT / "argo/model-onboarding-workflow.yaml").read_text())
    values = {p["name"]: str(p["value"]) for p in wf["spec"]["arguments"]["parameters"] if "value" in p}
    return {**values, "hf-repo": "org/model", "hf-revision": "a" * 40, "vllm-version": "v0.31.0",
            "baseline-class": "m"}


def test_default_inputs_and_long_trial_names(params):
    params["hf-repo"] = "mistralai/" + "Model-" + "x" * 80
    out = identifiers(params)
    assert len(out["model-slug"] + "-tune") <= 63
    assert out["weights-uri"].startswith("s3://models/mistralai--model-")
    assert out["weights-path"] == "models/" + out["weights-uri"].removeprefix("s3://models/")
    assert out["tune-url"] == out["hprd-url"] + "-tune"


@pytest.mark.parametrize("key,value", [
    ("hf-repo", 'org/model"; __import__("os").system("id"); x="'),
    ("hf-repo", "../../escape"), ("hf-revision", "main"),
    ("hprd-namespace", "default; id"), ("hprd-gateway-url", "file:///etc/passwd"),
    ("prod-gateway-url", "https://user:pass@example.test"),
    ("weights-s3-endpoint", "file:///etc"), ("weights-bucket", "../x"),
    ("vllm-image", "docker.io/vllm/vllm-openai:latest"), ("vllm-image", "x/y; id"),
    ("vllm-image", "vllm-openai"),
    ("baseline-class", ""), ("baseline-class", "M"), ("baseline-class", "../current"),
    ("traffic-profile", "../../escape"), ("tune-cache", "anything"),
    ("allow-remote-code", "TRUE"), ("tune-max-concurrency", "0"),
    ("tune-n-trials", "-1"), ("slo-itl-p99-ms", "nan"),
    ("deploy-timeout", "0m"), ("parallelism", '{"tensor":0}'),
    ("tune-seed-config", '"not-an-object"'),
    ("catalog-name", "Qwen 3"), ("catalog-name", "../models"), ("catalog-name", "x; id"),
    ("eval-thinking", "yes"), ("eval-max-tokens", "0"), ("eval-max-tokens", "1e4"),
    ("eval-max-tokens", "999999"),
    ("free-gpu", "yes"),
    ("serving-config", '{"trust-remote-code": true}'),
    ("serving-config", '{"trust-remote-code": "true"}'),
])
def test_invalid_inputs_are_rejected_before_identifiers(params, key, value):
    params[key] = value
    with pytest.raises((ValueError, TypeError)):
        identifiers(params)


def test_trust_remote_code_in_serving_config_needs_the_exception(params):
    params["serving-config"] = json.dumps({"trust-remote-code": True})
    with pytest.raises(ValueError, match="allow-remote-code=true"):
        identifiers(params)
    params["allow-remote-code"] = "true"
    identifiers(params)                       # the audited exception lets it through
    params["serving-config"] = json.dumps({"trust-remote-code": False, "enforce-eager": True})
    params["allow-remote-code"] = "false"
    identifiers(params)                       # turning it off is always fine


def test_quotes_in_structured_data_remain_data(params):
    params["tune-seed-config"] = json.dumps({"note": "it's data; $(id) `id`"})
    assert validate_inputs(params) == params


def test_real_prepare_command_does_not_execute_parameter(params, tmp_path):
    marker = tmp_path / "executed"
    params["hf-repo"] = f'org/model", "{"a" * 40}"; __import__("pathlib").Path("{marker}").touch(); repo, rev = "org/model'
    env = {**os.environ, **{"WF_" + k.upper().replace("-", "_"): v for k, v in params.items()}}
    result = subprocess.run([sys.executable, str(ROOT / "scripts/prepare_inputs.py")],
                            env=env, text=True, capture_output=True)
    assert result.returncode != 0 and "invalid workflow inputs" in result.stderr
    assert not marker.exists()


def test_eval_generation_settings(params):
    assert json.loads(identifiers(params)["eval-gen-kwargs"]) == {"temperature": 0}   # defaults: as before
    params["eval-thinking"] = "on"
    with pytest.raises(ValueError, match="needs eval-max-tokens"):
        identifiers(params)
    params["eval-max-tokens"] = "16384"
    assert json.loads(identifiers(params)["eval-gen-kwargs"]) == {
        "temperature": 0, "max_tokens": 16384, "chat_template_kwargs": {"enable_thinking": True}}
    params.update({"eval-thinking": "off", "eval-max-tokens": ""})
    assert json.loads(identifiers(params)["eval-gen-kwargs"]) == {
        "temperature": 0, "chat_template_kwargs": {"enable_thinking": False}}


def test_eval_budget_must_fit_the_served_context(params):
    params.update({"serving-config": json.dumps({"max-model-len": 8192}), "eval-max-tokens": "8192"})
    with pytest.raises(ValueError, match="max-model-len"):
        identifiers(params)
    params["eval-max-tokens"] = "6144"
    assert json.loads(identifiers(params)["eval-gen-kwargs"])["max_tokens"] == 6144
