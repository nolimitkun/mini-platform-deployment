"""publish_model_page.py: verdict rules that gate the pipeline before Gate 2."""
import base64
import hashlib
import io
import json
import sys
from pathlib import Path

import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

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
    """S3 semantics needed by publication and lifecycle tests, including checksums."""
    class exceptions:
        class NoSuchKey(Exception):
            pass

    def __init__(self, objects):
        self.objects = objects
        self.metadata = {}
        self.created = []

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise self.exceptions.NoSuchKey()
        raw = self.objects[Key]
        return {"Body": io.BytesIO(raw.encode() if isinstance(raw, str) else raw),
                "Metadata": self.metadata.get(Key, {})}

    def put_object(self, Bucket, Key, Body, ContentType=None, IfNoneMatch=None,
                   Metadata=None, ChecksumSHA256=None):
        if IfNoneMatch == "*" and Key in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        raw = Body.read() if hasattr(Body, "read") else Body
        encoded = raw.encode() if isinstance(raw, str) else raw
        if ChecksumSHA256 and base64.b64encode(hashlib.sha256(encoded).digest()).decode() != ChecksumSHA256:
            raise ClientError({"Error": {"Code": "BadDigest"}}, "PutObject")
        self.objects[Key] = raw
        self.metadata[Key] = Metadata or {}
        if IfNoneMatch:
            self.created.append(Key)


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


def test_inactive_variant_uses_latest_transition_even_for_an_older_run():
    index = {"runs": [{"workflow": "old-prod", "variant_id": "v", "status": "superseded"},
                      {"workflow": "candidate", "variant_id": "v", "status": "withdrawn"}],
             "events": [{"variant_id": "v", "status": "withdrawn"},
                        {"variant_id": "v", "status": "superseded"}]}
    assert pmp.variant_status(index, "v", "hprd") == "superseded"


def test_new_prod_release_supersedes_the_previous_one(monkeypatch):
    ctx, s3 = status_ctx(monkeypatch, [{"workflow": "old", "variant_id": "v", "status": "prod"},
                                       {"workflow": "wf", "variant_id": "v", "status": "hprd"}])
    index = pmp.set_status(ctx, "prod", "")
    assert [r["status"] for r in index["runs"]] == ["superseded", "prod"]


def registry(monkeypatch, variants):
    versions = {v: {"id": v, "customProperties": pmp.props({"lifecycle_status": status,
                                                          "verdict.eval-security": "pass"})}
                for v, status in variants.items()}
    calls = []
    monkeypatch.setenv("MODEL_REGISTRY_URL", "https://registry.test")
    monkeypatch.setattr(pmp, "find_registered_model", lambda name: {"id": "rm"})
    monkeypatch.setattr(pmp, "find_version", lambda rm, name: versions.get(name))

    def call(method, path, body):
        assert method == "PATCH"
        calls.append(path)
        versions[path.rsplit("/", 1)[-1]]["customProperties"] = body["customProperties"]

    monkeypatch.setattr(pmp, "registry_call", call)
    return versions, calls


def test_registry_patches_superseded_and_promoted_variants(monkeypatch):
    ctx, _ = status_ctx(monkeypatch, [{"workflow": "old", "variant_id": "old", "status": "prod"},
                                     {"workflow": "wf", "variant_id": "new", "status": "hprd"}])
    versions, calls = registry(monkeypatch, {"old": "prod", "new": "hprd"})
    pmp.set_status(ctx, "prod", "passed smoke test")
    assert set(calls) == {"/model_versions/old", "/model_versions/new"}
    assert versions["old"]["customProperties"]["lifecycle_status"]["string_value"] == "superseded"
    assert versions["new"]["customProperties"]["lifecycle_status"]["string_value"] == "prod"
    assert all(v["customProperties"]["verdict.eval-security"]["string_value"] == "pass"
               for v in versions.values())


