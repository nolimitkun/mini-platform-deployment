#!/usr/bin/env python3
"""
vLLM recipe reference (https://recipes.vllm.ai, github.com/vllm-project/recipes).

A recipe is the community-verified way to serve a model on a given hardware: the exact
`vllm serve` argv and env per (hardware, strategy), minimum vLLM version, supported
hardware, minimum GPU count per strategy. Used three ways (user decision):
  1. tuning seed     the recipe's values of OUR search-space keys are tried first by
                     Optuna (values outside the space are added to it, so the recipe
                     config is tried exactly); the measured best still wins
  2. checks          warnings for the Gate 1 reviewer, never a failure (recipes are
                     community-maintained and can lag): vLLM version, hardware support,
                     GPU count, dedicated image, trust-remote-code
  3. model page      recipe flags / env vs what we deploy (`diff`, used by publish_model_page)
Recipe flags outside the search space are NEVER applied automatically.

JSON API (scripts/build-recipes-api.mjs in the recipes repo):
  /{hf_id}.json                                  recipe, rendered for its default hardware
  /{hf_id}/hw/{hw}.json                          rendering for one hardware
  /{hf_id}/hw/{hw}/strategies/{strategy}.json    rendering for one (hardware, strategy)

`fetch` never fails: an unreachable API or a missing recipe is a status in recipe.json,
so the Gate 1 notification and the tuning seed always resolve.
"""
import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# Keys of tune_vllm.SPACE a recipe may seed, with their value types.
SEED_KEYS = {"max-num-seqs": int, "max-num-batched-tokens": int, "gpu-memory-utilization": float,
             "kv-cache-dtype": str, "enable-chunked-prefill": bool}
# Set by the platform, not by the serving config: never reported as "not applied".
PLATFORM_FLAGS = {"tensor-parallel-size", "pipeline-parallel-size", "data-parallel-size",
                  "data-parallel-size-local", "enable-expert-parallel", "host", "port",
                  "served-model-name", "load-format", "api-key", "download-dir"}
SHORT = {"tp": "tensor-parallel-size", "pp": "pipeline-parallel-size", "dp": "data-parallel-size"}


# ------------------------------------------------------------------ parsing
def parse_argv(argv: list) -> dict:
    """`vllm serve <model> --a 1 --b --no-c -tp 8` -> {"a": "1", "b": True, "c": False,
    "tensor-parallel-size": "8"}. Values stay strings (as on the command line)."""
    args = list(argv)
    if args[:2] == ["vllm", "serve"]:
        args = args[3:]                      # vllm serve <model>
    flags, i = {}, 0
    while i < len(args):
        tok = args[i]
        if not tok.startswith("-"):
            i += 1
            continue
        name = tok.lstrip("-")
        name, inline = (name.split("=", 1) + [None])[:2] if "=" in name else (name, None)
        name = SHORT.get(name, name)
        if inline is not None:
            flags[name] = inline
        elif i + 1 < len(args) and not args[i + 1].startswith("--") and not re.fullmatch(r"-[a-z]+", args[i + 1]):
            flags[name] = args[i + 1]
            i += 1
        elif name.startswith("no-"):
            flags[name[3:]] = False
        else:
            flags[name] = True
        i += 1
    return flags


def seed_from(flags: dict) -> dict:
    out = {}
    for k, typ in SEED_KEYS.items():
        if k not in flags:
            continue
        v = flags[k]
        try:
            out[k] = v if typ is bool and isinstance(v, bool) else (
                v.lower() == "true" if typ is bool else typ(v))
        except (TypeError, ValueError):
            pass
    return out


def canon(name: str) -> str:
    """Hardware names differ in punctuation only (gpu-profile rtx5090x1 -> rtx5090,
    recipe rtx_5090)."""
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def recipe_hardware(recipe: dict, device: str):
    """The recipe's own key for our device, or None."""
    return next((k for k in ((recipe.get("meta") or {}).get("hardware") or {}) if canon(k) == canon(device)), None)


