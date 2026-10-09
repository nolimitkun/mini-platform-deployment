"""publish_model_page.py: verdict rules that gate the pipeline before Gate 2."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import publish_model_page as pmp  # noqa: E402

CTX = {"model_id": "org/m@abc", "variant_id": "v", "workflow": "wf", "bucket": "b", "prefix": "p"}


def trivy(tmp_path, monkeypatch, vulns):
    f = tmp_path / "trivy.json"
    f.write_text(json.dumps({"Results": [{"Vulnerabilities": vulns}]}))
    real = pmp.load
    monkeypatch.setattr(pmp, "load", lambda p: real(str(f)) if p == "/in/trivy.json" else real(p))
    monkeypatch.setattr(pmp, "art", lambda *a: [])
    return pmp.adapt_trivy(CTX)


def test_unfixed_critical_does_not_fail_scan_image(tmp_path, monkeypatch):
    # same rule as the scan-image gate (--ignore-unfixed)
    e = trivy(tmp_path, monkeypatch, [
        {"Severity": "CRITICAL", "VulnerabilityID": "CVE-1", "PkgName": "linux-libc-dev"}])
    assert e["verdict"] == "pass"
    assert e["metrics"]["critical_unfixed"] == 1


def test_fixable_critical_fails_scan_image(tmp_path, monkeypatch):
    e = trivy(tmp_path, monkeypatch, [
        {"Severity": "CRITICAL", "VulnerabilityID": "CVE-2", "PkgName": "openssl", "FixedVersion": "3.0.1"}])
    assert e["verdict"] == "fail"


def test_load_ignores_directory(tmp_path):
    # Argo materialises a missing optional input as an empty directory
    assert pmp.load(str(tmp_path)) is None


class FakeS3:
    """Just enough of boto3's S3 client for set_status."""
    class exceptions:
        class NoSuchKey(Exception):
            pass

    def __init__(self, objects):
        self.objects = objects

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise self.exceptions.NoSuchKey()
        import io
        return {"Body": io.BytesIO(self.objects[Key].encode())}

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.objects[Key] = Body


def status_ctx(monkeypatch, runs):
    objects = {} if runs is None else {"p/index.json": json.dumps({"runs": runs})}
    s3 = FakeS3(objects)
    monkeypatch.setattr(pmp.boto3, "client", lambda *a, **k: s3)
    monkeypatch.delenv("MODEL_REGISTRY_URL", raising=False)
    return {**CTX, "model_slug": "s", "variant_id": "computed"}, s3


def test_withdraw_only_changes_hprd_runs(monkeypatch):
    ctx, s3 = status_ctx(monkeypatch, [{"workflow": "wf", "variant_id": "v1", "status": "rolled_back"}])
    assert pmp.set_status(ctx, "withdrawn", "", only_if="hprd") is None
    assert json.loads(s3.objects["p/index.json"])["runs"][0]["status"] == "rolled_back"

    ctx, s3 = status_ctx(monkeypatch, [{"workflow": "wf", "variant_id": "v1", "status": "hprd"}])
    index = pmp.set_status(ctx, "withdrawn", "", only_if="hprd")
    assert index["runs"][0]["status"] == "withdrawn"
    assert ctx["variant_id"] == "v1"          # taken from index.json, not recomputed


def test_set_status_is_noop_without_a_published_page(monkeypatch):
    ctx, s3 = status_ctx(monkeypatch, None)
    assert pmp.set_status(ctx, "withdrawn", "", only_if="hprd") is None
    assert s3.objects == {}


def test_variant_shared_by_runs_keeps_its_live_status():
    # same variant (weights/runtime/config/GPU) onboarded twice: run 1 failed, run 2 in prod
    index = {"runs": [{"workflow": "run1", "variant_id": "v", "status": "withdrawn"},
                      {"workflow": "run2", "variant_id": "v", "status": "prod"}]}
    assert pmp.variant_status(index, "v", "withdrawn") == "prod"
    index["runs"][1]["status"] = "rolled_back"
    assert pmp.variant_status(index, "v", "rolled_back") == "rolled_back"


def test_new_prod_release_supersedes_the_previous_one(monkeypatch):
    ctx, s3 = status_ctx(monkeypatch, [{"workflow": "old", "variant_id": "v", "status": "prod"},
                                       {"workflow": "wf", "variant_id": "v", "status": "hprd"}])
    index = pmp.set_status(ctx, "prod", "")
    assert [r["status"] for r in index["runs"]] == ["superseded", "prod"]


def test_full_tool_output_is_kept_as_evidence(tmp_path):
    out = tmp_path / "security"
    (out / "nested").mkdir(parents=True)
    (out / "summary.json").write_text("{}")
    (out / "garak.report.jsonl").write_text('{"entry_type": "eval"}\n')
    (out / "nested" / "samples.jsonl").write_text("x\n")
    arts = pmp.art_dir(str(out), CTX, "eval-security")
    assert [a["name"] for a in arts] == ["garak.report.jsonl", "nested/samples.jsonl", "summary.json"]
    assert arts[1]["uri"] == "s3://b/p/raw/wf/eval-security/nested/samples.jsonl"
    assert all(len(a["sha256"]) == 64 and a["bytes"] > 0 for a in arts)
    assert pmp.art_dir(str(tmp_path / "missing"), CTX, "x") == []   # failed step, no output