def test_registry_shared_variant_is_patched_once_and_remains_prod(monkeypatch):
    ctx, _ = status_ctx(monkeypatch, [{"workflow": "old", "variant_id": "v", "status": "prod"},
                                     {"workflow": "wf", "variant_id": "v", "status": "hprd"}])
    versions, calls = registry(monkeypatch, {"v": "prod"})
    pmp.set_status(ctx, "prod", "passed smoke test")
    assert calls == ["/model_versions/v"]
    assert versions["v"]["customProperties"]["lifecycle_status"]["string_value"] == "prod"


def test_status_retry_finishes_partial_registry_promotion_without_duplicate_events(monkeypatch):
    ctx, s3 = status_ctx(monkeypatch, [{"workflow": "old", "variant_id": "a-old", "status": "prod"},
                                      {"workflow": "wf", "variant_id": "z-new", "status": "hprd"}])
    versions, _ = registry(monkeypatch, {"a-old": "prod", "z-new": "hprd"})
    real_call = pmp.registry_call

    def fail_new(method, path, body):
        if path.endswith("z-new"):
            raise RuntimeError("registry temporarily unavailable")
        return real_call(method, path, body)

    monkeypatch.setattr(pmp, "registry_call", fail_new)
    with pytest.raises(RuntimeError, match="temporarily unavailable"):
        pmp.set_status(ctx, "prod", "smoke tested", only_if="hprd")
    first = json.loads(s3.objects["p/index.json"])
    assert [r["status"] for r in first["runs"]] == ["superseded", "prod"]
    assert versions["a-old"]["customProperties"]["lifecycle_status"]["string_value"] == "superseded"
    assert versions["z-new"]["customProperties"]["lifecycle_status"]["string_value"] == "hprd"

    monkeypatch.setattr(pmp, "registry_call", real_call)
    retried = pmp.set_status(ctx, "prod", "smoke tested", only_if="hprd")
    assert retried == first
    assert len(retried["events"]) == 2
    assert versions["z-new"]["customProperties"]["lifecycle_status"]["string_value"] == "prod"


def test_conditional_withdrawal_retry_repairs_registry_after_s3_commit(monkeypatch):
    ctx, s3 = status_ctx(monkeypatch, [{"workflow": "wf", "variant_id": "v", "status": "hprd"}])
    versions, _ = registry(monkeypatch, {"v": "hprd"})
    real_call = pmp.registry_call

    def unavailable(*args):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(pmp, "registry_call", unavailable)
    with pytest.raises(RuntimeError, match="unavailable"):
        pmp.set_status(ctx, "withdrawn", "gate rejected", only_if="hprd")
    first = json.loads(s3.objects["p/index.json"])
    monkeypatch.setattr(pmp, "registry_call", real_call)
    assert pmp.set_status(ctx, "withdrawn", "gate rejected", only_if="hprd") == first
    assert len(first["events"]) == 1
    assert versions["v"]["customProperties"]["lifecycle_status"]["string_value"] == "withdrawn"


def publish_ctx():
    return {**CTX, "model_slug": "m", "runtime_digest": "sha256:runtime", "gpu_profile": "gpu1",
            "status": "hprd", "hf_repo": "org/m", "hf_revision": "abc"}


def evidence(tmp_path, ctx):
    path = tmp_path / "summary.json"
    if not path.exists():
        path.write_text('{"verdict":"pass"}')
    return pmp.envelope("scan-model", ctx, {"name": "scanner"}, "pass", {"files": 1},
                        artifacts=pmp.art("summary", str(path), ctx, "scan-model"))


