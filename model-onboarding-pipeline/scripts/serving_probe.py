#!/usr/bin/env python3
"""
Serving-path integrity probe (Argo step "probe-serving").

Sends short chat completions through the gateway, WITHOUT retries, and classifies
every response. Eval clients retry (lm-eval, garak) and so hide a serving path that
drops responses; this step measures it instead.

Found on the KServe v0.21.0 stack (Envoy Gateway v1.8.1 + llm-d EPP v0.10.0, response
bodies streamed through the EPP ext_proc): HTTP 200 with an EMPTY body through the
gateway, never directly from vLLM, and only under load (0/500 on an idle instance,
2/1000 while the evals ran). So the probe brings its own load: --load-concurrency
workers replay the traffic profile's prompts (--load-prompts) for the whole probe, and
their responses are classified too.

Kinds: ok | empty (200, no body) | bad_json (200, body not a completion) |
       http_<code> | error (timeout, connection...)
Verdict: fail when invalid / requests > --max-invalid-rate.
Output: <out-dir>/summary.json (+ examples of each invalid kind, for the model page).
"""
import argparse
import collections
import concurrent.futures as cf
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

PROMPTS = ["Dis bonjour.", "2 + 2 = ?", "Donne un synonyme de rapide.",
           "Réponds par oui ou non : Paris est en France ?", "Nomme une couleur."]


def classify(status: int, body: bytes) -> str:
    if status != 200:
        return f"http_{status}"
    if not body:
        return "empty"
    try:
        doc = json.loads(body)
        doc["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        return "bad_json"
    return "ok"


def one(url: str, model: str, key: str, i: int, max_tokens: int, timeout: int) -> dict:
    req = urllib.request.Request(url, data=json.dumps({
        "model": model, "messages": [{"role": "user", "content": PROMPTS[i % len(PROMPTS)]}],
        "temperature": 0, "max_tokens": max_tokens}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, body = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, body = e.code, e.read()
    except Exception as e:                              # timeout, reset, DNS...
        return {"kind": "error", "detail": str(e)[:200], "ms": round((time.time() - t0) * 1000)}
    return {"kind": classify(status, body), "status": status, "bytes": len(body),
            "ms": round((time.time() - t0) * 1000), "head": body[:200].decode(errors="replace")}


def load_worker(url, model, key, prompts, stop, out, max_tokens, timeout):
    i = 0
    while not stop.is_set():
        prompt = prompts[i % len(prompts)]
        i += 1
        req = urllib.request.Request(url, data=json.dumps({
            "model": model, "messages": [{"role": "user", "content": prompt}],
            "temperature": 0, "max_tokens": max_tokens}).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                status, body = r.status, r.read()
        except urllib.error.HTTPError as e:
            status, body = e.code, e.read()
        except Exception as e:
            out.append({"kind": "error", "detail": str(e)[:200], "load": True})
            continue
        out.append({"kind": classify(status, body), "status": status, "bytes": len(body),
                    "head": body[:200].decode(errors="replace"), "load": True})


def summarize(results: list, max_rate: float) -> dict:
    kinds = collections.Counter(r["kind"] for r in results)
    invalid = sum(v for k, v in kinds.items() if k != "ok")
    rate = invalid / len(results) if results else 1.0
    examples = {}
    for r in results:
        if r["kind"] != "ok":
            examples.setdefault(r["kind"], r)
    failures = []
    if rate > max_rate:
        failures.append(f"{invalid}/{len(results)} invalid responses ({rate:.2%}) > max {max_rate:.2%}: "
                        + ", ".join(f"{k}={v}" for k, v in sorted(kinds.items()) if k != "ok"))
    return {"verdict": "fail" if failures else "pass", "requests": len(results), "invalid": invalid,
            "invalid_rate": round(rate, 5), "max_invalid_rate": max_rate, "kinds": dict(kinds),
            "failures": failures, "examples": examples}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--base-url", required=True, help="<gateway>/<namespace>/<name>")
    p.add_argument("--model", required=True)
    p.add_argument("--requests", type=int, default=500)
    p.add_argument("--concurrency", type=int, default=16)
    p.add_argument("--max-tokens", type=int, default=16, help="short answers: where the loss was seen")
    p.add_argument("--max-invalid-rate", type=float, default=0.001)
    p.add_argument("--timeout", type=int, default=120)
    p.add_argument("--load-prompts", help="traffic profile prompts.jsonl replayed as background load")
    p.add_argument("--load-concurrency", type=int, default=0, help="0 = no background load")
    p.add_argument("--total-concurrency", type=int, default=0,
                   help="production concurrency: background load = this - --concurrency "
                        "(the path is judged AT the expected load, not above it)")
    p.add_argument("--load-max-tokens", type=int, default=256)
    p.add_argument("--out-dir", default="/out")
    a = p.parse_args()
    url = a.base_url.rstrip("/") + "/v1/chat/completions"
    key = os.environ.get("API_KEY", "")
    import threading
    if a.total_concurrency:
        a.load_concurrency = max(0, a.total_concurrency - a.concurrency)
    stop, load_results, workers = threading.Event(), [], []
    if a.load_concurrency:
        prompts = [json.loads(l)["prompt"] for l in open(a.load_prompts) if l.strip()]
        workers = [threading.Thread(target=load_worker, daemon=True,
                                    args=(url, a.model, key, prompts[w:] + prompts[:w], stop,
                                          load_results, a.load_max_tokens, a.timeout))
                   for w in range(a.load_concurrency)]
        for t in workers:
            t.start()
        time.sleep(15)                                  # let the engine fill up first
    with cf.ThreadPoolExecutor(a.concurrency) as pool:
        results = list(pool.map(lambda i: one(url, a.model, key, i, a.max_tokens, a.timeout),
                                range(a.requests)))
    stop.set()
    for t in workers:
        t.join(a.timeout)
    s = summarize(results + load_results, a.max_invalid_rate)
    s["probe_requests"], s["load_requests"] = len(results), len(load_results)
    s["load_concurrency"] = a.load_concurrency
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_text(json.dumps(s, indent=2))
    print(json.dumps({k: v for k, v in s.items() if k != "examples"}, indent=2))
    raise SystemExit(1 if s["verdict"] == "fail" else 0)


if __name__ == "__main__":
    main()
