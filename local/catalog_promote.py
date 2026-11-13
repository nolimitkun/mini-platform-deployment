#!/usr/bin/env python3
"""Points one KServe model of the platform catalog at a new release.

    catalog_promote.py CATALOG_YAML CHANGE_JSON

CHANGE_JSON is a run's catalog-change output (gitops-promote --catalog):
{"catalog": NAME, "deployment": "<namespace>/<slug>", "servedModel": ID, "transaction": WF}.
Only the entry's `deployment` and `servedModel` lines change; comments, order and every
other line of catalog/models.yaml stay as they are. A model that is not in the catalog,
or not provider KServe, is refused: adding one is a platform decision (placement,
price), not a release. Exit status 3 when the entry already points at the release.
"""
import json
import re
import sys
from pathlib import Path

NOTHING_TO_DO = 3


def promote(text: str, name: str, deployment: str, served: str) -> str:
    lines = text.splitlines(keepends=True)
    try:
        start = next(i for i, l in enumerate(lines) if l.rstrip("\n") == "models:")
    except StopIteration:
        raise ValueError("catalog has no top-level models: section") from None
    head = re.compile(r"  " + re.escape(name) + r":\s*$")
    entry = None
    for i in range(start + 1, len(lines)):
        line = lines[i]
        if line.strip() and not line.startswith(" ") and not line.startswith("#"):
            break                                  # next top-level key
        if head.fullmatch(line.rstrip("\n")):
            entry = i
            break
    if entry is None:
        raise ValueError(f"catalog has no model {name!r}: add it on the platform first")
    end = entry + 1
    while end < len(lines):
        line = lines[end]
        if line.strip() and not line.startswith("#") and len(line) - len(line.lstrip(" ")) <= 2:
            break
        end += 1
    block = lines[entry + 1:end]
    if not any(re.fullmatch(r"    provider: KServe\s*", l.rstrip("\n")) for l in block):
        raise ValueError(f"catalog model {name!r} is not provider KServe")
    found = set()
    for j, line in enumerate(block):
        for key, value in (("deployment", deployment), ("servedModel", served)):
            if re.match(r"    " + key + r":", line):
                block[j] = f"    {key}: {value}\n"
                found.add(key)
    if found != {"deployment", "servedModel"}:
        raise ValueError(f"catalog model {name!r} lacks {sorted({'deployment', 'servedModel'} - found)}")
    return "".join(lines[:entry + 1] + block + lines[end:])


def main():
    catalog, change_file = Path(sys.argv[1]), Path(sys.argv[2])
    change = json.loads(change_file.read_text())
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9-]*", change["deployment"]):
        sys.exit(f"deployment must be namespace/name: {change['deployment']!r}")
    if any(c.isspace() for c in change["servedModel"]) or not change["servedModel"]:
        sys.exit("servedModel must be a single non-empty token")
    before = catalog.read_text()
    try:
        after = promote(before, change["catalog"], change["deployment"], change["servedModel"])
    except ValueError as e:
        sys.exit(str(e))
    if after == before:
        print(f"catalog model {change['catalog']} already points at {change['deployment']}")
        sys.exit(NOTHING_TO_DO)
    catalog.write_text(after)


if __name__ == "__main__":
    main()