def version_tuple(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:3]) or (0,)


def strategy_of(par: dict) -> str:
    """Our LLMISVC parallelism -> the recipe strategy name."""
    t, p, d = int(par.get("tensor", 1)), int(par.get("pipeline", 1)), int(par.get("data", 1))
    dl, e = int(par.get("dataLocal", d)), bool(par.get("expert"))
    if p > 1:
        return "multi_node_tp_pp"
    if d > dl:
        return "multi_node_dep" if e else "multi_node_tp_dp"
    if e:
        return "single_node_dep" if d > 1 else "single_node_tep"
    return "single_node_tp"


def min_gpus(recipe: dict, strategy: str, device: str):
    m = recipe.get("strategy_min_gpus") or {}
    hw = m.get(device)
    if isinstance(hw, dict) and strategy in hw:
        return hw[strategy]
    if isinstance(hw, int):
        return hw
    return m.get(strategy)


# ------------------------------------------------------------------ checks
def checks(recipe: dict, rendering: dict, device: str, strategy: str, gpus: int,
           vllm_version: str, allow_remote_code: bool) -> list:
    out = []
    meta, model = recipe.get("meta", {}), recipe.get("model", {})
    device = recipe_hardware(recipe, device) or device
    status = (meta.get("hardware") or {}).get(device)
    if status is None:
        out.append(f"{device} is not in the recipe's hardware list "
                   f"({', '.join(sorted(meta.get('hardware') or {})) or 'none'}): rendering for "
                   f"{rendering.get('hardware')} used as reference")
    elif status not in ("verified", "supported"):
        out.append(f"recipe marks {device} as {status}")
    s_hw = ((recipe.get("strategy_hardware") or {}).get(strategy) or {}).get(device)
    if s_hw == "unsupported":
        out.append(f"recipe marks strategy {strategy} unsupported on {device}")
    need = min_gpus(recipe, strategy, device)
    if isinstance(need, int) and gpus < need:
        out.append(f"recipe needs at least {need} GPUs for {strategy} on {device}, parallelism gives {gpus}")
    mv = model.get("min_vllm_version")
    if mv and vllm_version and version_tuple(vllm_version) < version_tuple(mv):
        out.append(f"recipe requires vLLM >= {mv}, runtime is {vllm_version}")
    img = rendering.get("docker_image") or ""
    if img and not re.fullmatch(r"vllm/vllm-openai(:latest|:v?[\d.]+)?", img):
        out.append(f"recipe uses a dedicated image {img} (runtime: vllm-openai {vllm_version})")
    if parse_argv(rendering.get("argv") or []).get("trust-remote-code") and not allow_remote_code:
        out.append("recipe passes --trust-remote-code; allow-remote-code is false (needs an audited exception)")
    return out


# ------------------------------------------------------------------ diff (model page)
def diff(recipe_ref: dict, deployed: dict) -> dict:
    """Recipe flags vs our deployed serving config (best_config keys, vLLM flag names).
    tuned: keys we tune, recipe value vs ours. not_applied: other recipe flags (we never
    apply them automatically). env_not_applied: recipe env."""
    flags = recipe_ref.get("flags") or {}
    tuned, not_applied = {}, {}
    for k, v in flags.items():
        if k in PLATFORM_FLAGS:
            continue
        if k in SEED_KEYS:
            tuned[k] = {"recipe": recipe_ref.get("seed", {}).get(k, v), "ours": deployed.get(k, "(vLLM default)")}
        elif k in deployed:
            if str(deployed[k]).lower() != str(v).lower():
                tuned[k] = {"recipe": v, "ours": deployed[k]}
        else:
            not_applied[k] = v
    return {"tuned": tuned, "not_applied": not_applied,
            "env_not_applied": recipe_ref.get("env") or {}}


