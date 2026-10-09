#!/usr/bin/env python3
"""
Static model scan — runs on the downloaded weights before anything loads them.

Two sub-commands:

  verify-hf  (runs in download-model, the only pod with internet access)
      Compares the local SHA256SUMS with the sha256 Hugging Face publishes for
      every LFS file of that exact revision, and saves the repo metadata
      (license, gated, author) next to the weights for the scan step.

  scan       (runs in scan-model, no internet)
      Checks, in order of severity:
        BLOCK  pickle-format weights (.bin/.pt/.pth/.ckpt/.pkl) unless explicitly allowed
        BLOCK  custom code: *.py files or "auto_map" in config/tokenizer config
        BLOCK  dangerous constructs in the Jinja chat template
        BLOCK  modelscan findings of severity CRITICAL/HIGH
        BLOCK  checksum mismatch vs SHA256SUMS
        WARN   files outside the allowlist (executables, archives, binaries...)
        WARN   license not in the allowlist, or missing
        WARN   weight bytes inconsistent with the safetensors index total_size
      Writes /out/summary.json (verdict, findings, warnings) for Gate 1 and the
      model page. Exit 1 on any BLOCK finding.

Remote code and pickle weights are not forbidden forever: a reviewer can audit
them and rerun with --allow-remote-code / --allow-pickle, which is recorded in
the summary (who allowed it is in the workflow parameters / gate approval).
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PICKLE_EXT = {".bin", ".pt", ".pth", ".ckpt", ".pkl", ".pickle"}
ALLOWED_EXT = {".safetensors", ".json", ".txt", ".model", ".tiktoken", ".md",
               ".jinja", ".gitattributes", ".py"}          # .py handled by the remote-code rule
ALLOWED_NAMES = {"LICENSE", "LICENSE.txt", "LICENSE.md", "NOTICE", "USE_POLICY.md",
                 "SHA256SUMS", ".gitattributes"}
# Jinja constructs with no place in a chat template (sandbox escape / SSTI patterns)
TEMPLATE_DANGER = [r"__\w+__", r"\bimport\b", r"\bos\.", r"subprocess", r"\beval\s*\(",
                   r"\bexec\s*\(", r"\bglobals\b", r"\bcycler\b", r"\bjoiner\b",
                   r"\blipsum\b", r"\|\s*attr\b", r"\bself\._"]


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_sums(model_dir: Path) -> dict:
    sums = {}
    for line in (model_dir / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split(maxsplit=1)
        sums[name.lstrip("*").removeprefix("./")] = digest
    return sums


# --------------------------------------------------------------------- verify-hf
def verify_hf(a):
    model_dir = Path(a.model_dir)
    url = f"https://huggingface.co/api/models/{a.repo}/revision/{a.revision}?blobs=true"
    req = urllib.request.Request(url)
    if a.token:
        req.add_header("Authorization", f"Bearer {a.token}")
    with urllib.request.urlopen(req, timeout=60) as r:
        info = json.load(r)

    local = read_sums(model_dir)
    mismatches, missing = [], []
    for s in info.get("siblings", []):
        expected = (s.get("lfs") or {}).get("sha256")
        if not expected:
            continue                      # non-LFS small files: covered by SHA256SUMS only
        name = s["rfilename"]
        if name not in local:
            missing.append(name)
        elif local[name] != expected:
            mismatches.append(name)

    card = info.get("cardData") or {}
    meta = {
        "repo": a.repo,
        "revision": a.revision,
        "resolved_sha": info.get("sha"),
        "author": info.get("author"),
        "gated": info.get("gated"),
        "license": card.get("license") or next(
            (t.split(":", 1)[1] for t in info.get("tags", []) if t.startswith("license:")), None),
        "lfs_files_checked": sum(1 for s in info.get("siblings", []) if s.get("lfs")),
        "mismatches": mismatches,
        "missing": missing,
    }
    Path(a.meta_out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.meta_out).write_text(json.dumps(meta, indent=2))
    print(json.dumps(meta, indent=2))
    if info.get("sha") and info["sha"] != a.revision:
        sys.exit(f"revision {a.revision} resolved to {info['sha']}: pass a full commit sha")
    if mismatches or missing:
        sys.exit(f"checksum verification against Hugging Face failed: {mismatches or missing}")


# --------------------------------------------------------------------- scan
def scan(a):
    model_dir = Path(a.model_dir)
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    block, warn = [], []
    files = sorted(p for p in model_dir.rglob("*") if p.is_file())
    rel = {p: str(p.relative_to(model_dir)) for p in files}

    # 1. integrity: files are exactly what was downloaded and verified against HF
    #    (hashed in parallel: hashlib releases the GIL, one stream per core)
    sums = read_sums(model_dir)
    listed = [p for p in files if rel[p] != "SHA256SUMS" and rel[p] in sums]
    for p in files:
        if rel[p] != "SHA256SUMS" and rel[p] not in sums:
            block.append(f"integrity: {rel[p]} not in SHA256SUMS (added after download?)")
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as pool:
        for p, digest in zip(listed, pool.map(sha256, listed)):
            if digest != sums[rel[p]]:
                block.append(f"integrity: checksum mismatch on {rel[p]}")

    # 2. weight format
    pickles = [rel[p] for p in files if p.suffix in PICKLE_EXT]
    if pickles and not a.allow_pickle:
        block.append(f"pickle-format weights present (code execution on load): {pickles}")
    if not any(p.suffix == ".safetensors" for p in files):
        block.append("no .safetensors weights found")

    # 3. remote code
    py = [rel[p] for p in files if p.suffix == ".py"]
    auto_map = []
    for cfg in ("config.json", "tokenizer_config.json"):
        f = model_dir / cfg
        if f.exists() and "auto_map" in json.loads(f.read_text()):
            auto_map.append(cfg)
    if (py or auto_map) and not a.allow_remote_code:
        block.append(f"custom code requires review (trust_remote_code): py={py} auto_map={auto_map}")

    # 4. chat template
    templates = []
    tc = model_dir / "tokenizer_config.json"
    if tc.exists():
        t = json.loads(tc.read_text()).get("chat_template")
        if isinstance(t, str):
            templates.append(("tokenizer_config.json", t))
        elif isinstance(t, list):
            templates += [(f"tokenizer_config.json[{x.get('name')}]", x.get("template", "")) for x in t]
    templates += [(rel[p], p.read_text(errors="replace")) for p in files if p.suffix == ".jinja"]
    for name, body in templates:
        hits = sorted({m.group(0) for pat in TEMPLATE_DANGER for m in re.finditer(pat, body)})
        if hits:
            block.append(f"chat template {name}: suspicious constructs {hits}")

    # 5. unexpected files
    odd = [rel[p] for p in files
           if p.name not in ALLOWED_NAMES and p.suffix not in ALLOWED_EXT | PICKLE_EXT]
    if odd:
        warn.append(f"files outside the allowlist: {odd}")

    # 6. license
    meta_path = Path(a.meta)
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    lic = (meta.get("license") or "").lower()
    allowed = {x.strip().lower() for x in a.license_allowlist.split(",") if x.strip()}
    if not lic:
        warn.append("license: not declared in the model card")
    elif lic not in allowed:
        warn.append(f"license: '{lic}' not in allowlist, legal review needed")

    # 7. size sanity vs safetensors index
    idx = model_dir / "model.safetensors.index.json"
    if idx.exists():
        declared = json.loads(idx.read_text()).get("metadata", {}).get("total_size")
        actual = sum(p.stat().st_size for p in files if p.suffix == ".safetensors")
        if declared and not (0.95 * declared <= actual <= 1.10 * declared):
            warn.append(f"weights size {actual} vs index total_size {declared}")

    # 8. modelscan (pickle opcodes, Keras lambdas...) — still useful when pickle allowed
    ms_out = out / "modelscan.json"
    try:
        subprocess.run(["modelscan", "-p", str(model_dir), "-r", "json", "-o", str(ms_out)], check=False)
    except FileNotFoundError:
        pass  # reported below as a blocking finding
    if ms_out.exists():
        issues = json.loads(ms_out.read_text()).get("issues", [])
        for i in issues:
            sev = str(i.get("severity", "")).upper()
            if sev in ("CRITICAL", "HIGH"):
                block.append(f"modelscan {sev}: {i.get('description')}")
            elif sev:
                warn.append(f"modelscan {sev}: {i.get('description')}")
    else:
        block.append("modelscan did not produce a report")

    summary = {
        "model_id": f"{a.repo}@{a.revision}",
        "verdict": "fail" if block else ("pass_with_warnings" if warn else "pass"),
        "findings": block,
        "warnings": warn,
        "license": lic or None,
        "allow_pickle": a.allow_pickle,
        "allow_remote_code": a.allow_remote_code,
        "files": len(files),
        "hf_meta": meta,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))
    sys.exit(1 if block else 0)


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("verify-hf")
    v.add_argument("--repo", required=True)
    v.add_argument("--revision", required=True)
    v.add_argument("--model-dir", required=True)
    v.add_argument("--meta-out", required=True)
    v.add_argument("--token", default=None)

    s = sub.add_parser("scan")
    s.add_argument("--repo", required=True)
    s.add_argument("--revision", required=True)
    s.add_argument("--model-dir", required=True)
    s.add_argument("--meta", required=True)
    s.add_argument("--out-dir", default="/out")
    s.add_argument("--license-allowlist", default="apache-2.0,mit")
    s.add_argument("--allow-pickle", action="store_true")
    s.add_argument("--allow-remote-code", action="store_true")

    a = p.parse_args()
    verify_hf(a) if a.cmd == "verify-hf" else scan(a)


if __name__ == "__main__":
    main()
