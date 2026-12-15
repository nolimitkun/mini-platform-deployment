#!/usr/bin/env python3
"""
The one-GPU handover (workflow parameter free-gpu=true): a node whose only GPU serves prod
can't also tune and stage a candidate, so the run borrows the GPU and gives it back.

  free     after the security gate, before the first GPU step: every LLMInferenceService
           in the prod namespace with replicas > 0 is annotated with its count
           (onboarding.local/scaled-down-from, which gitops-promote keeps as the real count
           when it saves a release for rollback) and scaled to 0. What was scaled down is
           recorded in the ConfigMap gpu-handover-<workflow>.
  restore  in the exit handler, whatever the run's outcome: the run's own prod release, if
           it made one, is scaled to 0 (the previous model keeps the GPU; the new release
           stays onboarded and can be switched on), then every recorded service goes back
           to its count. A run that re-onboarded a model it scaled down leaves that model
           serving its new release. The record is deleted.

Both are idempotent: a retried step finds the annotation or the record and does the same.

  gpu_handover.py free    --namespace model-prod --workflow <name>
  gpu_handover.py restore --namespace model-prod --workflow <name> [--release <slug>]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys

KIND = "llminferenceservice"
ANNOTATION = "onboarding.local/scaled-down-from"


def kubectl(*args: str, input: str | None = None) -> str:
    return subprocess.run(["kubectl", *args], input=input, text=True, check=True,
                          capture_output=True).stdout


def record_name(workflow: str) -> str:
    return f"gpu-handover-{workflow}"[:253]


def services(ns: str) -> list[dict]:
    return json.loads(kubectl("-n", ns, "get", KIND, "-o", "json"))["items"]


def read_record(ns: str, workflow: str) -> dict[str, int] | None:
    out = kubectl("-n", ns, "get", "configmap", record_name(workflow), "-o", "json",
                  "--ignore-not-found")
    if not out.strip():
        return None
    return {k: int(v) for k, v in (json.loads(out).get("data") or {}).items()}


def write_record(ns: str, workflow: str, scaled: dict[str, int]) -> None:
    cm = {"apiVersion": "v1", "kind": "ConfigMap",
          "metadata": {"name": record_name(workflow), "namespace": ns,
                       "labels": {"app.kubernetes.io/part-of": "model-onboarding"}},
          "data": {k: str(v) for k, v in scaled.items()}}
    kubectl("apply", "-f", "-", input=json.dumps(cm))


def scale(ns: str, name: str, replicas: int) -> None:
    kubectl("-n", ns, "patch", KIND, name, "--type", "merge",
            "-p", json.dumps({"spec": {"replicas": replicas}}))


def free(ns: str, workflow: str, out=sys.stdout) -> dict[str, int]:
    scaled = read_record(ns, workflow) or {}
    for svc in services(ns):
        name = svc["metadata"]["name"]
        replicas = svc["spec"].get("replicas", 1)
        noted = (svc["metadata"].get("annotations") or {}).get(ANNOTATION)
        if replicas == 0 and noted is None:
            continue                       # already off before this run: not ours to restore
        count = int(noted) if noted is not None else replicas
        scaled.setdefault(name, count)
    write_record(ns, workflow, scaled)     # before scaling: a crash leaves the record to restore from
    for name, count in scaled.items():
        kubectl("-n", ns, "annotate", KIND, name, "--overwrite", f"{ANNOTATION}={count}")
        scale(ns, name, 0)
        print(f"free-gpu: {ns}/{name} scaled to 0 (was {count})", file=out, flush=True)
    if not scaled:
        print(f"free-gpu: nothing serving in {ns}", file=out, flush=True)
    return scaled


def restore(ns: str, workflow: str, release: str = "", out=sys.stdout) -> None:
    scaled = read_record(ns, workflow)
    if scaled is None:
        print("restore-gpu: no handover record: this run did not take the GPU", file=out, flush=True)
        return
    present = {s["metadata"]["name"]: s for s in services(ns)}
    if release and release in present and release not in scaled:
        scale(ns, release, 0)
        print(f"restore-gpu: {ns}/{release} (this run's release) scaled to 0; switch it on when "
              f"the GPU is free", file=out, flush=True)
    for name, count in scaled.items():
        if name not in present:
            print(f"restore-gpu: {ns}/{name} is gone; nothing to restore", file=out, flush=True)
            continue
        scale(ns, name, count)
        if ANNOTATION in (present[name]["metadata"].get("annotations") or {}):
            kubectl("-n", ns, "annotate", KIND, name, f"{ANNOTATION}-")
        print(f"restore-gpu: {ns}/{name} back to {count}", file=out, flush=True)
    kubectl("-n", ns, "delete", "configmap", record_name(workflow), "--ignore-not-found")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("action", choices=["free", "restore"])
    p.add_argument("--namespace", required=True)
    p.add_argument("--workflow", required=True)
    p.add_argument("--release", default="", help="restore: the run's prod release (model slug)")
    a = p.parse_args(argv)
    if a.action == "free":
        free(a.namespace, a.workflow)
    else:
        restore(a.namespace, a.workflow, a.release)
    return 0


if __name__ == "__main__":
    sys.exit(main())
