"""Fail-closed score extraction for lm-eval task, group and tag outputs."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("lm_eval_scores", ROOT / "scripts" / "lm_eval_scores.py")
lm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lm)


def report(tmp_path, results, groups=None):
    doc = {"results": results}
    if groups is not None:
        doc["groups"] = groups
    (tmp_path / "results_2026-10-13.json").write_text(json.dumps(doc))
    return str(tmp_path)


def test_exact_filter_ignores_other_extraction_methods(tmp_path):
    path = report(tmp_path, {"gpqa_diamond_cot_zeroshot": {
        "exact_match,strict-match": 0.02, "exact_match,flexible-extract": 0.71}})
    assert lm.scores(path, "gpqa_diamond_cot_zeroshot") == {"gpqa_diamond_cot_zeroshot": 71.0}


def test_default_tasks_read_group_aggregates_and_expand_french_tag(tmp_path):
    groups = {name: {lm.PRIMARY[name]: 0.6} for name in ("mmlu_pro", "bbh_cot_zeroshot", "ruler")}
    results = {name: {metric: 0.7} for name, metric in lm.PRIMARY.items() if name not in groups}
    path = report(tmp_path, results, groups)
    extracted = lm.scores(path)
    assert set(extracted) == set(lm.PRIMARY)
    assert extracted["bbh_cot_zeroshot"] == 60.0
    assert extracted["ruler"] == 60.0
    assert all(extracted[name] == 70.0 for name in lm.TAGS["french_bench_gen"])


def test_group_scores_in_older_results_layout_are_supported(tmp_path):
    path = report(tmp_path, {"bbh_cot_zeroshot": {"exact_match,flexible-extract": 0.65}})
    assert lm.scores(path, "bbh_cot_zeroshot") == {"bbh_cot_zeroshot": 65.0}


@pytest.mark.parametrize("tasks", ["", [], "unknown_task", "ifeval,", ["ifeval", None]])
def test_invalid_requested_tasks_fail(tmp_path, tasks):
    path = report(tmp_path, {"ifeval": {"prompt_level_strict_acc,none": 0.7}})
    with pytest.raises(ValueError, match="requested task"):
        lm.scores(path, tasks)


def test_missing_requested_task_and_missing_tag_member_fail(tmp_path):
    path = report(tmp_path, {"ifeval": {"prompt_level_strict_acc,none": 0.7}})
    with pytest.raises(ValueError, match="missing requested task"):
        lm.scores(path, "ifeval,minerva_math500")
    with pytest.raises(ValueError, match="missing requested task"):
        lm.scores(path, "french_bench_gen")


def test_missing_exact_metric_or_filter_fails(tmp_path):
    path = report(tmp_path, {"gpqa_diamond_cot_zeroshot": {"exact_match,strict-match": 0.7}})
    with pytest.raises(ValueError, match="metric/filter"):
        lm.scores(path, "gpqa_diamond_cot_zeroshot")


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -0.1, 1.1, True, "0.7", None])
def test_invalid_primary_scores_fail(tmp_path, value):
    path = report(tmp_path, {"ifeval": {"prompt_level_strict_acc,none": value}})
    with pytest.raises(ValueError, match="finite score"):
        lm.scores(path, "ifeval")


def test_no_report_or_empty_report_fails(tmp_path):
    with pytest.raises(ValueError, match="no lm-eval results"):
        lm.scores(str(tmp_path), "ifeval")
    path = report(tmp_path, {})
    with pytest.raises(ValueError, match="missing requested task"):
        lm.scores(path, "ifeval")


def test_cli_accepts_requested_tasks_and_emits_only_valid_scores(tmp_path, monkeypatch, capsys):
    path = report(tmp_path, {"ifeval": {"prompt_level_strict_acc,none": 0.7}})
    monkeypatch.setattr("sys.argv", ["lm_eval_scores", path, "--tasks", "ifeval"])
    lm.main()
    assert json.loads(capsys.readouterr().out) == {"ifeval": 70.0}