def test_publication_rerun_keeps_production_status_and_registry_properties(tmp_path, monkeypatch):
    ctx = publish_ctx()
    s3 = FakeS3({})
    monkeypatch.setattr(pmp.boto3, "client", lambda *a, **k: s3)
    old = pmp.store({**ctx, "workflow": "old", "status": "prod"}, [evidence(tmp_path, {**ctx, "workflow": "old"})])
    index = pmp.store(ctx, [evidence(tmp_path, ctx)])
    assert old["runs"][0]["status"] == "prod"
    versions, _ = registry(monkeypatch, {"v": "prod"})
    versions["v"]["customProperties"].update(pmp.props({"lifecycle_updated": "original promotion"}))
    pmp.update_registry(ctx, [], index)
    props = versions["v"]["customProperties"]
    assert props["lifecycle_status"]["string_value"] == "prod"
    assert props["lifecycle_updated"]["string_value"] == "original promotion"
    assert props["verdict.eval-security"]["string_value"] == "pass"


@pytest.mark.parametrize("external_failure", ["registry", "docs"])
def test_main_retry_after_external_failure_keeps_one_run_and_original_evidence(tmp_path, monkeypatch, external_failure):
    s3 = FakeS3({})
    monkeypatch.setattr(pmp.boto3, "client", lambda *a, **k: s3)
    versions, _ = registry(monkeypatch, {})
    # Model version creation succeeds on the successful attempt. Inject a failure
    # after durable S3 publication to exercise the actual main entrypoint on retry.
    fail = [True]

    def registry_call(method, path, body):
        if external_failure == "registry" and fail[0]:
            fail[0] = False
            raise RuntimeError("registry temporarily unavailable")
        if method == "POST":
            versions[body["name"]] = {"id": body["name"], "customProperties": body["customProperties"]}
        else:
            versions[path.rsplit("/", 1)[-1]]["customProperties"] = body["customProperties"]

    pages = []

    def docs(ctx, page):
        if external_failure == "docs" and fail[0]:
            fail[0] = False
            raise RuntimeError("docs temporarily unavailable")
        pages.append(page)

    monkeypatch.setattr(pmp, "registry_call", registry_call)
    monkeypatch.setattr(pmp, "publish_page", docs)
    monkeypatch.setattr(pmp, "load", lambda path: {"max-num-seqs": 128} if path == "/in/tune/best_config.json" else None)
    monkeypatch.setattr(pmp, "adapt_scan", lambda ctx: evidence(tmp_path, ctx))
    for name, step in (("adapt_trivy", "scan-image"), ("adapt_tune", "tune"),
                       ("adapt_upstream", "upstream-reference"), ("adapt_recipe", "recipe")):
        monkeypatch.setattr(pmp, name, lambda ctx, step=step: pmp.envelope(step, ctx, {}, "pass", {}))
    monkeypatch.setattr(pmp, "adapt_summary", lambda step, *a, **k: pmp.envelope(step, a[3], {}, "pass", {}))
    real_path = Path
    monkeypatch.setattr(pmp, "Path", lambda path: tmp_path / "out" / str(path)[5:]
                        if str(path).startswith("/out/") else tmp_path / "out"
                        if str(path) == "/out" else real_path(path))
    monkeypatch.setattr(sys, "argv", ["publisher", "--hf-repo", "org/m", "--hf-revision", "abc",
                                     "--runtime-digest", "sha256:runtime", "--gpu-profile", "gpu1",
                                     "--workflow", "wf", "--bucket", "b"])
    monkeypatch.setattr(pmp, "now", lambda: "2026-10-13T12:00:00+00:00")
    with pytest.raises(RuntimeError, match="temporarily unavailable"):
        pmp.main()
    original = dict(s3.objects)
    monkeypatch.setattr(pmp, "now", lambda: "2026-10-13T13:00:00+00:00")
    pmp.main()
    assert s3.objects == original
    index = json.loads(s3.objects["model-pages/org--m-abc/index.json"])
    assert len(index["runs"]) == 1
    assert len(s3.created) == len(set(s3.created))
    assert pages and "12:00:00" in pages[0] and "13:00:00" not in pages[0]


