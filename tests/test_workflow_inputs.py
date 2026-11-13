"""Exercise real shell argv construction with hostile quotes and substitutions."""
import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = {t["name"]: t for t in yaml.safe_load(
    (ROOT / "argo/model-onboarding-workflow.yaml").read_text())["spec"]["templates"]}


def capture_command(tmp_path, name, env):
    stub = tmp_path / "python3"
    stub.write_text(f"#!{sys.executable}\nimport json,os,sys\n"
                    "open(os.environ['ARGV_FILE'],'w').write(json.dumps(sys.argv[1:]))\n")
    stub.chmod(0o755)
    code = TEMPLATES[name]["container"]["args"][0]
    run_env = {**os.environ, **env, "PATH": str(tmp_path) + ":" + os.environ["PATH"],
               "ARGV_FILE": str(tmp_path / "argv.json")}
    return code, run_env


def test_upstream_model_arguments_preserve_values(tmp_path):
    marker = tmp_path / "executed"
    hostile = f"num_concurrent=16,note=it's data $(touch {marker}) `touch {marker}`"
    code, env = capture_command(tmp_path, "eval-upstream", {
        "OUT_MODEL_ID": "org/model@abc", "OUT_HPRD_URL": "http://gateway/model-hprd/slug",
        "WF_UPSTREAM_LM_EVAL_ARGS": hostile})
    # Run the actual lm_eval invocation without writing evaluation output files.
    invocation = code[code.index("lm_eval --model"):code.index("python3 /scripts/upstream_reference.py")]
    lm_eval = tmp_path / "lm_eval"
    lm_eval.write_text((tmp_path / "python3").read_text())
    lm_eval.chmod(0o755)
    result = subprocess.run(["sh", "-c", invocation], env=env, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    args = json.loads((tmp_path / "argv.json").read_text())
    assert args[args.index("--model_args") + 1] == (
        "model=org/model@abc,base_url=http://gateway/model-hprd/slug/v1/completions,"
        "tokenizer_backend=None," + hostile)
    assert not marker.exists()


def test_deploy_json_and_names_are_single_arguments(tmp_path):
    marker = tmp_path / "executed"
    config = json.dumps({"note": f"it's data $(touch {marker}) `touch {marker}`", "max-num-seqs": 64})
    supplied = {"OUT_MODEL_ID": "org/model@abc", "OUT_MODEL_SLUG": "candidate",
                "INPUT_NAMESPACE": "model-prod", "INPUT_RUNTIME_IMAGE": "runtime@sha256:" + "a" * 64,
                "INPUT_WEIGHTS_URI": "pvc://weights/models/candidate", "INPUT_CONFIG": config,
                "WF_PARALLELISM": '{"tensor":1}', "WF_VLLM_STARTUP_TIMEOUT": "1800",
                "WF_LOAD_FORMAT": "runai_streamer", "WF_COMPILE_CACHE_PVC": "cache",
                "INPUT_GATEWAY_REF": "kserve/prod", "INPUT_ENV": "prod",
                "RUN_NAME": "workflow", "WF_DEPLOY_TIMEOUT": "45m"}
    code, env = capture_command(tmp_path, "gitops-deploy", supplied)
    gitops = tmp_path / "gitops-promote"
    gitops.write_text("#!/bin/sh\nexit 0\n")
    gitops.chmod(0o755)
    code = code.replace("/out", str(tmp_path / "out"))
    result = subprocess.run(["sh", "-c", code], env=env, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    args = json.loads((tmp_path / "argv.json").read_text())
    assert args[args.index("--vllm-config") + 1] == config
    assert args[args.index("--parallelism") + 1] == supplied["WF_PARALLELISM"]
    assert not marker.exists()
