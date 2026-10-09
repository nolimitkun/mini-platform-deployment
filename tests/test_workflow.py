"""Structural checks on the Argo WorkflowTemplate (no cluster needed).

Catches the classes of bugs found during review: references to unknown tasks
or parameters, task outputs referenced inside non-DAG templates, gates that
can auto-approve, images referenced by tag instead of digest, and invalid
Kubernetes names from the prepare step.
"""
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WF_PATH = ROOT / "argo" / "model-onboarding-workflow.yaml"
SRC = WF_PATH.read_text()
WF = yaml.safe_load(SRC)
TEMPLATES = {t["name"]: t for t in WF["spec"]["templates"]}
DAG = TEMPLATES["main"]["dag"]["tasks"]
TASKS = {t["name"] for t in DAG}
STATUS = re.compile(r"\.(Succeeded|Failed|Errored)")


def deps(task):
    return set(re.findall(r"[a-z][a-z0-9-]+", STATUS.sub("", task.get("depends", ""))))


def test_tasks_use_existing_templates():
    for t in DAG:
        assert t["template"] in TEMPLATES, t["name"]


def test_depends_and_task_refs_point_to_known_tasks():
    for t in DAG:
        assert deps(t) <= TASKS, (t["name"], deps(t) - TASKS)
        refs = set(re.findall(r"tasks\.([a-z0-9-]+)\.", yaml.dump(t)))
        assert refs <= TASKS, (t["name"], refs - TASKS)


def test_no_mixing_dependencies_and_depends():
    assert not any("dependencies" in t for t in DAG)


def test_task_outputs_only_referenced_in_the_dag():
    for name, t in TEMPLATES.items():
        if name != "main":
            assert "{{tasks." not in yaml.dump(t), name


def test_parameters_are_declared():
    declared = {p["name"] for p in WF["spec"]["arguments"]["parameters"]}
    used = set(re.findall(r"workflow\.parameters\.([a-z0-9-]+)", SRC))
    assert used <= declared, used - declared

    globals_ = {o.get("globalName") for o in TEMPLATES["prepare"]["outputs"]["parameters"]}
    used_globals = set(re.findall(r"workflow\.outputs\.parameters\.([a-z0-9-]+)", SRC))
    assert used_globals <= globals_, used_globals - globals_


def test_everything_runs_after_prepare():
    graph = {t["name"]: deps(t) for t in DAG}

    def ancestors(n, seen=None):
        seen = set() if seen is None else seen
        for d in graph[n]:
            if d not in seen:
                seen.add(d)
                ancestors(d, seen)
        return seen

    for n in TASKS - {"prepare"}:
        assert "prepare" in ancestors(n), n


def test_gates_never_auto_approve():
    gate = TEMPLATES["human-gate"]
    assert "duration" not in yaml.dump(gate), "a suspend duration auto-resumes = auto-approves"
    steps = [s["template"] for group in gate["steps"] for s in group]
    assert steps == ["gate-wait", "gate-check"]
    assert "approved" in TEMPLATES["gate-check"]["container"]["args"][0]
    assert WF["spec"].get("activeDeadlineSeconds"), "waiting forever must end in failure"


def test_perf_bench_runs_after_quality_evals():
    bench = next(t for t in DAG if t["name"] == "bench-perf")
    assert {"eval-security", "eval-intelligence"} <= deps(bench)


def test_runtime_image_never_referenced_by_tag():
    outside_sync = {k: v for k, v in TEMPLATES.items() if k != "sync-runtime"}
    assert "vllm-openai:{{" not in yaml.dump(outside_sync)


def test_deployments_use_durable_weights_and_digest():
    for t in DAG:
        if t["template"] == "gitops-deploy":
            params = {p["name"]: p["value"] for p in t["arguments"]["parameters"]}
            assert "publish-weights" in params["weights-uri"]
            assert "sync-runtime.outputs.parameters.image" in params["runtime-image"]


def test_resource_quantities_are_literal():
    # "{{...}}" in a resources block fails Quantity parsing (argo lint / admission);
    # parameterised GPU counts must go through podSpecPatch.
    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "resources":
                    assert "{{" not in yaml.dump(v), v
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(WF["spec"]["templates"])
    for name in ("tune-vllm", "eval-reference"):
        assert "nvidia.com/gpu" in TEMPLATES[name]["podSpecPatch"], name


def test_no_shared_hardcoded_endpoint():
    assert "http://model-hprd/" not in SRC and "http://model-hprd\"" not in SRC


def _run_prepare(tmp_path, repo, rev):
    src = TEMPLATES["prepare"]["script"]["source"]
    src = (src.replace("{{workflow.parameters.hf-repo}}", repo)
              .replace("{{workflow.parameters.hf-revision}}", rev)
              .replace("/tmp/", f"{tmp_path}/"))
    exec(src, {})
    return {f.name: f.read_text() for f in tmp_path.iterdir()}


@pytest.mark.parametrize("repo", [
    "meta-llama/Llama-3.1-8B-Instruct",
    "mistralai/Mistral-Small-3.2-24B-Instruct-2506-with-an-unusually-long-suffix",
])
def test_prepare_slug_is_dns1123(tmp_path, repo):
    out = _run_prepare(tmp_path, repo, "0e9e39f249a16976918f6564b8830bc894c89659")
    slug = out["model-slug"]
    assert len(slug) <= 63
    assert re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", slug), slug
    assert out["model-id"].endswith("@0e9e39f249a16976918f6564b8830bc894c89659")


def test_prepare_rejects_branch_names(tmp_path):
    with pytest.raises(SystemExit):
        _run_prepare(tmp_path, "org/model", "main")


def test_optional_inputs_checked_with_isfile():
    # Argo materialises a missing optional S3 input as an EMPTY DIRECTORY at the
    # artifact path, so os.path.exists() is True and open() fails (IsADirectoryError).
    optional = {a["path"] for t in TEMPLATES.values()
                for a in (t.get("inputs") or {}).get("artifacts", []) if a.get("optional")}
    for path in optional:
        assert f'os.path.exists("{path}")' not in SRC, path
        assert f"[ -e {path} ]" not in SRC, path


def test_hprd_waits_for_reference_eval():
    # HPRD holds a GPU outside the semaphore: starting it before eval-reference can deadlock
    hprd = next(t for t in DAG if t["name"] == "deploy-hprd")
    assert {"tune", "eval-reference"} <= deps(hprd)


def test_offline_steps_get_their_mirrors():
    # steps without egress=internet must not depend on public endpoints at run time
    env = lambda t: {e["name"] for e in TEMPLATES[t]["container"].get("env", [])}
    assert {"TRIVY_DB_REPOSITORY", "TRIVY_JAVA_DB_REPOSITORY"} <= env("scan-image")
    assert "HF_ENDPOINT" in env("eval-intelligence") and "HF_ENDPOINT" in env("eval-reference")
