"""Retry and rollback behavior of the local GitOps promotion stand-in."""
import importlib.machinery
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
loader = importlib.machinery.SourceFileLoader("gitops_promote", str(ROOT / "local/gitops-promote/gitops-promote"))
spec = importlib.util.spec_from_loader(loader.name, loader)
gp = importlib.util.module_from_spec(spec)
loader.exec_module(gp)


def release(image, replicas=1, annotations=None):
    return {"apiVersion": "serving.kserve.io/v1alpha2", "kind": "LLMInferenceService",
            "metadata": {"name": "model", "namespace": "model-prod", "annotations": annotations or {}},
            "spec": {"replicas": replicas, "template": {"containers": [{"image": "registry/vllm@sha256:" + image * 64}]}}}


class FakeKube:
    def __init__(self, current=None, snapshot=None):
        self.current, self.snapshot = current, snapshot
        self.calls, self.errors = [], {}

    def __call__(self, *args, input=None, check=True, capture=False):
        self.calls.append((args, input))
        if args[0] == "apply":
            obj = json.loads(input)
            if obj["kind"] == "ConfigMap":
                self.snapshot = obj
            else:
                self.current = obj
            return subprocess.CompletedProcess(args, 0, "")
        operation = args[2]
        if operation == "get":
            kind = args[3]
            if kind in self.errors:
                raise subprocess.CalledProcessError(1, args, stderr=self.errors[kind])
            obj = self.snapshot if kind == "configmap" else self.current
            # kubectl --ignore-not-found is successful with empty stdout only for NotFound.
            assert "--ignore-not-found" in args and check is True
            return subprocess.CompletedProcess(args, 0, json.dumps(obj) if obj else "")
        if operation == "delete":
            self.current = None
        return subprocess.CompletedProcess(args, 0, "")


def run(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["gitops-promote", "--env", "prod", "--name", "model", *args])
    gp.main()


def manifest(tmp_path, obj):
    f = tmp_path / "release.json"
    f.write_text(json.dumps(obj))
    return str(f)


def test_failed_rollout_retry_keeps_good_release_for_rollback(tmp_path, monkeypatch):
    kube = FakeKube(current=release("a"))
    monkeypatch.setattr(gp, "kubectl", kube)
    monkeypatch.delenv("LOCAL_SINGLE_GPU", raising=False)
    def fail(*args):
        raise SystemExit("rollout failed")
    monkeypatch.setattr(gp, "wait_rolled_out", fail)
    candidate = manifest(tmp_path, release("b"))
    for _ in range(3):
        with pytest.raises(SystemExit, match="rollout failed"):
            run(monkeypatch, "--transaction", "run-one", "--manifest", candidate, "--wait-healthy")
        previous = json.loads(kube.snapshot["data"]["manifest"])
        assert previous["spec"]["template"]["containers"][0]["image"].endswith("a" * 64)
    run(monkeypatch, "--transaction", "run-one", "--rollback")
    assert kube.current["spec"]["template"]["containers"][0]["image"].endswith("a" * 64)
    snapshot_writes = [json.loads(body) for args, body in kube.calls if body and json.loads(body)["kind"] == "ConfigMap"]
    assert len(snapshot_writes) == 1


def test_first_deployment_records_absence_and_rollback_removes_candidate(tmp_path, monkeypatch):
    stale = {"data": {"transaction": "old-run", "previous-present": "true", "manifest": json.dumps(release("a"))}}
    kube = FakeKube(snapshot=stale)
    monkeypatch.setattr(gp, "kubectl", kube)
    monkeypatch.delenv("LOCAL_SINGLE_GPU", raising=False)
    run(monkeypatch, "--transaction", "new-run", "--manifest", manifest(tmp_path, release("b")))
    assert kube.snapshot["data"] == {"transaction": "new-run", "previous-present": "false"}
    # A repeated deploy must keep absence, even though the new candidate now exists.
    run(monkeypatch, "--transaction", "new-run", "--manifest", manifest(tmp_path, release("b")))
    assert kube.snapshot["data"]["previous-present"] == "false"
    run(monkeypatch, "--transaction", "new-run", "--rollback")
    assert kube.current is None


def test_new_transaction_snapshots_the_current_release(tmp_path, monkeypatch):
    kube = FakeKube(current=release("a"))
    monkeypatch.setattr(gp, "kubectl", kube)
    monkeypatch.delenv("LOCAL_SINGLE_GPU", raising=False)
    run(monkeypatch, "--transaction", "first", "--manifest", manifest(tmp_path, release("b")))
    run(monkeypatch, "--transaction", "second", "--manifest", manifest(tmp_path, release("c")))
    run(monkeypatch, "--transaction", "second", "--rollback")
    assert kube.current["spec"]["template"]["containers"][0]["image"].endswith("b" * 64)


