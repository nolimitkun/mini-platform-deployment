"""Structural checks on the Argo WorkflowTemplate (no cluster needed).

Catches the classes of bugs found during review: references to unknown tasks
or parameters, task outputs referenced inside non-DAG templates, gates that
can auto-approve, images referenced by tag instead of digest, and invalid
Kubernetes names from the prepare step.
"""
import ast
import importlib
import re
import subprocess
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
STATUS = re.compile(r"\.(Succeeded|Failed|Errored|Skipped|Omitted)")


def env_values(container):
    return {e["name"]: e.get("value") for e in container.get("env", [])}


def workflow_env_name(parameter):
    return "WF_" + parameter.upper().replace("-", "_")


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


def test_no_shared_hardcoded_endpoint():
    assert "http://model-hprd/" not in SRC and "http://model-hprd\"" not in SRC


def _run_prepare(repo, rev, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    params = {p["name"]: str(p.get("value", "")) for p in WF["spec"]["arguments"]["parameters"]}
    params.update({"hf-repo": repo, "hf-revision": rev, "vllm-version": "v0.31.0", "baseline-class": "s"})
    try:
        return importlib.import_module("prepare_inputs").identifiers(params)
    except ValueError as error:
        raise SystemExit(str(error)) from error


@pytest.mark.parametrize("repo", [
    "meta-llama/Llama-3.1-8B-Instruct",
    "mistralai/Mistral-Small-3.2-24B-Instruct-2506-with-an-unusually-long-suffix",
])
def test_prepare_slug_is_dns1123(monkeypatch, repo):
    out = _run_prepare(repo, "0e9e39f249a16976918f6564b8830bc894c89659", monkeypatch)
    slug = out["model-slug"]
    assert len(slug) <= 63
    assert re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", slug), slug
    assert out["model-id"].endswith("@0e9e39f249a16976918f6564b8830bc894c89659")
    key = re.sub(r"[^a-z0-9._-]", "--", repo.lower()) + "/0e9e39f249a16976918f6564b8830bc894c89659"
    assert out["weights-path"] == "models/" + key
    defaults = {p["name"]: p.get("value", "") for p in WF["spec"]["arguments"]["parameters"]}
    assert out["weights-uri"] == f"s3://{defaults['weights-bucket']}/" + key
    assert out["hprd-url"].endswith(f"/{defaults['hprd-namespace']}/{slug}")
    assert out["tune-url"].endswith(f"/{slug}-tune")


def test_prepare_rejects_branch_names(monkeypatch):
    with pytest.raises(SystemExit):
        _run_prepare("org/model", "main", monkeypatch)


def test_optional_inputs_checked_with_isfile():
    # Argo materialises a missing optional S3 input as an EMPTY DIRECTORY at the
    # artifact path, so os.path.exists() is True and open() fails (IsADirectoryError).
    optional = {a["path"] for t in TEMPLATES.values()
                for a in (t.get("inputs") or {}).get("artifacts", []) if a.get("optional")}
    for path in optional:
        assert f'os.path.exists("{path}")' not in SRC, path
        assert f"[ -e {path} ]" not in SRC, path


def test_tools_cluster_runs_no_gpu_pod():
    # GPUs live in the HPRD / prod clusters: tuning drives LLMInferenceServices there
    gpu = {n for n, t in TEMPLATES.items() if "nvidia.com/gpu" in yaml.dump(t) or "podSpecPatch" in t}
    assert not gpu, gpu
    assert "--backend llmisvc" in TEMPLATES["tune-vllm"]["container"]["args"][0]
    # the HPRD release holds GPUs outside the semaphore: only after tuning is done
    hprd = next(t for t in DAG if t["name"] == "deploy-hprd")
    assert deps(hprd) == {"tune-result"}
    assert TEMPLATES["tune-vllm"]["synchronization"]["semaphores"]


def test_one_renderer_for_trials_and_releases():
    kust = (ROOT / "kustomization.yaml").read_text()
    assert "scripts/render_llmisvc.py" in kust
    assert "render_llmisvc.py" in TEMPLATES["gitops-deploy"]["container"]["args"][0]
    for name in ("tune-vllm", "gitops-deploy"):
        container = TEMPLATES[name]["container"]
        args, env = container["args"][0], env_values(container)
        for prm in ("parallelism", "load-format", "compile-cache-pvc", "vllm-startup-timeout"):
            variable = workflow_env_name(prm)
            assert env[variable] == f"{{{{workflow.parameters.{prm}}}}}", (name, prm)
            assert '${' + variable + '}' in args, (name, prm)
    for t in DAG:
        if t["template"] == "gitops-deploy":
            params = {p["name"]: p["value"] for p in t["arguments"]["parameters"]}
            assert params["namespace"].startswith("{{workflow.parameters.") and params["gateway-ref"]


def test_no_in_cluster_service_urls():
    # HPRD / prod are other clusters: only gateway URLs
    assert "svc.cluster.local" not in SRC


def test_tune_results_only_come_from_the_cache_entry():
    by_name = {t["name"]: t for t in DAG}
    assert "tune-cache.outputs.parameters.hit" in by_name["tune"]["when"]
    assert by_name["tune-result"]["depends"] == "tune.Skipped || commit-tune-cache.Succeeded"
    assert by_name["commit-tune-cache"]["depends"] == "tune.Succeeded"
    # Only the cache commit reads the successful tune; skipped tune outputs are never resolved.
    consumers = {t["name"] for t in DAG if re.search(r"tasks\.tune\.outputs", yaml.dump(t))}
    assert consumers == {"commit-tune-cache"}
    written = {a["s3"]["key"].rsplit("/", 1)[1] for a in TEMPLATES["tune-vllm"]["outputs"]["artifacts"]}
    read = {a["s3"]["key"].rsplit("/", 1)[1] for a in TEMPLATES["tune-result"]["inputs"]["artifacts"]}
    assert read <= written
    for a in TEMPLATES["tune-vllm"]["outputs"]["artifacts"]:
        assert a["s3"]["key"].startswith("{{inputs.parameters.cache-prefix}}/"), a
    committed = {Path(a["path"]).name for a in TEMPLATES["commit-tune-cache"]["inputs"]["artifacts"]}
    assert read == committed == {"best_config.json", "trials.json", "reference.json"}
    commit_args = TEMPLATES["commit-tune-cache"]["container"]["args"]
    assert "commit" in commit_args and "--generation-prefix" in commit_args
    # The resolver verifies the committed manifest before declaring a hit.
    hit_check = TEMPLATES["tune-cache"]["container"]["args"][0]
    assert "from tune_cache import resolve" in hit_check and "prefix, hit = resolve(" in hit_check


def test_cache_key_covers_every_tune_input():
    # any workflow parameter the GPU pod reads must be in the cache key preimage,
    # except those that cannot change the result
    tune = yaml.dump(TEMPLATES["tune-vllm"])
    key = TEMPLATES["tune-cache"]["container"]["args"][0]
    key_env = env_values(TEMPLATES["tune-cache"]["container"])
    used = set(re.findall(r"workflow\.parameters\.([a-z0-9-]+)", tune))
    no_effect = {"vllm-startup-timeout",
                 "hf-repo",            # path only; the model-id (repo@revision) is in the key
                 # where the trial runs / is reached, not what is measured (serving-stack is)
                 "hprd-namespace", "hprd-gateway-url", "hprd-gateway-ref", "compile-cache-pvc",
                     # where the weights are streamed from, not which weights (model-id is)
                     "weights-s3-endpoint"}
    for prm in used - no_effect:
        assert key_env[workflow_env_name(prm)] == f"{{{{workflow.parameters.{prm}}}}}", prm
    assert 'key.startswith("WF_")' in key and 'key != "WF_TUNE_CACHE"' in key
    assert "json.dumps(inputs, sort_keys=True" in key
    assert key_env["OUT_MODEL_ID"] == "{{workflow.outputs.parameters.model-id}}"
    assert key_env["INPUT_RUNTIME_DIGEST"] == "{{inputs.parameters.runtime-digest}}"
    assert 'os.environ["OUT_MODEL_ID"]' in key and 'os.environ["INPUT_RUNTIME_DIGEST"]' in key
    sidecar = TEMPLATES["tune-vllm"]["sidecars"][0]
    assert key_env["LM_EVAL_IMAGE"] == sidecar["image"]
    assert 'os.environ["LM_EVAL_IMAGE"]' in key
    assert "tune_vllm.py" in key and "lm_eval_scores.py" in key and "render_llmisvc.py" in key
    assert "tuning-requirements.txt" in key


def test_reference_eval_matches_eval_intelligence():
    # served-vs-reference is only meaningful with the same image, tasks and client
    sidecar = TEMPLATES["tune-vllm"]["sidecars"][0]
    intel = TEMPLATES["eval-intelligence"]["container"]
    assert sidecar["image"] == intel["image"]
    for container in (sidecar, intel):
        for frag in ("--model local-chat-completions", "--apply_chat_template",
                     '--gen_kwargs "${OUT_EVAL_GEN_KWARGS}"', "--seed 42", "lm_eval_scores.py"):
            assert frag in container["args"][0], frag
        assert env_values(container)["WF_LM_EVAL_TASKS"] == "{{workflow.parameters.lm-eval-tasks}}"
        # same generation settings (thinking, token budget) on both sides
        assert env_values(container)["OUT_EVAL_GEN_KWARGS"] == "{{workflow.outputs.parameters.eval-gen-kwargs}}"
        assert re.search(r'lm_eval_scores\.py[^\n]*--tasks\s+"\$\{WF_LM_EVAL_TASKS\}"',
                         container["args"][0])
    assert "--reference-handoff /handoff" in TEMPLATES["tune-vllm"]["container"]["args"][0]


def test_startup_timeouts_are_parameters():
    # a hard-coded probe / wait kills a TB-class model in the middle of its load
    assert '--startup-timeout "${WF_VLLM_STARTUP_TIMEOUT}"' in \
        TEMPLATES["tune-vllm"]["container"]["args"][0]
    assert '--startup-timeout "${WF_VLLM_STARTUP_TIMEOUT}"' in \
        TEMPLATES["gitops-deploy"]["container"]["args"][0]
    for name in ("gitops-deploy", "gitops-rollback"):
        c = TEMPLATES[name]["container"]
        assert '--timeout "${WF_DEPLOY_TIMEOUT}"' in c["args"][0], name
        assert env_values(c)["WF_DEPLOY_TIMEOUT"] == "{{workflow.parameters.deploy-timeout}}"


def test_weights_published_by_rename_on_the_nas():
    for name in ("download-model", "publish-weights"):
        args = TEMPLATES[name]["container"]["args"][0]
        assert "/weights/${OUT_WEIGHTS_PATH}" in args, name
        assert env_values(TEMPLATES[name]["container"])["OUT_WEIGHTS_PATH"] == "{{workflow.outputs.parameters.weights-path}}"
        assert "aws " not in args and "s3://" not in args, name        # no copy to object storage
    pub = TEMPLATES["publish-weights"]["container"]["args"][0]
    assert 'mv -T "$SRC" "$DEST"' in pub and "chmod -R a-w" in pub
    assert pub.index("weights changed since the scan") < pub.index("mv -T")
    # an already-published revision is re-hashed, not downloaded again
    dl = TEMPLATES["download-model"]["container"]["args"][0]
    assert dl.index('if [ -f "$PUB/SHA256SUMS" ]') < dl.index("hf download")
    # serving clusters never see the read-write claim
    assert {"name": "weights", "persistentVolumeClaim": {"claimName": "{{workflow.parameters.weights-pvc-rw}}"}} \
        in WF["spec"]["volumes"]
    for name in ("scan-model", "compat-check", "tune-vllm"):
        mounts = [m for m in TEMPLATES[name]["container"]["volumeMounts"] if m["name"] == "weights"]
        assert mounts and mounts[0].get("readOnly") is True, name


def test_offline_steps_get_their_mirrors():
    # steps without egress=internet must not depend on public endpoints at run time
    env = lambda t: {e["name"] for e in TEMPLATES[t]["container"].get("env", [])}
    assert {"TRIVY_DB_REPOSITORY", "TRIVY_JAVA_DB_REPOSITORY"} <= env("scan-image")
    assert "HF_ENDPOINT" in env("eval-intelligence")
    sidecar = TEMPLATES["tune-vllm"]["sidecars"][0]
    assert "HF_ENDPOINT" in {e["name"] for e in sidecar["env"]}


GITOPS_FLAGS = {"--env", "--name", "--manifest", "--remove", "--if-exists", "--rollback",
                "--wait-healthy", "--timeout", "--transaction", "--catalog", "--served-model", "--out"}


def test_gitops_promote_calls_use_only_the_contract():
    # a stale flag makes argparse exit 2: the exit handler then never frees HPRD
    for name, t in TEMPLATES.items():
        args = (t.get("container") or {}).get("args", [""])[0]
        if "gitops-promote" not in args:
            continue
        call = args[args.index("gitops-promote"):]
        flags = set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", call))
        assert flags <= GITOPS_FLAGS, (name, flags - GITOPS_FLAGS)


def test_serving_probe_gates_the_page_and_runs_before_the_bench():
    by_name = {t["name"]: t for t in DAG}
    assert deps(by_name["probe-serving"]) == {"deploy-hprd"}
    assert "probe-serving" in deps(by_name["bench-perf"]) and "probe-serving" in deps(by_name["publish-model-page"])
    pub = (ROOT / "scripts" / "publish_model_page.py").read_text()
    assert '"probe-serving"' in pub.split("REQUIRED")[1].split("]")[0]
    probe = TEMPLATES["probe-serving"]["container"]["args"][0]
    assert '--base-url "${OUT_HPRD_URL}"' in probe   # through the gateway, like users
    assert env_values(TEMPLATES["probe-serving"]["container"])["OUT_HPRD_URL"] == "{{workflow.outputs.parameters.hprd-url}}"
    # the drop only shows under load: the probe must bring the production load itself
    assert '--total-concurrency "${WF_TUNE_MAX_CONCURRENCY}"' in probe   # AT production load
    assert "--load-prompts /data/prompts.jsonl" in probe


def test_internet_egress_is_limited_to_the_fetch_steps():
    online = {n for n, t in TEMPLATES.items()
              if (t.get("metadata") or {}).get("labels", {}).get("egress") == "internet"}
    assert online == {"download-model", "sync-runtime", "recipe-reference", "upstream-reference"}
    # the vLLM recipes / CI fetches are anonymous: no secret in those pods
    for n in ("recipe-reference", "upstream-reference"):
        assert "secretKeyRef" not in yaml.dump(TEMPLATES[n]), n


def test_upstream_comparison_is_informational_and_upstream_shaped():
    by_name = {t["name"]: t for t in DAG}
    # never blocks the run: each failure is handled by a dependent accepting it
    # (Argo then does not fail the DAG; continueOn cannot be combined with depends)
    handled = " ".join(t.get("depends", "") for t in DAG)
    for n in ("upstream-reference", "eval-upstream", "bench-upstream"):
        assert f"{n}.Failed" in handled and f"{n}.Errored" in handled, n
    pub = (ROOT / "scripts" / "publish_model_page.py").read_text()
    assert "upstream-reference" not in pub.split("REQUIRED")[1].split("]")[0]
    # perf measured alone, after the formal bench; page waits for it whatever happened
    assert "bench-perf" in deps(by_name["bench-upstream"])
    assert "eval-upstream" in deps(by_name["bench-perf"])
    assert "bench-upstream" in deps(by_name["publish-model-page"])
    assert "bench-upstream.Omitted" in by_name["publish-model-page"]["depends"]
    # upstream's lm-eval setup (perf-eval lib/run_lm_eval.sh), not eval-intelligence's
    ev = TEMPLATES["eval-upstream"]["container"]["args"][0]
    assert "--model local-completions" in ev and "/v1/completions" in ev and "--num_fewshot 5" in ev
    assert "--apply_chat_template" not in ev and "--tasks gsm8k" in ev
    # results travel by S3 key of this run: skipped steps leave nothing to resolve
    inputs = {a["name"]: a for a in TEMPLATES["publish-model-page"]["inputs"]["artifacts"]}
    for n in ("upstream-reference", "upstream-accuracy", "upstream-perf"):
        assert inputs[n]["optional"] and inputs[n]["s3"]["key"].startswith("{{workflow.name}}/upstream/")


def test_recipe_seeds_tuning_and_reaches_gate_1():
    by_name = {t["name"]: t for t in DAG}
    assert deps(by_name["recipe-reference"]) == {"prepare"}
    assert "recipe-reference" in deps(by_name["notify-gate-security"])
    msg = by_name["notify-gate-security"]["arguments"]["parameters"][0]["value"]
    assert "{{tasks.recipe-reference.outputs.parameters.summary}}" in msg
    seed = "{{tasks.recipe-reference.outputs.parameters.seed}}"
    for n in ("tune-cache", "tune"):
        assert {"name": "recipe-seed", "value": seed} in by_name[n]["arguments"]["parameters"], n
    # what is tried changes the result: the seed is part of the cache key
    cache = TEMPLATES["tune-cache"]["container"]
    assert '"recipe-seed": json.loads(os.environ["INPUT_RECIPE_SEED"])' in cache["args"][0]
    assert env_values(cache)["INPUT_RECIPE_SEED"] == "{{inputs.parameters.recipe-seed}}"
    tuner = TEMPLATES["tune-vllm"]["container"]
    assert '--recipe-seed "${INPUT_RECIPE_SEED}"' in tuner["args"][0]
    assert env_values(tuner)["INPUT_RECIPE_SEED"] == "{{inputs.parameters.recipe-seed}}"
    # recipe flags outside the search space are never applied: the deploy renders best_config only
    assert "recipe" not in yaml.dump(TEMPLATES["gitops-deploy"])


def test_notify_never_splices_the_message_into_the_shell():
    # messages carry external text (vLLM recipe summary): env var + JSON escaping only
    c = TEMPLATES["notify"]["container"]
    assert "inputs.parameters.message" not in c["args"][0]
    assert {"name": "MESSAGE", "value": "{{inputs.parameters.message}}"} in c["env"]


def executable_bodies():
    """The actual source interpreters receive, excluding ordinary data arguments."""
    for name, template in TEMPLATES.items():
        script = template.get("script")
        if script:
            command = script.get("command", [])
            language = "python" if command and Path(command[0]).name.startswith("python") else "shell"
            yield name, language, script["source"]
        containers = ([template["container"]] if "container" in template else [])
        containers += template.get("sidecars", []) + template.get("initContainers", [])
        for container in containers:
            command = container.get("command", [])
            if "-c" not in command:
                continue
            name_with_container = name + "/" + container.get("name", "main")
            language = "python" if Path(command[0]).name.startswith("python") else "shell"
            yield name_with_container, language, container["args"][0]


def embedded_python(shell):
    lines = shell.splitlines()
    for i, line in enumerate(lines):
        marker = re.search(r"\bpython3?\s+-\s+<<\s*['\"]?([A-Za-z_][A-Za-z_0-9]*)['\"]?\s*$", line)
        if marker:
            end = next(j for j in range(i + 1, len(lines)) if lines[j] == marker[1])
            yield i + 1, "\n".join(lines[i + 1:end])


def test_interpreter_sources_compile_without_template_substitution():
    for name, language, source in executable_bodies():
        if language == "python":
            compile(ast.parse(source, filename=name), name, "exec")
        else:
            result = subprocess.run(["sh", "-n"], input=source, text=True, capture_output=True)
            assert result.returncode == 0, (name, result.stderr)
            for line, python in embedded_python(source):
                filename = f"{name}:heredoc:{line}"
                compile(ast.parse(python, filename=filename), filename, "exec")


def test_parameters_are_data_and_never_interpolated_into_executable_source():
    for name, _, source in executable_bodies():
        assert not re.search(r"\{\{\s*(?:workflow|inputs)\.", source), name
    # Prepare receives each declared workflow argument through an environment value.
    env = env_values(TEMPLATES["prepare"]["script"])
    for parameter in WF["spec"]["arguments"]["parameters"]:
        name = parameter["name"]
        assert env[workflow_env_name(name)] == f"{{{{workflow.parameters.{name}}}}}"


def test_production_deploy_and_smoke_failures_share_transactional_rollback():
    by_name = {t["name"]: t for t in DAG}
    rollback = by_name["rollback-prod"]
    assert rollback["depends"] == (
        "deploy-prod.Failed || deploy-prod.Errored || smoke-test-prod.Failed || smoke-test-prod.Errored")
    assert {"name": "env", "value": "prod"} in rollback["arguments"]["parameters"]
    for name in ("gitops-deploy", "gitops-rollback"):
        container = TEMPLATES[name]["container"]
        assert env_values(container)["RUN_NAME"] == "{{workflow.name}}"
        assert '--transaction "${RUN_NAME}"' in container["args"][0]
    assert "--rollback" in TEMPLATES["gitops-rollback"]["container"]["args"][0]


def test_catalog_promotion_follows_a_smoke_tested_prod_release_only_when_asked():
    by_name = {t["name"]: t for t in DAG}
    task = by_name["promote-catalog"]
    assert deps(task) == {"mark-prod"}            # after the smoke test passed, never on rollback
    assert task["when"] == "'{{workflow.parameters.catalog-name}}' != ''"
    container = TEMPLATES["gitops-catalog"]["container"]
    env = env_values(container)
    assert env["WF_CATALOG_NAME"] == "{{workflow.parameters.catalog-name}}"
    assert env["OUT_MODEL_ID"] == "{{workflow.outputs.parameters.model-id}}"
    args = container["args"][0]
    assert "--env prod" in args and '--transaction "${RUN_NAME}"' in args
    out = TEMPLATES["gitops-catalog"]["outputs"]["parameters"][0]
    assert out["globalName"] == "catalog-change"


def test_generation_settings_reach_every_model_call_and_the_baseline_key():
    intel = TEMPLATES["eval-intelligence"]["container"]["args"][0]
    # the domain eval sends them to the model under test, not to the judge
    assert 'chat(MODEL_URL, MODEL, [{"role": "user", "content": user}], MODEL_GEN)' in intel
    assert "JUDGE_GEN)" in intel and 'MODEL_GEN = {"max_tokens": 1024, **GEN}' in intel
    assert '--generation "${OUT_EVAL_GEN_KWARGS}"' in intel
    # the cached reference scores were measured with them: keyed, unless default
    key = TEMPLATES["tune-cache"]["script"]["source"] if "script" in TEMPLATES["tune-cache"] \
        else TEMPLATES["tune-cache"]["container"]["args"][0]
    assert 'inputs["eval-gen-kwargs"]' in key and '!= {"temperature": 0}' in key


def test_one_gpu_handover_borrows_after_the_security_gate_and_always_gives_back():
    params = {p["name"]: p.get("value") for p in WF["spec"]["arguments"]["parameters"]}
    assert params["free-gpu"] == "false"                     # production: nothing borrowed
    free = next(t for t in DAG if t["name"] == "free-gpu")
    assert deps(free) == {"gate-security"} and "free-gpu" in free["when"]
    # the first GPU step waits for it (a skipped free-gpu still lets it run)
    assert next(t for t in DAG if t["name"] == "tune-cache")["depends"] == "free-gpu"
    exit_steps = [s for group in TEMPLATES["exit-handler"]["steps"] for s in group]
    restore = next(s for s in exit_steps if s["name"] == "restore-gpu")
    assert "free-gpu" in restore["when"] and "workflow.status" not in restore["when"]
    # in the first group: a later group is skipped when a step before it fails
    assert restore in TEMPLATES["exit-handler"]["steps"][0]
    c = TEMPLATES["gpu-handover"]["container"]
    assert "gpu_handover.py" in c["args"][0]
    assert {"WF_PROD_NAMESPACE", "RUN_NAME", "OUT_MODEL_SLUG"} <= set(env_values(c))


def test_every_parameter_says_what_it_is():
    """The project registry's request form shows these descriptions next to each parameter."""
    for p in WF["spec"]["arguments"]["parameters"]:
        assert p.get("description", "").strip(), p["name"]
        assert "{{" not in p["description"], p["name"]          # Argo would try to substitute it
