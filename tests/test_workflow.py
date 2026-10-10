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
STATUS = re.compile(r"\.(Succeeded|Failed|Errored|Skipped|Omitted)")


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
    path = "models/" + re.sub(r"[^a-z0-9._-]", "--", repo.lower()) + "/0e9e39f249a16976918f6564b8830bc894c89659"
    assert out["weights-path"] == path
    assert out["weights-uri"] == "pvc://{{workflow.parameters.serving-weights-pvc}}/" + path
    assert out["hprd-url"].endswith(f"/{{{{workflow.parameters.hprd-namespace}}}}/{slug}")
    assert out["tune-url"].endswith(f"/{slug}-tune")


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
        args = TEMPLATES[name]["container"]["args"][0]
        for prm in ("parallelism", "load-format", "compile-cache-pvc", "vllm-startup-timeout"):
            assert f"{{{{workflow.parameters.{prm}}}}}" in args, (name, prm)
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
    assert by_name["tune-result"]["depends"] == "tune"       # Succeeded or Skipped
    # nobody reads the (possibly skipped) tune task directly
    assert not re.search(r"tasks\.tune\.outputs", yaml.dump(DAG))
    written = {a["s3"]["key"].rsplit("/", 1)[1] for a in TEMPLATES["tune-vllm"]["outputs"]["artifacts"]}
    read = {a["s3"]["key"].rsplit("/", 1)[1] for a in TEMPLATES["tune-result"]["inputs"]["artifacts"]}
    assert read <= written
    for a in TEMPLATES["tune-vllm"]["outputs"]["artifacts"]:
        assert a["s3"]["key"].startswith("{{inputs.parameters.cache-prefix}}/"), a
    # a hit needs every file tune-result reads
    hit_check = TEMPLATES["tune-cache"]["container"]["args"][0]
    for f in read:
        assert f'$URL/{f}' in hit_check, f


def test_cache_key_covers_every_tune_input():
    # any workflow parameter the GPU pod reads must be in the cache key preimage,
    # except those that cannot change the result
    tune = yaml.dump(TEMPLATES["tune-vllm"])
    key = TEMPLATES["tune-cache"]["container"]["args"][0]
    used = set(re.findall(r"workflow\.parameters\.([a-z0-9-]+)", tune))
    no_effect = {"vllm-startup-timeout",
                 "hf-repo",            # path only; the model-id (repo@revision) is in the key
                 # where the trial runs / is reached, not what is measured (serving-stack is)
                 "hprd-namespace", "hprd-gateway-url", "hprd-gateway-ref", "compile-cache-pvc"}
    for prm in used - no_effect:
        assert f"{{{{workflow.parameters.{prm}}}}}" in key or f"'{{{{workflow.parameters.{prm}}}}}'" in key, prm
    assert "{{workflow.outputs.parameters.model-id}}" in key
    assert "{{inputs.parameters.runtime-digest}}" in key
    sidecar = TEMPLATES["tune-vllm"]["sidecars"][0]
    assert f"lm-eval-image={sidecar['image']}" in key
    assert "tune_vllm.py" in key and "lm_eval_scores.py" in key and "render_llmisvc.py" in key


def test_reference_eval_matches_eval_intelligence():
    # served-vs-reference is only meaningful with the same image, tasks and client
    sidecar = TEMPLATES["tune-vllm"]["sidecars"][0]
    intel = TEMPLATES["eval-intelligence"]["container"]
    assert sidecar["image"] == intel["image"]
    for frag in ("--model local-chat-completions", "--apply_chat_template",
                 "--gen_kwargs temperature=0", "--seed 42",
                 "{{workflow.parameters.lm-eval-tasks}}", "lm_eval_scores.py"):
        assert frag in sidecar["args"][0], frag
    assert "--reference-handoff /handoff" in TEMPLATES["tune-vllm"]["container"]["args"][0]


def test_startup_timeouts_are_parameters():
    # a hard-coded probe / wait kills a TB-class model in the middle of its load
    assert "--startup-timeout {{workflow.parameters.vllm-startup-timeout}}" in \
        TEMPLATES["tune-vllm"]["container"]["args"][0]
    assert "--startup-timeout {{workflow.parameters.vllm-startup-timeout}}" in \
        TEMPLATES["gitops-deploy"]["container"]["args"][0]
    for name in ("gitops-deploy", "gitops-rollback"):
        assert "--timeout {{workflow.parameters.deploy-timeout}}" in TEMPLATES[name]["container"]["args"][0], name


def test_weights_published_by_rename_on_the_nas():
    for name in ("download-model", "publish-weights"):
        args = TEMPLATES[name]["container"]["args"][0]
        assert "/weights/{{workflow.outputs.parameters.weights-path}}" in args, name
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
                "--wait-healthy", "--timeout"}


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
    assert "{{workflow.outputs.parameters.hprd-url}}" in probe   # through the gateway, like users
    # the drop only shows under load: the probe must bring the production load itself
    assert "--total-concurrency {{workflow.parameters.tune-max-concurrency}}" in probe   # AT production load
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
    assert "recipe-seed-sha256=" in TEMPLATES["tune-cache"]["container"]["args"][0]
    assert "--recipe-seed '{{inputs.parameters.recipe-seed}}'" in TEMPLATES["tune-vllm"]["container"]["args"][0]
    # recipe flags outside the search space are never applied: the deploy renders best_config only
    assert "recipe" not in yaml.dump(TEMPLATES["gitops-deploy"])


def test_notify_never_splices_the_message_into_the_shell():
    # messages carry external text (vLLM recipe summary): env var + JSON escaping only
    c = TEMPLATES["notify"]["container"]
    assert "inputs.parameters.message" not in c["args"][0]
    assert {"name": "MESSAGE", "value": "{{inputs.parameters.message}}"} in c["env"]