def test_retry_after_partial_s3_failure_reuses_first_envelope_timestamp(tmp_path, monkeypatch):
    ctx = publish_ctx()
    s3 = FakeS3({})
    monkeypatch.setattr(pmp.boto3, "client", lambda *a, **k: s3)
    real_put = s3.put_object

    def fail_index(**kwargs):
        if kwargs["Key"] == "p/index.json":
            raise RuntimeError("S3 temporarily unavailable")
        return real_put(**kwargs)

    monkeypatch.setattr(s3, "put_object", fail_index)
    monkeypatch.setattr(pmp, "now", lambda: "first")
    with pytest.raises(RuntimeError, match="temporarily unavailable"):
        pmp.store(ctx, [evidence(tmp_path, ctx)])
    original = dict(s3.objects)
    monkeypatch.setattr(s3, "put_object", real_put)
    monkeypatch.setattr(pmp, "now", lambda: "retry")
    index = pmp.store(ctx, [evidence(tmp_path, ctx)])
    assert index["runs"][0]["published"] == "first"
    assert all(s3.objects[k] == v for k, v in original.items())


def test_republication_preserves_lifecycle_and_collapses_legacy_duplicate_runs(tmp_path, monkeypatch):
    ctx = publish_ctx()
    s3 = FakeS3({})
    monkeypatch.setattr(pmp.boto3, "client", lambda *a, **k: s3)
    env = evidence(tmp_path, ctx)
    index = pmp.store(ctx, [env])
    older = {**index["runs"][0], "status": "hprd"}
    index["runs"][0]["status"] = "prod"
    index["runs"].insert(0, older)
    index["events"] = [{"workflow": "wf", "status": "prod", "at": "promotion"}]
    s3.objects["p/index.json"] = json.dumps(index)
    retried = pmp.store(ctx, [env])
    assert len(retried["runs"]) == 1
    assert retried["runs"][0]["status"] == "prod"
    assert retried["events"] == index["events"]
    assert "_local" in env["artifacts"][0]
    assert "_local" not in retried["runs"][0]["steps"]["scan-model"]["artifacts"][0]


def test_immutable_artifact_collision_is_rejected_without_overwrite(tmp_path, monkeypatch):
    ctx = publish_ctx()
    s3 = FakeS3({})
    monkeypatch.setattr(pmp.boto3, "client", lambda *a, **k: s3)
    pmp.store(ctx, [evidence(tmp_path, ctx)])
    original = dict(s3.objects)
    (tmp_path / "summary.json").write_text("different evidence")
    with pytest.raises(RuntimeError, match="immutable evidence differs"):
        pmp.store(ctx, [evidence(tmp_path, ctx)])
    assert s3.objects == original


def test_existing_artifact_body_is_verified_instead_of_trusting_metadata(tmp_path, monkeypatch):
    ctx = publish_ctx()
    s3 = FakeS3({})
    monkeypatch.setattr(pmp.boto3, "client", lambda *a, **k: s3)
    env = evidence(tmp_path, ctx)
    pmp.store(ctx, [env])
    key = "p/raw/wf/scan-model/summary.json"
    assert s3.metadata[key]["sha256"] == env["artifacts"][0]["sha256"]
    s3.objects[key] = b"corrupt content with unchanged checksum metadata"
    with pytest.raises(RuntimeError, match="immutable evidence differs"):
        pmp.store(ctx, [env])
    assert s3.objects[key].startswith(b"corrupt")


def test_local_artifact_change_since_hashing_is_rejected_by_s3_checksum(tmp_path, monkeypatch):
    ctx = publish_ctx()
    s3 = FakeS3({})
    monkeypatch.setattr(pmp.boto3, "client", lambda *a, **k: s3)
    env = evidence(tmp_path, ctx)
    (tmp_path / "summary.json").write_text("changed after hashing")
    with pytest.raises(ClientError, match="BadDigest"):
        pmp.store(ctx, [env])
    assert s3.objects == {}


