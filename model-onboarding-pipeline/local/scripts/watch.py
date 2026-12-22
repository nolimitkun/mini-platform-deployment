#!/usr/bin/env python3
"""Prints one line per workflow node that finished, failed or is waiting at a gate,
then exits when the workflow ends. Used as an event stream while a run is in progress.

    local/scripts/watch.py <workflow>
"""
import json
import subprocess
import sys
import time

wf = sys.argv[1]
seen = set()
while True:
    try:
        w = json.loads(subprocess.check_output(
            ["kubectl", "-n", "model-onboarding", "get", "wf", wf, "-o", "json"], text=True))
    except subprocess.CalledProcessError:
        time.sleep(10)
        continue
    st = w.get("status", {})
    for n in st.get("nodes", {}).values():
        if n["type"] not in ("Pod", "Suspend"):
            continue
        phase = n["phase"]
        if n["type"] == "Suspend" and phase == "Running":
            key, line = (n["id"], "WAIT"), f"GATE WAITING: {n['displayName']} ({n['name']})"
        elif phase in ("Succeeded", "Failed", "Error"):
            key, line = (n["id"], phase), f"{phase}: {n['displayName']} {n.get('message', '')[:200]}"
        else:
            continue
        if key not in seen:
            seen.add(key)
            print(line, flush=True)
    if st.get("phase") in ("Succeeded", "Failed", "Error"):
        print(f"WORKFLOW {st['phase']}: {st.get('message', '')}", flush=True)
        break
    time.sleep(15)
