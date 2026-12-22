#!/usr/bin/env python3
"""
Publishes a scanned model directory to the weight store (S3: MinIO on the platform).

    publish_weights.py --model-dir /weights/models/<repo>/<rev> --uri s3://models/<repo>/<rev>

The directory's SHA256SUMS (written at download, checked by the scan) is the manifest:
every file it lists is uploaded under the URI's prefix, with its sha256 as object
metadata, then read back and hashed; SHA256SUMS goes last. Its presence is what
"published" means: serving clusters only ever get a URI whose manifest is in place.

Write-once:
  - manifest already published and identical -> nothing to do (re-run, or another run
    of the same revision); every listed object is checked against it (size, sha256
    metadata) so a half-finished earlier attempt is completed, never trusted;
  - manifest published and different -> fail: a revision never changes;
  - an object already there with another sha256 -> fail.
The bucket's object locking keeps every version anyway: an overwrite by anyone else
leaves the published bytes readable and visible in the version history.

Credentials: AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY (the pipeline's account, which
may write but not delete in the weight store); endpoint: --endpoint or S3_ENDPOINT.
"""
import argparse
import concurrent.futures
import hashlib
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

MANIFEST = "SHA256SUMS"
CHUNK = 8 * 1024 * 1024


def parse_manifest(text: str) -> dict:
    """SHA256SUMS lines ('<hex>  ./path' or '<hex>  path') -> {relative path: hex}."""
    out = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        digest, _, name = line.partition("  ")
        name = name.removeprefix("./")
        if len(digest) != 64 or not name or name.startswith("/") or ".." in Path(name).parts:
            raise ValueError(f"bad manifest line: {line!r}")
        out[name] = digest
    return out


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def manifest_digest(model_dir: Path) -> str:
    """sha256 of the manifest's bytes: pins every file of the revision at once."""
    return hashlib.sha256((model_dir / MANIFEST).read_bytes()).hexdigest()


def sha256_object(s3, bucket: str, key: str) -> str:
    h = hashlib.sha256()
    for chunk in s3.get_object(Bucket=bucket, Key=key)["Body"].iter_chunks(CHUNK):
        h.update(chunk)
    return h.hexdigest()


def head(s3, bucket: str, key: str):
    from botocore.exceptions import ClientError
    try:
        return s3.head_object(Bucket=bucket, Key=key)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return None
        raise


def publish(s3, model_dir: Path, bucket: str, prefix: str, workers: int, verify: bool) -> str:
    from boto3.s3.transfer import TransferConfig

    local_text = (model_dir / MANIFEST).read_text()
    files = parse_manifest(local_text)
    key = lambda name: f"{prefix}/{name}"  # noqa: E731

    published = head(s3, bucket, key(MANIFEST))
    if published is not None:
        remote = parse_manifest(s3.get_object(Bucket=bucket, Key=key(MANIFEST))["Body"].read().decode())
        if remote != files:
            raise SystemExit(f"s3://{bucket}/{prefix} is published with a different manifest: "
                             "refusing to overwrite (a revision is write-once)")

    transfer = TransferConfig(multipart_chunksize=64 * 1024 * 1024, max_concurrency=4)

    def one(name: str) -> str:
        digest = files[name]
        obj = head(s3, bucket, key(name))
        path = model_dir / name
        if obj is not None:
            have = obj.get("Metadata", {}).get("sha256")
            if have != digest or obj["ContentLength"] != path.stat().st_size:
                raise SystemExit(f"s3://{bucket}/{key(name)} exists with other content "
                                 f"(sha256 {have}, {obj['ContentLength']} bytes): refusing to overwrite")
            return "kept"
        if sha256_file(path) != digest:
            raise SystemExit(f"{path} no longer matches the manifest: weights changed since the scan")
        s3.upload_file(str(path), bucket, key(name), Config=transfer,
                       ExtraArgs={"Metadata": {"sha256": digest}})
        if verify and sha256_object(s3, bucket, key(name)) != digest:
            raise SystemExit(f"s3://{bucket}/{key(name)} reads back with another sha256")
        return "uploaded"

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(one, sorted(files)))
    counts = {r: results.count(r) for r in set(results)}

    if published is None:
        # last: from here on the URI counts as published
        s3.put_object(Bucket=bucket, Key=key(MANIFEST), Body=local_text.encode(),
                      Metadata={"sha256": hashlib.sha256(local_text.encode()).hexdigest()})
        state = "published"
    else:
        state = "already published"
    return f"{state} s3://{bucket}/{prefix}: {len(files)} files ({counts})"


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--model-dir", required=True, type=Path)
    p.add_argument("--uri", required=True, help="s3://<bucket>/<repo>/<revision>")
    p.add_argument("--endpoint", default=os.environ.get("S3_ENDPOINT"))
    p.add_argument("--workers", type=int, default=min(8, os.cpu_count() or 1))
    p.add_argument("--no-verify", action="store_true", help="skip reading every object back")
    p.add_argument("--digest-out", type=Path,
                   help="write the published SHA256SUMS' own sha256 here (the registry records it)")
    a = p.parse_args()

    u = urlsplit(a.uri)
    prefix = u.path.strip("/")
    if u.scheme != "s3" or not u.netloc or not prefix:
        sys.exit(f"--uri must be s3://<bucket>/<prefix>, got {a.uri!r}")
    if not (a.model_dir / MANIFEST).is_file():
        sys.exit(f"{a.model_dir}/{MANIFEST} not found: publish only a scanned download")

    import boto3
    s3 = boto3.client("s3", endpoint_url=a.endpoint, region_name="us-east-1")
    print(publish(s3, a.model_dir, u.netloc, prefix, a.workers, not a.no_verify))
    if a.digest_out:
        a.digest_out.write_text(manifest_digest(a.model_dir))


if __name__ == "__main__":
    main()