@pytest.mark.parametrize("snapshot, message", [
    (None, "no rollback snapshot"),
    ({"data": {"transaction": "other", "previous-present": "false"}}, "different promotion"),
    ({"data": {"transaction": "run"}}, "valid previous-release marker"),
    ({"data": {"transaction": "run", "previous-present": "true"}}, "missing its previous-release manifest"),
])
def test_invalid_rollback_snapshot_never_changes_production(monkeypatch, snapshot, message):
    good = release("a")
    kube = FakeKube(current=good, snapshot=snapshot)
    monkeypatch.setattr(gp, "kubectl", kube)
    with pytest.raises(SystemExit, match=message):
        run(monkeypatch, "--transaction", "run", "--rollback")
    assert kube.current == good
    assert all(not (args[0] == "apply" or args[2] == "delete") for args, _ in kube.calls)


@pytest.mark.parametrize("kind", ["configmap", gp.KIND])
def test_snapshot_api_errors_abort_before_changing_resources(tmp_path, monkeypatch, kind):
    good = release("a")
    kube = FakeKube(current=good)
    kube.errors[kind] = "Forbidden"
    monkeypatch.setattr(gp, "kubectl", kube)
    monkeypatch.setenv("LOCAL_SINGLE_GPU", "1")
    with pytest.raises(subprocess.CalledProcessError):
        run(monkeypatch, "--transaction", "run", "--manifest", manifest(tmp_path, release("b")))
    assert kube.current == good and kube.snapshot is None
    assert all(not (args[0] == "apply" or args[2] == "delete") for args, _ in kube.calls)


def test_rollback_api_error_does_not_become_no_previous_release(monkeypatch):
    good = release("a")
    kube = FakeKube(current=good)
    kube.errors["configmap"] = "connection refused"
    monkeypatch.setattr(gp, "kubectl", kube)
    with pytest.raises(subprocess.CalledProcessError):
        run(monkeypatch, "--transaction", "run", "--rollback")
    assert kube.current == good


def test_snapshot_restores_original_replica_count_after_local_scale_down(tmp_path, monkeypatch):
    kube = FakeKube(current=release("a", replicas=0, annotations={"onboarding.local/scaled-down-from": "2"}))
    monkeypatch.setattr(gp, "kubectl", kube)
    monkeypatch.delenv("LOCAL_SINGLE_GPU", raising=False)
    run(monkeypatch, "--transaction", "run", "--manifest", manifest(tmp_path, release("b")))
    run(monkeypatch, "--transaction", "run", "--rollback")
    assert kube.current["spec"]["replicas"] == 2
    assert "onboarding.local/scaled-down-from" not in kube.current["metadata"]["annotations"]


def test_promotions_require_transaction_before_any_kubernetes_call(monkeypatch):
    kube = FakeKube(current=release("a"))
    monkeypatch.setattr(gp, "kubectl", kube)
    with pytest.raises(SystemExit):
        run(monkeypatch, "--rollback")
    assert kube.calls == []


def test_catalog_change_names_the_release_and_refuses_a_missing_one(monkeypatch, tmp_path):
    kube = FakeKube(current=release("a"))
    monkeypatch.setattr(gp, "kubectl", kube)
    out = tmp_path / "change.json"
    monkeypatch.setattr(sys, "argv", ["gitops-promote", "--env", "prod", "--name", "model", "--transaction", "wf-1",
                                      "--catalog", "qwen3.6-27b", "--served-model", "org/model@" + "a" * 40,
                                      "--out", str(out)])
    gp.main()
    assert json.loads(out.read_text()) == {"catalog": "qwen3.6-27b", "deployment": "model-prod/model",
                                           "servedModel": "org/model@" + "a" * 40, "transaction": "wf-1"}
    assert not [c for c in kube.calls if c[0][0] == "apply"]     # changes nothing in the cluster
    monkeypatch.setattr(gp, "kubectl", FakeKube(current=None))
    with pytest.raises(SystemExit, match="does not exist"):
        gp.main()


def test_catalog_change_is_prod_only(monkeypatch, tmp_path):
    monkeypatch.setattr(gp, "kubectl", FakeKube(current=release("a")))
    monkeypatch.setattr(sys, "argv", ["gitops-promote", "--env", "hprd", "--name", "model", "--transaction", "wf-1",
                                      "--catalog", "m", "--served-model", "x", "--out", str(tmp_path / "o")])
    with pytest.raises(SystemExit):
        gp.main()
