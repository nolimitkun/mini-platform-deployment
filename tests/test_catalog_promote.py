"""Catalog promotion: one KServe entry of the platform catalog moves to a new release."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "local"))
from catalog_promote import promote  # noqa: E402

CATALOG = """\
# The platform's model catalog.
servingNamespaces:
  - model-prod

models:
  # On the local GPU: the pipeline's release in model-prod.
  qwen3.6-27b:
    placement: onprem
    provider: KServe
    deployment: model-prod/old-release
    servedModel: org/model@old

  # Hosted.
  deepseek-v4-pro:
    placement: external
    provider: Deepseek
    secretRef: agentgateway-deepseek

tasks:
  chat: [qwen3.6-27b]
"""


def test_only_the_two_release_lines_change():
    out = promote(CATALOG, "qwen3.6-27b", "model-prod/new-release", "org/model@new")
    changed = [(a, b) for a, b in zip(CATALOG.splitlines(), out.splitlines()) if a != b]
    assert changed == [("    deployment: model-prod/old-release", "    deployment: model-prod/new-release"),
                       ("    servedModel: org/model@old", "    servedModel: org/model@new")]
    assert len(out.splitlines()) == len(CATALOG.splitlines())


@pytest.mark.parametrize("name,error", [
    ("missing-model", "no model"), ("deepseek-v4-pro", "not provider KServe"),
    ("chat", "no model"),                       # a key outside models: is not a model
])
def test_refuses_what_a_release_cannot_decide(name, error):
    with pytest.raises(ValueError, match=error):
        promote(CATALOG, name, "model-prod/x", "y")


def test_cli_reports_nothing_to_do_and_rejects_bad_records(tmp_path):
    catalog, change = tmp_path / "models.yaml", tmp_path / "change.json"
    catalog.write_text(CATALOG)
    run = lambda: subprocess.run([sys.executable, str(ROOT / "local/catalog_promote.py"), str(catalog), str(change)],
                                 capture_output=True, text=True)
    change.write_text(json.dumps({"catalog": "qwen3.6-27b", "deployment": "model-prod/old-release",
                                  "servedModel": "org/model@old", "transaction": "wf"}))
    assert run().returncode == 3 and catalog.read_text() == CATALOG
    change.write_text(json.dumps({"catalog": "qwen3.6-27b", "deployment": "model-prod/x\n  evil: 1",
                                  "servedModel": "s", "transaction": "wf"}))
    assert run().returncode == 1 and catalog.read_text() == CATALOG