# ------------------------------------------------------------------ fetch
def get_json(url: str):
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "User-Agent": "model-onboarding-pipeline"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def fetch(api, hf_repo, device, parallelism, vllm_version, allow_remote_code) -> dict:
    base = api.rstrip("/")
    hf = urllib.parse.quote(hf_repo, safe="/")
    gpus = int(parallelism.get("tensor", 1)) * int(parallelism.get("pipeline", 1)) * int(parallelism.get("data", 1))
    strategy = strategy_of(parallelism)
    out = {"source": base, "hf_id": hf_repo, "device": device, "strategy": strategy, "gpus": gpus}
    recipe = get_json(f"{base}/{hf}.json")
    if recipe is None:
        return {**out, "status": "not_found", "checks": [], "seed": {}}
    rendering, rendered_for = recipe.get("recommended_command") or {}, None
    hw = recipe_hardware(recipe, device)
    if hw:
        for url, what in ((f"{base}/{hf}/hw/{hw}/strategies/{strategy}.json", f"{hw}/{strategy}"),
                          (f"{base}/{hf}/hw/{hw}.json", hw)):
            r = get_json(url)
            if r:
                rendering, rendered_for = r, what
                break
    flags = parse_argv(rendering.get("argv") or [])
    # Seed only from a rendering for OUR hardware: another device's numbers (a CPU
    # recipe's memory fraction, Hopper's max-num-seqs 5) are not a starting point here.
    seed = seed_from(flags) if rendered_for else {}
    return {**out, "status": "found",
            "rendered_for": rendered_for or f"{rendering.get('hardware')} (default; no rendering for {device}, no seed)",
            "url": f"{base}/{hf_repo}", "date_updated": (recipe.get("meta") or {}).get("date_updated"),
            "min_vllm_version": (recipe.get("model") or {}).get("min_vllm_version"),
            "hardware_status": (recipe.get("meta") or {}).get("hardware"),
            "rendering": {k: rendering.get(k) for k in ("hardware", "strategy", "variant", "docker_image", "command")},
            "argv": rendering.get("argv"), "env": rendering.get("env") or {}, "flags": flags,
            "seed": seed,
            "checks": checks(recipe, rendering, device, strategy, gpus, vllm_version, allow_remote_code)}


def one_line(ref: dict) -> str:
    if ref["status"] == "unavailable":
        return f"vLLM recipe: unavailable ({ref.get('error', '')[:120]})"
    if ref["status"] == "not_found":
        return f"vLLM recipe: none for {ref['hf_id']}"
    w = ref["checks"]
    return (f"vLLM recipe ({ref['rendered_for']}, seed {json.dumps(ref['seed'])}): "
            + ("; ".join(w) if w else "no warning"))


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--api", default="https://recipes.vllm.ai")
    f.add_argument("--hf-repo", required=True)
    f.add_argument("--gpu-profile", required=True)
    f.add_argument("--device", default="auto", help="recipe hardware tag; auto = gpu-profile prefix")
    f.add_argument("--parallelism", default='{"tensor": 1}')
    f.add_argument("--vllm-version", default="")
    f.add_argument("--allow-remote-code", default="false")
    f.add_argument("--out-dir", default="/out")
    a = p.parse_args()
    device = a.device if a.device != "auto" else re.sub(r"x\d+$", "", a.gpu_profile.lower())
    try:
        ref = fetch(a.api, a.hf_repo, device, json.loads(a.parallelism), a.vllm_version,
                    a.allow_remote_code == "true")
    except Exception as e:                       # informational: never fail the run
        ref = {"source": a.api, "hf_id": a.hf_repo, "device": device, "status": "unavailable",
               "error": f"{type(e).__name__}: {e}", "checks": [], "seed": {}}
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "recipe.json").write_text(json.dumps(ref, indent=2))
    (out / "seed").write_text(json.dumps(ref["seed"]))
    (out / "summary").write_text(one_line(ref))
    print(json.dumps({k: v for k, v in ref.items() if k not in ("argv",)}, indent=2))


if __name__ == "__main__":
    main()
