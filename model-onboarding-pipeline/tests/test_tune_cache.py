"""Tuning generations commit together and refresh failures preserve old cache data."""
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import tune_cache as tc

PREFIX = "tune-cache/model/inputs-hash"
BUCKET = "artifacts"


class S3Error(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class FakeS3:
    def __init__(self):
        self.objects, self.puts = {}, []
        self.read_errors, self.write_errors, self.corrupt = {}, {}, set()

    def get_object(self, *, Bucket, Key):
        if Key in self.read_errors:
            raise S3Error(self.read_errors[Key])
        if Key not in self.objects:
            raise S3Error("NoSuchKey")
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, *, Bucket, Key, Body, ContentType):
        if Key in self.write_errors:
            raise S3Error(self.write_errors[Key])
        self.puts.append(Key)
        self.objects[Key] = b"corrupt" if Key in self.corrupt else Body


def outputs(tmp_path, suffix="old"):
    folder = tmp_path / suffix
    folder.mkdir()
    for name, value in {"best_config.json": {"max-num-seqs": 64, "test": suffix},
                        "trials.json": [{"status": "ok", "value": 10}],
                        "reference.json": {"ifeval": 70}}.items():
        (folder / name).write_text(json.dumps(value))
    return folder


def commit(client, folder, generation="old"):
    return tc.commit(client, bucket=BUCKET, prefix=PREFIX,
                     generation=f"{PREFIX}/generations/{generation}", directory=folder)


def resolve(client, mode="use", generation="new", **kwargs):
    return tc.resolve(client, bucket=BUCKET, prefix=PREFIX, mode=mode,
                      generation=generation, **kwargs)


def test_committed_generation_is_a_content_verified_hit(tmp_path):
    s3 = FakeS3()
    manifest = commit(s3, outputs(tmp_path))
    assert resolve(s3) == (f"{PREFIX}/generations/old", True)
    assert set(manifest["files"]) == set(tc.FILES)
    assert s3.puts[-1] == f"{PREFIX}/manifest.json"


def test_legacy_loose_outputs_are_never_a_cache_hit(tmp_path):
    s3 = FakeS3()
    for name in tc.FILES:
        s3.objects[f"{PREFIX}/{name}"] = b"{}"
    inputs = tmp_path / "inputs.txt"
    inputs.write_text("hash inputs\n")
    assert resolve(s3, inputs_file=inputs) == (f"{PREFIX}/generations/new", False)
    assert s3.objects[f"{PREFIX}/generations/new/inputs.txt"] == b"hash inputs\n"


def test_refresh_keeps_previous_commit_until_new_generation_is_ready(tmp_path):
    s3 = FakeS3()
    commit(s3, outputs(tmp_path))
    old_manifest = s3.objects[f"{PREFIX}/manifest.json"]
    assert resolve(s3, mode="refresh") == (f"{PREFIX}/generations/new", False)
    # Simulate an unsuccessful tune that wrote only trials and reference.
    s3.objects[f"{PREFIX}/generations/new/trials.json"] = b'[{"status":"server_failed"}]'
    s3.objects[f"{PREFIX}/generations/new/reference.json"] = b'{"ifeval":20}'
    assert s3.objects[f"{PREFIX}/manifest.json"] == old_manifest
    assert resolve(s3) == (f"{PREFIX}/generations/old", True)


def test_interrupted_upload_preserves_previous_committed_generation(tmp_path):
    s3 = FakeS3()
    commit(s3, outputs(tmp_path))
    previous = s3.objects[f"{PREFIX}/manifest.json"]
    s3.write_errors[f"{PREFIX}/generations/new/reference.json"] = "InternalError"
    with pytest.raises(S3Error):
        commit(s3, outputs(tmp_path, "new"), "new")
    assert s3.objects[f"{PREFIX}/manifest.json"] == previous
    assert resolve(s3) == (f"{PREFIX}/generations/old", True)


@pytest.mark.parametrize("name", list(tc.FILES))
def test_changed_or_missing_committed_output_is_a_miss(tmp_path, name):
    s3 = FakeS3()
    commit(s3, outputs(tmp_path))
    key = f"{PREFIX}/generations/old/{name}"
    s3.objects[key] += b"changed"
    assert resolve(s3) == (f"{PREFIX}/generations/new", False)
    del s3.objects[key]
    assert resolve(s3) == (f"{PREFIX}/generations/new", False)


def test_corrupted_upload_does_not_publish_a_manifest(tmp_path):
    s3 = FakeS3()
    s3.corrupt.add(f"{PREFIX}/generations/new/reference.json")
    with pytest.raises(ValueError, match="does not match"):
        commit(s3, outputs(tmp_path), "new")
    assert f"{PREFIX}/manifest.json" not in s3.objects


@pytest.mark.parametrize("name, payload", [
    ("best_config.json", "{}"), ("trials.json", "[]"),
    ("reference.json", "[]"), ("reference.json", "not json"),
])
def test_invalid_outputs_are_rejected_before_any_upload(tmp_path, name, payload):
    s3 = FakeS3()
    folder = outputs(tmp_path)
    (folder / name).write_text(payload)
    with pytest.raises(ValueError):
        commit(s3, folder)
    assert s3.puts == []


def test_missing_output_does_not_publish_partial_generation(tmp_path):
    s3 = FakeS3()
    folder = outputs(tmp_path)
    (folder / "best_config.json").unlink()
    with pytest.raises(FileNotFoundError):
        commit(s3, folder)
    assert s3.puts == []


@pytest.mark.parametrize("payload", [b"not json", b"{}", b"[]",
    json.dumps({"schema_version": 1, "generation_prefix": "another/cache/generations/old",
                "files": {name: "a" * 64 for name in tc.FILES}}).encode()])
def test_invalid_or_cross_entry_manifest_is_a_miss(payload):
    s3 = FakeS3()
    s3.objects[f"{PREFIX}/manifest.json"] = payload
    assert resolve(s3) == (f"{PREFIX}/generations/new", False)


@pytest.mark.parametrize("on_output", [False, True])
def test_permission_errors_propagate_instead_of_starting_a_new_tune(tmp_path, on_output):
    s3 = FakeS3()
    commit(s3, outputs(tmp_path))
    key = f"{PREFIX}/generations/old/reference.json" if on_output else f"{PREFIX}/manifest.json"
    s3.read_errors[key] = "AccessDenied"
    with pytest.raises(S3Error):
        resolve(s3)


def test_commit_rejects_other_entry_generation_before_any_upload(tmp_path):
    s3 = FakeS3()
    with pytest.raises(ValueError, match="must belong"):
        tc.commit(s3, bucket=BUCKET, prefix=PREFIX, generation="other/generations/run",
                  directory=outputs(tmp_path))
    assert s3.puts == []
