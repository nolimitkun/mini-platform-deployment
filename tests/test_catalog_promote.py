"""Catalog promotion: one KServe model of the platform catalog moves to a new release,
as a change request in the project registry (its /models records)."""
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "local"))
import catalog_promote as cp  # noqa: E402

KSERVE = {"placement": "onprem", "provider": "KServe", "price": {"input": 0, "output": 0},
          "deployment": "model-prod/old-release", "servedModel": "org/model@old"}
CHANGE = {"catalog": "qwen3.6-27b", "deployment": "model-prod/new-release", "servedModel": "org/model@new",
          "transaction": "wf"}


class FakeRegistry:
    """The registry's API as catalog_promote calls it: answers by (method, path)."""

    base = "http://registry.test"

    def __init__(self, models, patch_answer=None):
        self.models, self.patch_answer, self.calls = models, patch_answer, []

    def call(self, method, path, body=None, form=None):
        self.calls.append((method, path, body))
        name = path.rsplit("/", 1)[1]
        if method == "GET":
            return (200, {"spec": self.models[name], "revision": 1}) if name in self.models else (404, {"detail": "Not Found"})
        return self.patch_answer or (200, {"id": 7, "state": "pending_approval",
                                           "required_approvals": ["platform", "security"],
                                           "replay_report": {"auto": {"moves": [
                                               {"project": "holmes", "task": None, "before": "a", "after": "b"}]}}})


def test_files_only_the_two_release_fields_as_a_change_request():
    reg, out = FakeRegistry({"qwen3.6-27b": KSERVE}), io.StringIO()
    filed = cp.promote(reg, CHANGE, out)
    assert filed["id"] == 7
    method, path, body = reg.calls[-1]
    assert (method, path) == ("PATCH", "/models/qwen3.6-27b")
    assert body["spec"] == {"deployment": "model-prod/new-release", "servedModel": "org/model@new"}
    assert "run wf" in body["comment"]
    text = out.getvalue()
    assert "filed change 7" in text and "platform, security" in text
    assert "auto for holmes: a -> b" in text and "/portal/#/changes/7" in text


def test_nothing_to_do_when_the_record_already_points_at_the_release():
    reg = FakeRegistry({"qwen3.6-27b": {**KSERVE, "deployment": CHANGE["deployment"], "servedModel": CHANGE["servedModel"]}})
    assert cp.promote(reg, CHANGE, io.StringIO()) is None
    assert [c[0] for c in reg.calls] == ["GET"]


@pytest.mark.parametrize("models,error", [
    ({}, "no model 'qwen3.6-27b'"),
    ({"qwen3.6-27b": {"placement": "external", "provider": "Deepseek"}}, "not provider KServe"),
])
def test_refuses_what_a_release_cannot_decide(models, error):
    reg = FakeRegistry(models)
    with pytest.raises(cp.Refused, match=error):
        cp.promote(reg, CHANGE, io.StringIO())
    assert all(c[0] == "GET" for c in reg.calls)


@pytest.mark.parametrize("answer,error", [
    ((403, {"detail": "you may not propose changes to model qwen3.6-27b"}), "platform team"),
    ((422, {"detail": "auto would pick qwen3.6-27b for holmes, but model-prod/new-release: no replicas"}), "no replicas"),
    ((409, {"detail": "change 5 for model qwen3.6-27b is not finished yet"}), "not finished yet"),
    ((422, {"detail": {"errors": ["models.qwen3.6-27b.deployment: bad"]}}), "deployment: bad"),
])
def test_the_registrys_refusal_is_passed_on(answer, error):
    with pytest.raises(cp.Refused, match=error):
        cp.promote(FakeRegistry({"qwen3.6-27b": KSERVE}, answer), CHANGE, io.StringIO())


@pytest.mark.parametrize("change", [
    {**CHANGE, "deployment": "model-prod/x\n  evil: 1"},
    {**CHANGE, "deployment": "no-namespace"},
    {**CHANGE, "servedModel": "two words"},
    {**CHANGE, "catalog": ""},
])
def test_bad_records_are_refused_before_anything_is_asked(change):
    reg = FakeRegistry({"qwen3.6-27b": KSERVE})
    with pytest.raises(cp.Refused):
        cp.promote(reg, change, io.StringIO())
    assert reg.calls == []


class FakeKeycloak:
    def __init__(self, answers):
        self.answers, self.calls = list(answers), []

    def call(self, method, path, body=None, form=None):
        self.calls.append((path, form))
        if path.endswith("/auth/device"):
            return 200, {"device_code": "dc", "user_code": "ABCD-EFGH", "verification_uri": "http://kc/device",
                         "verification_uri_complete": "http://kc/device?user_code=ABCD-EFGH",
                         "interval": 1, "expires_in": 60}
        return self.answers.pop(0)


def test_device_login_waits_for_the_approval():
    kc, out = FakeKeycloak([(400, {"error": "authorization_pending"}), (400, {"error": "slow_down"}),
                            (200, {"access_token": "tok"})]), io.StringIO()
    slept = []
    assert cp.device_login(kc, "/realms/mini-platform", "project-registry", out, slept.append) == "tok"
    assert "http://kc/device?user_code=ABCD-EFGH" in out.getvalue() and "ABCD-EFGH" in out.getvalue()
    assert slept == [1, 1, 6]                       # slow_down adds 5 s
    path, form = kc.calls[0]
    assert path == "/realms/mini-platform/protocol/openid-connect/auth/device"
    assert form["client_id"] == "project-registry" and form["code_challenge_method"] == "S256"
    token = kc.calls[-1][1]
    assert token["grant_type"] == "urn:ietf:params:oauth:grant-type:device_code"
    # PKCE: the verifier sent at the end hashes to the challenge sent at the start
    import base64, hashlib
    assert base64.urlsafe_b64encode(hashlib.sha256(token["code_verifier"].encode()).digest()).rstrip(b"=").decode() \
        == form["code_challenge"]


def test_a_denied_device_login_is_a_refusal():
    kc = FakeKeycloak([(400, {"error": "access_denied", "error_description": "denied by the user"})])
    with pytest.raises(cp.Refused, match="denied by the user"):
        cp.device_login(kc, "/realms/r", "c", io.StringIO(), lambda s: None)


def test_an_unreachable_registry_is_a_refusal_not_a_traceback():
    with pytest.raises(cp.Refused, match="can't reach http://127.0.0.1:9"):
        cp.HTTP("http://127.0.0.1:9").call("GET", "/models/x")


def test_a_token_in_the_environment_skips_the_login():
    assert cp.sign_in("http://registry.test", {"REGISTRY_TOKEN": "t"}) == "t"


def test_cli_rejects_a_bad_record_without_signing_in(tmp_path):
    change = tmp_path / "change.json"
    change.write_text(json.dumps({**CHANGE, "deployment": "model-prod/x\n  evil: 1"}))
    run = subprocess.run([sys.executable, str(ROOT / "local/catalog_promote.py"), str(change)],
                         capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", "REGISTRY_URL": "http://127.0.0.1:9"})
    assert run.returncode == 1 and "namespace/name" in run.stderr
