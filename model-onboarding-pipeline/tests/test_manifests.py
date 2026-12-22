"""Rendered workflows keep immutable script bundles and valid references."""
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("kubectl") is None, reason="kubectl is needed to render Kustomize")
def test_hashed_script_bundles_are_immutable_and_referenced():
    docs = list(yaml.safe_load_all(subprocess.check_output(["kubectl", "kustomize", str(ROOT)], text=True)))
    maps = {d["metadata"]["name"]: d for d in docs if d and d["kind"] == "ConfigMap"}
    workflow = next(d for d in docs if d and d["kind"] == "WorkflowTemplate")
    used = []
    def walk(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key in ("configMap", "configMapKeyRef"):
                    used.append(child["name"])
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)
    walk(workflow)
    assert set(used) <= maps.keys()
    for name, obj in maps.items():
        base = obj["metadata"]["labels"]["onboarding/config-name"]
        if base in ("gpu-pool-limits", "internal-mirrors"):
            assert name == base
        else:
            assert name.startswith(base + "-") and name != base
            assert obj["immutable"] is True
    assert any("evaluation_gates.py" in m["data"] for m in maps.values())
    assert any("tune_cache.py" in m["data"] for m in maps.values())