def test_immutable_envelope_changes_are_rejected(tmp_path, monkeypatch):
    ctx = publish_ctx()
    s3 = FakeS3({})
    monkeypatch.setattr(pmp.boto3, "client", lambda *a, **k: s3)
    pmp.store(ctx, [evidence(tmp_path, ctx)])
    original = dict(s3.objects)
    changed = evidence(tmp_path, ctx)
    changed["metrics"]["files"] = 2
    with pytest.raises(RuntimeError, match="immutable envelope differs"):
        pmp.store(ctx, [changed])
    assert s3.objects == original


def test_legacy_envelopes_without_checksum_metadata_can_be_retried(tmp_path, monkeypatch):
    ctx = publish_ctx()
    s3 = FakeS3({})
    monkeypatch.setattr(pmp.boto3, "client", lambda *a, **k: s3)
    monkeypatch.setattr(pmp, "now", lambda: "original")
    index = pmp.store(ctx, [evidence(tmp_path, ctx)])
    original = dict(s3.objects)
    s3.metadata.clear()  # Evidence written by the older publisher has no metadata.
    monkeypatch.setattr(pmp, "now", lambda: "retry")
    assert pmp.store(ctx, [evidence(tmp_path, ctx)]) == index
    assert s3.objects == original


def test_conditional_creation_uses_boto3_checksum_and_precondition_parameters():
    s3 = pmp.boto3.client("s3", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
    body = b"evidence"
    digest = hashlib.sha256(body).hexdigest()
    expected = {"Bucket": "b", "Key": "key", "Body": body, "ContentType": "application/octet-stream",
                "IfNoneMatch": "*", "Metadata": {"sha256": digest},
                "ChecksumSHA256": base64.b64encode(hashlib.sha256(body).digest()).decode()}
    with Stubber(s3) as stub:
        stub.add_response("put_object", {"ETag": '"etag"'}, expected)
        assert pmp.create_s3(s3, "b", "key", body, digest, "application/octet-stream")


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


def upstream(monkeypatch, files):
    monkeypatch.setattr(pmp, "load", lambda p: files.get(p))
    monkeypatch.setattr(pmp, "art", lambda *a: [])
    return pmp.adapt_upstream(CTX)


REF = {"source": "https://ci.vllm.ai", "target": {"device": "rtx5090", "gpus": 1, "precision": "bf16"},
       "eval": {"exact_match": {}}, "perf": {"points": [], "reason": "no upstream run on rtx5090/tp1/bf16",
                                             "available": ["b300/tp1/bf16"]}}


def test_upstream_comparison_never_fails_the_page(monkeypatch):
    assert upstream(monkeypatch, {})["verdict"] == "unavailable"           # API unreachable
    acc = {"rows": [{"filter": "strict-match", "ours": 0.25, "upstream": 0.3154, "z": -3.6}],
           "warnings": ["gsm8k 5-shot strict-match: 0.2500 vs upstream 0.3154"]}
    e = upstream(monkeypatch, {"/in/upstream/reference.json": REF, "/in/upstream/accuracy.json": acc})
    assert e["verdict"] == "warn" and e["metrics"]["gsm8k_5shot.strict-match.z"] == -3.6
    assert any(f.startswith("WARN gsm8k") for f in e["findings"])
    assert any("rtx5090/tp1/bf16" in f and "b300/tp1/bf16" in f for f in e["findings"])


def test_upstream_reference_without_any_data(monkeypatch):
    e = upstream(monkeypatch, {"/in/upstream/reference.json": {**REF, "eval": None}})
    assert e["verdict"] == "no_reference" and e["metrics"] == {}


def test_upstream_planned_but_not_measured_is_reported(monkeypatch):
    e = upstream(monkeypatch, {"/in/upstream/reference.json": REF})        # eval-upstream crashed
    assert "accuracy: eval-upstream produced no result" in e["findings"] and e["verdict"] == "incomplete"


def test_recipe_diff_on_the_page(monkeypatch):
    ref = {"status": "found", "url": "https://recipes.vllm.ai/moonshotai/Kimi-K3", "rendered_for": "mi355x",
           "checks": ["recipe passes --trust-remote-code; allow-remote-code is false"],
           "seed": {"max-num-seqs": 128}, "env": {"VLLM_ROCM_USE_AITER": "1"},
           "flags": {"max-num-seqs": "128", "reasoning-parser": "kimi_k3", "tensor-parallel-size": "8"}}
    best = {"max-num-seqs": 256, "metrics": {"tok_s": 1}, "model_id": "m"}
    files = {"/in/upstream/recipe.json": ref, "/in/tune/best_config.json": best}
    monkeypatch.setattr(pmp, "load", lambda p: files.get(p))
    monkeypatch.setattr(pmp, "art", lambda *a: [])
    e = pmp.adapt_recipe(CTX)
    assert e["verdict"] == "warn"
    assert e["metrics"] == {"max-num-seqs.recipe": 128, "max-num-seqs.ours": 256}
    assert "recipe flag not applied: --reasoning-parser kimi_k3" in e["findings"]
    assert "recipe env not applied: VLLM_ROCM_USE_AITER=1" in e["findings"]
    assert not any("tensor-parallel-size" in f for f in e["findings"])


def test_no_recipe_is_not_a_failure(monkeypatch):
    monkeypatch.setattr(pmp, "load", lambda p: {"status": "not_found"} if "recipe" in p else None)
    assert pmp.adapt_recipe(CTX)["verdict"] == "not_found"
    monkeypatch.setattr(pmp, "load", lambda p: None)
    assert pmp.adapt_recipe(CTX)["verdict"] == "unavailable"


def weights_registry(monkeypatch, artifacts):
    calls = []

    def call(method, path, body=None, not_found_ok=False):
        calls.append((method, path, body))
        if method == "GET":
            return {"items": artifacts}
        return {"id": "new"}

    monkeypatch.setattr(pmp, "registry_call", call)
    return calls


WEIGHTS_CTX = {"variant_id": "v1", "weights_uri": "s3://models/org--m/abc",
               "weights_manifest_sha256": "f" * 64}


def test_version_gets_its_weights_as_model_artifact(monkeypatch):
    calls = weights_registry(monkeypatch, [])
    pmp.register_weights("ver", WEIGHTS_CTX)
    method, path, body = calls[-1]
    assert (method, path) == ("POST", "/model_versions/ver/artifacts")
    assert body["uri"] == "s3://models/org--m/abc" and body["name"] == "v1"
    assert body["artifactType"] == "model-artifact"
    assert body["customProperties"]["manifest"]["string_value"] == "s3://models/org--m/abc/SHA256SUMS"
    assert body["customProperties"]["manifest_sha256"]["string_value"] == "f" * 64


def test_rerun_updates_the_artifact_in_place(monkeypatch):
    calls = weights_registry(monkeypatch, [{"id": "a1", "name": "v1", "uri": "s3://models/org--m/abc"}])
    pmp.register_weights("ver", WEIGHTS_CTX)
    assert [(m, p) for m, p, _ in calls] == [("GET", "/model_versions/ver/artifacts"),
                                             ("PATCH", "/model_artifacts/a1")]


def test_a_variants_weights_never_move(monkeypatch):
    weights_registry(monkeypatch, [{"id": "a1", "name": "v1", "uri": "s3://models/other/xyz"}])
    with pytest.raises(RuntimeError, match="never move"):
        pmp.register_weights("ver", WEIGHTS_CTX)


def test_report_only_steps_do_not_block():
    verdicts = {"scan-model": "pass", "eval-security": "fail", "bench-perf": "pass"}
    assert pmp.blocking_failures(verdicts) == (["eval-security"], [])
    assert pmp.blocking_failures(verdicts, "eval-security") == ([], ["eval-security"])
    # a missing security summary (garak crashed) is reported too; other steps still block
    verdicts = {"eval-security": "missing", "bench-perf": "fail"}
    assert pmp.blocking_failures(verdicts, "eval-security") == (["bench-perf"], ["eval-security"])
