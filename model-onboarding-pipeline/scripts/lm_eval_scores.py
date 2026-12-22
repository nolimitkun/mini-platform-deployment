#!/usr/bin/env python3
"""
Extracts one primary score (0-100) per task from an lm-eval-harness output dir.

Shared by eval-reference and eval-intelligence so both sides of the
"served vs reference" comparison are scored by exactly the same code.

Usage: lm_eval_scores.py <lm_eval_output_dir> --tasks task,group,...

PRIMARY pins both metric and filter to the lm-eval 0.4.13 definitions. Requested
groups and tags must produce every required score; a version or metric change
requires an explicit mapping update, never a silently omitted comparison.
"""
import argparse
import glob
import json
import math
import sys

PRIMARY = {
    "mmlu_pro": "exact_match,custom-extract",
    "gpqa_diamond_cot_zeroshot": "exact_match,flexible-extract",
    "bbh_cot_zeroshot": "exact_match,flexible-extract",
    "ifeval": "prompt_level_strict_acc,none",
    # math_verify (symbolic equivalence), not exact_match: chat answers don't follow
    # the few-shot "Final Answer" format, so exact_match scores ~0 (lm-eval 0.4.13)
    "minerva_math500": "math_verify,none",
    # french_bench_gen is a tag, without a group aggregate. Preserve each task
    # instead of averaging answer accuracy and summarization scores together.
    "french_bench_fquadv2_genq": "rouge1,none",
    "french_bench_fquadv2_hasAns": "exact,none",
    "french_bench_multifquad": "exact,none",
    "french_bench_orangesum_abstract": "rouge1,none",
    "french_bench_trivia": "exact,none",
    "ruler": "4096,none",
}
TAGS = {"french_bench_gen": tuple(t for t in PRIMARY if t.startswith("french_bench_"))}
DEFAULT_TASKS = ("mmlu_pro", "gpqa_diamond_cot_zeroshot", "bbh_cot_zeroshot", "ifeval",
                 "minerva_math500", "french_bench_gen", "ruler")


def required_tasks(tasks=None) -> list:
    requested = DEFAULT_TASKS if tasks is None else tasks
    if isinstance(requested, str):
        requested = requested.split(",")
    if not requested or any(not isinstance(t, str) or not t.strip() for t in requested):
        raise ValueError("requested tasks must be a nonempty list of task names")
    expanded = []
    for name in requested:
        name = name.strip()
        if name not in PRIMARY and name not in TAGS:
            raise ValueError(f"unsupported requested task {name!r}; add its primary metric and filter")
        for task in TAGS.get(name, (name,)):
            if task not in expanded:
                expanded.append(task)
    return expanded


def scores(out_dir: str, tasks=None) -> dict:
    required = required_tasks(tasks)
    files = sorted(glob.glob(f"{out_dir}/**/results_*.json", recursive=True))
    if not files:
        raise ValueError(f"no lm-eval results under {out_dir}")
    with open(files[-1]) as f:
        report = json.load(f)
    if not isinstance(report, dict) or not isinstance(report.get("results"), dict):
        raise ValueError("lm-eval report must contain a results object")
    groups = report.get("groups", {})
    if not isinstance(groups, dict):
        raise ValueError("lm-eval groups must be an object")
    results = {**report["results"], **groups}
    out = {}
    for task in required:
        if task not in results:
            raise ValueError(f"missing requested task or group {task!r}")
        metric = PRIMARY[task]
        row = results[task]
        if not isinstance(row, dict) or metric not in row:
            raise ValueError(f"{task}: missing required metric/filter {metric!r}")
        value = row[metric]
        if (type(value) not in (int, float) or not math.isfinite(value)
                or not 0 <= value <= 1):
            raise ValueError(f"{task}: {metric} must be a finite score between 0 and 1")
        out[task] = round(100 * value, 2)
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("out_dir")
    p.add_argument("--tasks", help="comma-separated requested tasks/groups (default: pipeline task set)")
    a = p.parse_args()
    try:
        extracted = scores(a.out_dir, a.tasks)
    except (OSError, ValueError) as e:
        sys.exit(f"lm_eval_scores: {e}")
    print(json.dumps(extracted, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
