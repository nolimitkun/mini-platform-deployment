#!/usr/bin/env python3
"""
Extracts one primary score (0-100) per task from an lm-eval-harness output dir.

Shared by eval-reference and eval-intelligence so both sides of the
"served vs reference" comparison are scored by exactly the same code.

Usage: lm_eval_scores.py <lm_eval_output_dir>  -> prints {"task": score, ...}

PRIMARY maps each task to its metric name in the results JSON. Adapt it after
the first run against your pinned lm-eval version (metric names and filters
such as "exact_match,flexible-extract" differ between tasks and versions).
"""
import glob
import json
import sys

PRIMARY = {
    "mmlu_pro": "exact_match",
    "gpqa_diamond_cot_zeroshot": "exact_match",
    "bbh_cot_zeroshot": "exact_match",
    "ifeval": "prompt_level_strict_acc",
    # math_verify (symbolic equivalence), not exact_match: chat answers don't follow
    # the few-shot "Final Answer" format, so exact_match scores ~0 (lm-eval 0.4.13)
    "minerva_math500": "math_verify",
    "french_bench_gen": "exact_match",
    "ruler": "score",
}


def scores(out_dir: str) -> dict:
    files = sorted(glob.glob(f"{out_dir}/**/results_*.json", recursive=True))
    if not files:
        raise SystemExit(f"no lm-eval results under {out_dir}")
    results = json.load(open(files[-1]))["results"]
    out = {}
    for task, metric in PRIMARY.items():
        if task not in results:
            continue
        vals = [v for k, v in results[task].items()
                if k.split(",")[0] == metric and isinstance(v, (int, float))]
        if vals:
            out[task] = round(100 * vals[0], 2)
    return out


if __name__ == "__main__":
    print(json.dumps(scores(sys.argv[1]), indent=2))
