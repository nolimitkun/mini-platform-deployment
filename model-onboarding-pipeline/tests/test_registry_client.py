import io
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "local"))
import registry_client as rc  # noqa: E402

PARAMS = {"hf-repo": "Qwen/Qwen2.5-0.5B-Instruct", "hf-revision": "7ae557604adf67be50417f59c2c2f167def9a775",
          "vllm-version": "v0.32.0", "baseline-class": "xs"}


class FakeRegistry:
    """The registry's API as registry_client calls it."""

    base = "http://registry.test"

    def __init__(self, answer=None):
        self.answer, self.calls = answer, []

    def call(self, method, path, body=None, form=None):
        self.calls.append((method, path, body))
        return self.answer or (201, {"id": 180, "state": "pending_approval",
                                     "required_approvals": ["platform", "security"]})


def test_files_the_request_as_a_record_with_parameters_and_note():
    reg, out = FakeRegistry(), io.StringIO()
    filed = rc.file_onboarding(reg, "qwen2-5-0-5b-instruct-7ae5576", PARAMS, "local run", out)
    assert filed["id"] == 180
    assert reg.calls == [("POST", "/onboarding/qwen2-5-0-5b-instruct-7ae5576",
                          {"spec": {"parameters": PARAMS, "note": "local run"}})]
    assert "filed change 180" in out.getvalue() and "platform, security" in out.getvalue()
    assert "http://registry.test/portal/#/onboarding/qwen2-5-0-5b-instruct-7ae5576" in out.getvalue()


def test_no_note_is_left_out():
    reg = FakeRegistry()
    rc.file_onboarding(reg, "m-1", PARAMS, out=io.StringIO())
    assert reg.calls[0][2] == {"spec": {"parameters": PARAMS}}


@pytest.mark.parametrize("oid", ["Upper", "-lead", "trail-", "a" * 41, "dots.no"])
def test_a_bad_id_is_refused_before_anything_is_asked(oid):
    reg = FakeRegistry()
    with pytest.raises(rc.Refused, match="DNS label"):
        rc.file_onboarding(reg, oid, PARAMS, out=io.StringIO())
    assert reg.calls == []


@pytest.mark.parametrize("answer, error", [
    ((422, {"detail": ["parameters.hf-revision: the repository's commit, 40 hex digits"]}), "40 hex digits"),
    ((403, {"detail": "not allowed"}), "not allowed"),
    ((409, {"detail": "onboarding m-1 has a pending change"}), "pending change"),
])
def test_the_registrys_refusal_is_passed_on(answer, error):
    with pytest.raises(rc.Refused, match=error):
        rc.file_onboarding(FakeRegistry(answer), "m-1", PARAMS, out=io.StringIO())


def test_param_parses_name_value_and_keeps_later_equals():
    assert rc.param("serving-config={\"a\": \"b=c\"}") == ("serving-config", '{"a": "b=c"}')
    with pytest.raises(Exception):
        rc.param("no-value")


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
    assert rc.device_login(kc, "/realms/mini-platform", "project-registry", out, slept.append) == "tok"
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
    with pytest.raises(rc.Refused, match="denied by the user"):
        rc.device_login(kc, "/realms/r", "c", io.StringIO(), lambda s: None)


def test_an_unreachable_registry_is_a_refusal_not_a_traceback():
    with pytest.raises(rc.Refused, match="can't reach http://127.0.0.1:9"):
        rc.HTTP("http://127.0.0.1:9").call("GET", "/models/x")


def test_a_token_in_the_environment_skips_the_login():
    assert rc.sign_in("http://registry.test", {"REGISTRY_TOKEN": "t"}) == "t"


def test_cli_rejects_a_bad_id_without_signing_in():
    run = subprocess.run([sys.executable, str(ROOT / "local/registry_client.py"), "onboard", "--id", "Bad_Id",
                          "--param", "hf-repo=a/b"], capture_output=True, text=True,
                         env={"REGISTRY_URL": "http://127.0.0.1:9", "PATH": "/usr/bin:/bin"})
    assert run.returncode == 1 and "DNS label" in run.stderr
