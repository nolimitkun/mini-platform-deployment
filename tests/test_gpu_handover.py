import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import gpu_handover as gh  # noqa: E402

NS, WF = "model-prod", "onboard-qwen-small-180"
ANN = gh.ANNOTATION


class FakeCluster:
    """LLMInferenceServices and ConfigMaps of one namespace, behind gh.kubectl."""

    def __init__(self, services: dict[str, int], annotations: dict[str, dict] | None = None):
        self.svc = {n: {"metadata": {"name": n, "annotations": dict((annotations or {}).get(n, {}))},
                        "spec": {"replicas": r}} for n, r in services.items()}
        self.cms: dict[str, dict] = {}
        self.calls = []

    def __call__(self, *args, input=None):
        self.calls.append(args)
        a = list(args)
        if a[:2] == ["-n", NS]:
            a = a[2:]
        if a[:2] == ["get", gh.KIND]:
            return json.dumps({"items": [json.loads(json.dumps(s)) for s in self.svc.values()]})
        if a[:2] == ["get", "configmap"]:
            cm = self.cms.get(a[2])
            return json.dumps(cm) if cm else ""
        if a[:3] == ["apply", "-f", "-"]:
            cm = json.loads(input)
            self.cms[cm["metadata"]["name"]] = cm
            return ""
        if a[:2] == ["delete", "configmap"]:
            self.cms.pop(a[2], None)
            return ""
        if a[:2] == ["patch", gh.KIND]:
            self.svc[a[2]]["spec"]["replicas"] = json.loads(a[a.index("-p") + 1])["spec"]["replicas"]
            return ""
        if a[:2] == ["annotate", gh.KIND]:
            ann = self.svc[a[2]]["metadata"]["annotations"]
            kv = a[-1]
            if kv.endswith("-"):
                del ann[kv[:-1]]
            else:
                k, v = kv.split("=", 1)
                ann[k] = v
            return ""
        raise AssertionError(f"unexpected kubectl {args}")

    def replicas(self):
        return {n: s["spec"]["replicas"] for n, s in self.svc.items()}


@pytest.fixture
def cluster(monkeypatch):
    def make(services, annotations=None):
        c = FakeCluster(services, annotations)
        monkeypatch.setattr(gh, "kubectl", c)
        return c
    return make


def test_free_scales_what_serves_and_records_it(cluster):
    c = cluster({"qwen4-35b": 1, "old-off": 0})
    assert gh.free(NS, WF, io.StringIO()) == {"qwen4-35b": 1}
    assert c.replicas() == {"qwen4-35b": 0, "old-off": 0}
    assert c.svc["qwen4-35b"]["metadata"]["annotations"][ANN] == "1"
    assert c.cms[gh.record_name(WF)]["data"] == {"qwen4-35b": "1"}


def test_free_is_idempotent_on_retry(cluster):
    c = cluster({"qwen4-35b": 2})
    gh.free(NS, WF, io.StringIO())
    assert gh.free(NS, WF, io.StringIO()) == {"qwen4-35b": 2}      # the count, not the 0 it left
    assert c.cms[gh.record_name(WF)]["data"] == {"qwen4-35b": "2"}


def test_restore_after_a_new_model_gives_the_gpu_back(cluster):
    c = cluster({"qwen4-35b": 1})
    gh.free(NS, WF, io.StringIO())
    c.svc["qwen-small"] = {"metadata": {"name": "qwen-small", "annotations": {}}, "spec": {"replicas": 1}}
    gh.restore(NS, WF, "qwen-small", io.StringIO())
    assert c.replicas() == {"qwen4-35b": 1, "qwen-small": 0}
    assert ANN not in c.svc["qwen4-35b"]["metadata"]["annotations"]
    assert gh.record_name(WF) not in c.cms


def test_restore_after_reonboarding_the_same_model_keeps_it_serving(cluster):
    c = cluster({"qwen4-35b": 1})
    gh.free(NS, WF, io.StringIO())
    # deploy-prod replaced it: the new release comes from the manifest, without the annotation
    c.svc["qwen4-35b"] = {"metadata": {"name": "qwen4-35b", "annotations": {}}, "spec": {"replicas": 1}}
    gh.restore(NS, WF, "qwen4-35b", io.StringIO())
    assert c.replicas() == {"qwen4-35b": 1}
    # the new release carries no annotation: nothing to remove (kubectl would fail on it)
    assert not [a for a in c.calls if f"{ANN}-" in a]


def test_restore_after_a_failed_run_has_no_release_to_stop(cluster):
    c = cluster({"qwen4-35b": 1})
    gh.free(NS, WF, io.StringIO())
    gh.restore(NS, WF, "qwen-small", io.StringIO())               # never deployed
    assert c.replicas() == {"qwen4-35b": 1}


def test_restore_without_a_record_changes_nothing(cluster):
    c = cluster({"qwen4-35b": 1})
    out = io.StringIO()
    gh.restore(NS, WF, "qwen-small", out)
    assert c.replicas() == {"qwen4-35b": 1} and "did not take the GPU" in out.getvalue()


def test_restore_skips_a_service_deleted_meanwhile(cluster):
    c = cluster({"qwen4-35b": 1, "gemma": 1})
    gh.free(NS, WF, io.StringIO())
    del c.svc["gemma"]
    out = io.StringIO()
    gh.restore(NS, WF, "", out)
    assert c.replicas() == {"qwen4-35b": 1} and "gemma is gone" in out.getvalue()


def test_a_model_left_at_0_stays_off_whatever_its_annotation_says(cluster):
    # an old release scaled down by the retired submit.sh and never switched back on
    c = cluster({"qwen4-35b": 1, "old-small": 0}, {"old-small": {ANN: "1"}})
    assert gh.free(NS, WF, io.StringIO()) == {"qwen4-35b": 1}
    gh.restore(NS, WF, "", io.StringIO())
    assert c.replicas() == {"qwen4-35b": 1, "old-small": 0}
