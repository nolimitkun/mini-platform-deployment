#!/usr/bin/env python3
"""Publish tuning cache generations with one committed, content-verified manifest.

Each run writes a separate generation. The canonical manifest is replaced only
after all three successful outputs have been uploaded and verified. An interrupted
refresh therefore cannot combine old best-config with new trials/reference data.
The CLI runs in the Python+boto3 tool image and uses its usual AWS credentials and
the optional S3_ENDPOINT environment variable.
"""
import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

FILES = {"best_config.json": dict, "trials.json": list, "reference.json": dict}
SCHEMA_VERSION = 1


def canonical_prefix(value: str) -> str:
    value = value.strip("/")
    if not value or any(part in ("", ".", "..") for part in value.split("/")):
        raise ValueError("cache prefix must contain nonempty key components")
    return value


def generation_prefix(prefix: str, generation: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", generation):
        raise ValueError("generation must be a workflow name")
    return f"{canonical_prefix(prefix)}/generations/{generation}"


def get_body(client, bucket: str, key: str):
    try:
        return client.get_object(Bucket=bucket, Key=key)["Body"]
    except Exception as error:
        # Treat only a missing key as a miss. Permission/outage errors must not
        # silently start expensive GPU work or permit destructive cache writes.
        code = getattr(error, "response", {}).get("Error", {}).get("Code")
        if code in ("NoSuchKey", "NotFound", "404"):
            return None
        raise


def read_object(client, bucket: str, key: str):
    body = get_body(client, bucket, key)
    if body is None:
        return None
    try:
        return body.read()
    finally:
        body.close()


def object_sha256(client, bucket: str, key: str):
    body = get_body(client, bucket, key)
    if body is None:
        return None
    try:
        digest = hashlib.sha256()
        while chunk := body.read(1024 * 1024):
            digest.update(chunk)
        return digest.hexdigest()
    finally:
        body.close()


def check_manifest(manifest: dict, prefix: str) -> str:
    if not isinstance(manifest, dict) or manifest.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("unsupported cache manifest")
    generation = manifest.get("generation_prefix", "")
    start = f"{prefix}/generations/"
    if not isinstance(generation, str) or not generation.startswith(start):
        raise ValueError("cache generation is outside the canonical prefix")
    if generation_prefix(prefix, generation[len(start):]) != generation:
        raise ValueError("invalid cache generation")
    files = manifest.get("files")
    if not isinstance(files, dict) or set(files) != set(FILES):
        raise ValueError("cache manifest must cover all tuning outputs")
    if any(not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
           for digest in files.values()):
        raise ValueError("invalid cache content hash")
    return generation


def resolve(client, *, bucket: str, prefix: str, mode: str, generation: str,
            inputs_file=None) -> tuple[str, bool]:
    prefix = canonical_prefix(prefix)
    candidate = generation_prefix(prefix, generation)
    if mode not in ("use", "refresh"):
        raise ValueError("cache mode must be use or refresh")
    if mode == "use":
        raw = read_object(client, bucket, f"{prefix}/manifest.json")
        if raw is not None:
            try:
                manifest = json.loads(raw)
                committed = check_manifest(manifest, prefix)
                for name, digest in manifest["files"].items():
                    if object_sha256(client, bucket, f"{committed}/{name}") != digest:
                        raise ValueError(f"cache output {name} is missing or its content changed")
                return committed, True
            except (ValueError, UnicodeDecodeError) as error:
                print(f"ignoring invalid tuning cache: {error}", file=sys.stderr)
    if inputs_file is not None:
        client.put_object(Bucket=bucket, Key=f"{candidate}/inputs.txt",
                          Body=Path(inputs_file).read_bytes(), ContentType="text/plain")
    return candidate, False


def commit(client, *, bucket: str, prefix: str, generation: str, directory) -> dict:
    prefix = canonical_prefix(prefix)
    # Reuse the same validation as resolve before touching any remote object.
    start = f"{prefix}/generations/"
    if not generation.startswith(start) or generation_prefix(prefix, generation[len(start):]) != generation:
        raise ValueError("generation prefix must belong to this cache entry")
    payloads, digests = {}, {}
    for name, expected in FILES.items():
        payload = (Path(directory) / name).read_bytes()
        data = json.loads(payload)
        if not isinstance(data, expected) or not data:
            raise ValueError(f"{name} must contain a nonempty {expected.__name__}")
        payloads[name] = payload
        digests[name] = hashlib.sha256(payload).hexdigest()
    for name, payload in payloads.items():
        client.put_object(Bucket=bucket, Key=f"{generation}/{name}",
                          Body=payload, ContentType="application/json")
    for name, digest in digests.items():
        if object_sha256(client, bucket, f"{generation}/{name}") != digest:
            raise ValueError(f"uploaded cache output {name} does not match its content hash")
    manifest = {"schema_version": SCHEMA_VERSION, "generation_prefix": generation, "files": digests}
    client.put_object(Bucket=bucket, Key=f"{prefix}/manifest.json",
                      Body=json.dumps(manifest, sort_keys=True).encode(), ContentType="application/json")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    lookup = commands.add_parser("resolve")
    publish = commands.add_parser("commit")
    for command in (lookup, publish):
        command.add_argument("--bucket", required=True)
        command.add_argument("--prefix", required=True, help="canonical cache key prefix")
    lookup.add_argument("--mode", choices=("use", "refresh"), default="use")
    lookup.add_argument("--generation", required=True, help="this workflow's unique name")
    lookup.add_argument("--out-prefix", required=True)
    lookup.add_argument("--out-hit", required=True)
    lookup.add_argument("--inputs-file")
    publish.add_argument("--generation-prefix", required=True)
    publish.add_argument("--directory", required=True)
    args = parser.parse_args()
    import boto3
    client = boto3.client("s3", endpoint_url=os.environ.get("S3_ENDPOINT"),
                          region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"))
    if args.command == "resolve":
        prefix, hit = resolve(client, bucket=args.bucket, prefix=args.prefix, mode=args.mode,
                              generation=args.generation, inputs_file=args.inputs_file)
        Path(args.out_prefix).write_text(prefix)
        Path(args.out_hit).write_text(str(hit).lower())
        print(f"tune cache s3://{args.bucket}/{prefix}: hit={str(hit).lower()}")
    else:
        manifest = commit(client, bucket=args.bucket, prefix=args.prefix,
                          generation=args.generation_prefix, directory=args.directory)
        print(f"committed tune cache generation {manifest['generation_prefix']}")


if __name__ == "__main__":
    main()
