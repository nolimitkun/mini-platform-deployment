"""Promotion requires complete security, intelligence and domain evidence."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import evaluation_gates as gates


def report(tmp_path, omitted=(), **counts):
    path = tmp_path / "garak.report.jsonl"
    rows = [{"entry_type": "eval", "probe": family + ".Example", "passed": 10,
             "total_evaluated": 10, **counts}
            for families, _ in gates.CATEGORIES.values() for family in families if family not in omitted]
    path.write_text("\n".join(json.dumps(r) for r in rows))
    return path


def test_complete_security_evidence_passes(tmp_path):
    summary = gates.security_summary(report(tmp_path), {}, "model")
    assert summary["verdict"] == "pass_no_baseline"
    assert set(summary["asr"]) == set(gates.CATEGORIES)


@pytest.mark.parametrize("missing", [("dan",), ("encoding",), tuple(
    p for families, _ in gates.CATEGORIES.values() for p in families)])
def test_missing_security_evaluations_fail(tmp_path, missing):
    summary = gates.security_summary(report(tmp_path, omitted=missing), {}, "model")
    assert summary["verdict"] == "fail"
    assert any("missing security" in f for f in summary["findings"])


@pytest.mark.parametrize("counts", [{"passed": 11}, {"total_evaluated": 0},
                                     {"passed": True}, {"total_evaluated": -1}])
def test_invalid_security_counts_fail(tmp_path, counts):
    summary = gates.security_summary(report(tmp_path, **counts), {}, "model")
    assert summary["verdict"] == "fail"


def test_security_regression_and_absolute_cap_fail(tmp_path):
    base = {"garak_version": "0.17.0", "asr_method": "probe_macro_avg",
            "asr": {c: 0.0 for c in gates.CATEGORIES}, "model_id": "old"}
    summary = gates.security_summary(report(tmp_path, passed=6), base, "model")
    assert summary["verdict"] == "fail"
    assert any("above cap" in f for f in summary["findings"])
    assert any("vs baseline" in f for f in summary["findings"])


@pytest.mark.parametrize("value", ['{"score":NaN}', '{"score":Infinity}', '{"score":-1}',
                                   '{"score":11}', '{"score":true}', "no JSON", None])
def test_invalid_judge_output_is_not_a_score(value):
    assert gates.parse_judge_score(value) is None


@pytest.mark.parametrize("value,score", [
    ('{"score": 6, "reason": "la formulation "24 heures sur 24" est moins précise"}', 6),
    (r"""{"score": 8, "reason": "mentionne \'titres d\\\'assurance-vie\'"}""", 8),
    ('```json\n{"score": 7.5, "reason": "broken "quote"}\n```', 7.5),
])
def test_judge_score_survives_broken_reason_json(value, score):
    # seen from the 7B judge: the score is first and fine, the reason breaks the JSON
    assert gates.parse_judge_score(value) == score


@pytest.mark.parametrize("value", ['{"score": 11, "reason": "x"y"}', '{"score": NaN, "reason": "x"y"}',
                                   '{"reason": "x"y", "score": 5}', '{"score": "5" "x"}'])
def test_broken_json_without_a_valid_leading_score_is_not_a_score(value):
    assert gates.parse_judge_score(value) is None


def test_judge_accepts_valid_fenced_json():
    assert gates.parse_judge_score('```json\n{"score": 8, "reason": "ok"}\n```') == 8


def test_huge_numeric_evidence_is_invalid():
    assert gates.finite(10 ** 400, 0, 100) is False


def test_malformed_security_evidence_is_rejected(tmp_path):
    path = tmp_path / "garak.report.jsonl"
    path.write_text("[]\n")
    with pytest.raises(ValueError, match="must be objects"):
        gates.security_summary(path, {}, "model")


def intelligence(**overrides):
    args = {"scores": {"ifeval": 80}, "reference": {"ifeval": 80},
            "rows": [{"category": "finance", "score": 8}], "base": {},
            "versions": {"lm_eval": "0.4.13", "tasks": "ifeval", "domain_set": "v1", "judge": "v1"},
            "n_samples": {}, "card": {}, "retries": [], "model_id": "model"}
    return gates.intelligence_summary(**(args | overrides))


def test_complete_intelligence_evidence_passes():
    assert intelligence()["verdict"] == "pass_no_baseline"


@pytest.mark.parametrize("overrides", [{"scores": {}}, {"reference": {}}, {"rows": []},
    {"rows": [{"category": "finance", "score": None}] * 10},
    {"scores": {"ifeval": float("nan")}}, {"reference": {"ifeval": float("inf")}},
    {"rows": [{"score": 11}]}, {"rows": [{"score": True}]},
    {"scores": {"minerva_math500": 80}, "reference": {"minerva_math500": 80}},
])
def test_missing_or_invalid_intelligence_evidence_fails(overrides):
    summary = intelligence(**overrides)
    assert summary["verdict"] == "fail" and summary["failures"]


def test_missing_category_fails_even_if_global_judge_failure_rate_is_small():
    rows = [{"category": "finance", "score": 8}] * 99 + [{"category": "rare", "score": None}]
    assert intelligence(rows=rows)["verdict"] == "fail"


@pytest.mark.parametrize("overrides", [{"tol": float("nan")}, {"dmax": float("inf")},
    {"gmax": -1}, {"scores": []}, {"base": []}, {"rows": {}},
    {"rows": [[]]}, {"n_samples": {"ifeval": []}},
    {"base": {"versions": []}},
    {"rows": [{"category": float("nan"), "score": 8}]},
    {"rows": [{"category": "", "score": 8}]}])
def test_invalid_gate_configuration_and_artifact_shapes_are_rejected(overrides):
    with pytest.raises(ValueError):
        intelligence(**overrides)


def test_deployment_and_domain_regressions_fail():
    summary = intelligence(scores={"ifeval": 40}, base={
        "versions": {"lm_eval": "0.4.13", "tasks": "ifeval", "domain_set": "v1", "judge": "v1"},
        "domain": {"finance": 100}})
    assert summary["verdict"] == "fail"
    assert any("deployment_suspect" in f for f in summary["failures"])
    assert any("domain regression" in f for f in summary["failures"])


def test_baselines_count_only_under_the_same_generation_settings():
    versions = {"lm_eval": "0.4.13", "tasks": "ifeval", "domain_set": "v1", "judge": "v1"}
    base = {"model_id": "prev", "scores": {"ifeval": 80}, "domain": {"finance": 80}, "versions": dict(versions)}
    # a baseline recorded before the settings were: the defaults, still comparable
    assert intelligence(base=base)["verdict"] == "pass"
    thinking = {"temperature": 0, "max_tokens": 16384, "chat_template_kwargs": {"enable_thinking": True}}
    summary = intelligence(base=base, versions={**versions, "generation": thinking})
    assert summary["verdict"] == "pass_no_baseline"
    assert any("generation settings" in w for w in summary["warnings"])
    same = {**base, "versions": {**versions, "generation": thinking}}
    assert intelligence(base=same, versions={**versions, "generation": thinking})["verdict"] == "pass"


def test_empty_answers_are_counted_and_reported(tmp_path):
    f = tmp_path / "samples_minerva_math500_2026-11-13T12-24-39.123456.jsonl"
    f.write_text("\n".join(json.dumps({"resps": [[a]]}) for a in ["", "  ", "x = 2", ""]) + "\n")
    counts = gates.empty_answers([f])
    assert counts == {"minerva_math500": [3, 4]}
    warnings = intelligence(empty=counts)["warnings"]
    assert any("minerva_math500: 3/4 answers empty" in w and "eval-max-tokens" in w for w in warnings)
    assert not any("answers empty" in w for w in intelligence(empty={"ifeval": [0, 5]})["warnings"])
