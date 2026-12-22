"""publish_weights.py: write-once publication of a scanned model directory to S3."""
import hashlib
import io
import sys
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import publish_weights as pw  # noqa: E402


class Body(io.BytesIO):
    def iter_chunks(self, size):
        while chunk := self.read(size):
            yield chunk


class FakeS3:
    """The calls publish_weights makes, on a dict; puts are recorded in order."""

    def __init__(self):
        self.objects = {}   # (bucket, key) -> (bytes, metadata)
        self.puts = []
        self.corrupt = set()

    def head_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        data, meta = self.objects[(Bucket, Key)]
        return {"ContentLength": len(data), "Metadata": meta}

    def get_object(self, Bucket, Key):
        data, _ = self.objects[(Bucket, Key)]
        if Key in self.corrupt:
            data = data + b"x"
        return {"Body": Body(data)}

    def upload_file(self, filename, bucket, key, Config=None, ExtraArgs=None):
        self.objects[(bucket, key)] = (Path(filename).read_bytes(), dict((ExtraArgs or {}).get("Metadata", {})))
        self.puts.append(key)

    def put_object(self, Bucket, Key, Body, Metadata=None):
        self.objects[(Bucket, Key)] = (Body, dict(Metadata or {}))
        self.puts.append(Key)


def model(tmp_path: Path, files: dict) -> Path:
    d = tmp_path / "m"
    lines = []
    for name, data in files.items():
        (d / name).parent.mkdir(parents=True, exist_ok=True)
        (d / name).write_bytes(data)
        lines.append(f"{hashlib.sha256(data).hexdigest()}  ./{name}")
    (d / "SHA256SUMS").write_text("\n".join(sorted(lines, key=lambda x: x[66:])) + "\n")
    return d


FILES = {"config.json": b"{}", "model.safetensors": b"w" * 1000, "sub/tokenizer.json": b"t"}


def test_publishes_every_file_then_the_manifest_last(tmp_path):
    s3, d = FakeS3(), model(tmp_path, FILES)
    out = pw.publish(s3, d, "models", "org--m/abc", workers=2, verify=True)
    assert out.startswith("published s3://models/org--m/abc: 3 files")
    assert s3.puts[-1] == "org--m/abc/SHA256SUMS"
    assert set(s3.puts[:-1]) == {f"org--m/abc/{n}" for n in FILES}
    data, meta = s3.objects[("models", "org--m/abc/model.safetensors")]
    assert data == FILES["model.safetensors"] and meta["sha256"] == hashlib.sha256(data).hexdigest()


def test_rerun_with_the_same_manifest_uploads_nothing(tmp_path):
    s3, d = FakeS3(), model(tmp_path, FILES)
    pw.publish(s3, d, "models", "p", 2, True)
    s3.puts.clear()
    assert pw.publish(s3, d, "models", "p", 2, True).startswith("already published")
    assert s3.puts == []


def test_a_half_finished_attempt_is_completed(tmp_path):
    s3, d = FakeS3(), model(tmp_path, FILES)
    pw.publish(s3, d, "models", "p", 1, True)
    del s3.objects[("models", "p/SHA256SUMS")]
    del s3.objects[("models", "p/sub/tokenizer.json")]
    s3.puts.clear()
    assert pw.publish(s3, d, "models", "p", 1, True).startswith("published")
    assert s3.puts == ["p/sub/tokenizer.json", "p/SHA256SUMS"]


def test_a_different_published_manifest_is_never_overwritten(tmp_path):
    s3 = FakeS3()
    pw.publish(s3, model(tmp_path / "a", FILES), "models", "p", 2, True)
    other = model(tmp_path / "b", {**FILES, "model.safetensors": b"other"})
    with pytest.raises(SystemExit, match="different manifest"):
        pw.publish(s3, other, "models", "p", 2, True)


def test_an_object_with_other_content_is_never_overwritten(tmp_path):
    s3, d = FakeS3(), model(tmp_path, FILES)
    s3.objects[("models", "p/model.safetensors")] = (b"evil", {"sha256": "0" * 64})
    with pytest.raises(SystemExit, match="exists with other content"):
        pw.publish(s3, d, "models", "p", 1, True)
    assert ("models", "p/SHA256SUMS") not in s3.objects


def test_local_change_after_the_scan_is_refused(tmp_path):
    s3, d = FakeS3(), model(tmp_path, FILES)
    (d / "model.safetensors").write_bytes(b"tampered")
    with pytest.raises(SystemExit, match="changed since the scan"):
        pw.publish(s3, d, "models", "p", 1, True)
    assert ("models", "p/SHA256SUMS") not in s3.objects


def test_read_back_mismatch_fails_before_the_manifest(tmp_path):
    s3, d = FakeS3(), model(tmp_path, FILES)
    s3.corrupt.add("p/config.json")
    with pytest.raises(SystemExit, match="reads back"):
        pw.publish(s3, d, "models", "p", 1, True)
    assert ("models", "p/SHA256SUMS") not in s3.objects


@pytest.mark.parametrize("line", ["abc  ./x", f"{'a' * 64}  ../escape", f"{'a' * 64}  /abs"])
def test_manifest_paths_cannot_escape(line):
    with pytest.raises(ValueError):
        pw.parse_manifest(line)


def test_manifest_digest_is_the_sha256_of_the_manifest_bytes(tmp_path):
    d = model(tmp_path, FILES)
    assert pw.manifest_digest(d) == hashlib.sha256((d / "SHA256SUMS").read_bytes()).hexdigest()
