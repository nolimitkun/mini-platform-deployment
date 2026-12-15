#!/usr/bin/env python3
"""Files a model onboarding request in the project registry: the only way to start a run.

    registry_client.py onboard --id ID --param NAME=VALUE ... [--note TEXT]

The request is a record (`POST /onboarding/<ID>`, spec {parameters, note}) that the
registry's approvers decide like any change: the platform team, and security for a new
run. Once approved, the registry submits the WorkflowTemplate, runs its gates (decided in
the portal's Onboarding tab) and files the release for the catalog when the run succeeds.
The parameters a request leaves out take the template's defaults; the platform's pinned
bundle carries the local run profile (local/render.py LOCAL_PARAMS).

Signing in, as you: REGISTRY_TOKEN if set (an access token of the registry's client),
else Keycloak's device login: it prints a link and a code to approve in the browser
where you are signed in to the platform.

    REGISTRY_URL   the registry (default http://registry.test); its /portal/config.json
                   says where Keycloak is and which client to sign in to
    KEYCLOAK_URL   reach Keycloak here instead of at the issuer's host (a port-forward),
                   still as that host

Exit status: 0 request filed, 1 refused.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ID = re.compile(r"[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?")


class Refused(Exception):
    """The request can't be filed; the message says why."""



class HTTP:
    """JSON over urllib. host: the Host header to send (a request to a port-forward)."""

    def __init__(self, base: str, token: str | None = None, host: str | None = None):
        self.base, self.token, self.host = base.rstrip("/"), token, host

    def call(self, method: str, path: str, body=None, form: dict | None = None) -> tuple[int, dict]:
        headers = {"Accept": "application/json"}
        data = None
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.host:
            headers["Host"] = self.host
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw or b"{}")
            except ValueError:
                return e.code, {"detail": raw.decode(errors="replace")[:300]}
        except (urllib.error.URLError, OSError) as e:      # nothing answered: say where
            raise Refused(f"can't reach {self.base}: {getattr(e, 'reason', e)}") from e


def device_login(keycloak: HTTP, realm_path: str, client_id: str, out=sys.stderr,
                 sleep=time.sleep) -> str:
    """An access token by Keycloak's device authorization grant: the person approves the
    printed link in a browser. realm_path: /realms/<realm>. With PKCE (S256), which the
    registry's client requires of every flow."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    status, d = keycloak.call("POST", f"{realm_path}/protocol/openid-connect/auth/device",
                              form={"client_id": client_id, "scope": "openid",
                                    "code_challenge": challenge, "code_challenge_method": "S256"})
    if status != 200:
        raise Refused(f"Keycloak refused the device login ({status}): {d.get('error_description') or d}")
    print(f"Sign in to the project registry: open {d.get('verification_uri_complete') or d['verification_uri']}"
          f" (code {d['user_code']}) and approve.", file=out, flush=True)
    interval, deadline = int(d.get("interval") or 5), time.time() + int(d.get("expires_in") or 600)
    while time.time() < deadline:
        sleep(interval)
        status, t = keycloak.call("POST", f"{realm_path}/protocol/openid-connect/token", form={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code", "client_id": client_id,
            "device_code": d["device_code"], "code_verifier": verifier})
        if status == 200:
            return t["access_token"]
        error = t.get("error")
        if error == "slow_down":
            interval += 5
        elif error != "authorization_pending":
            raise Refused(f"the device login ended: {t.get('error_description') or error}")
    raise Refused("the device login expired before it was approved")


def sign_in(registry_url: str, env=os.environ) -> str:
    if env.get("REGISTRY_TOKEN"):
        return env["REGISTRY_TOKEN"]
    status, cfg = HTTP(registry_url).call("GET", "/portal/config.json")
    if status != 200 or not cfg.get("issuer"):
        raise Refused(f"the registry at {registry_url} gave no sign-in config ({status})")
    issuer = urllib.parse.urlsplit(cfg["issuer"])
    base = env.get("KEYCLOAK_URL") or f"{issuer.scheme}://{issuer.netloc}"
    return device_login(HTTP(base, host=issuer.netloc if env.get("KEYCLOAK_URL") else None),
                        issuer.path.rstrip("/"), cfg.get("clientId") or "project-registry")


def file_onboarding(registry: HTTP, oid: str, parameters: dict[str, str], note: str = "",
                    out=sys.stdout) -> dict:
    """Files the onboarding request; the registry checks its shape (onboarding.validate)."""
    if not ID.fullmatch(oid):
        raise Refused(f"the id {oid!r} must be a DNS label of at most 40 characters")
    spec = {"parameters": parameters, **({"note": note} if note else {})}
    status, filed = registry.call("POST", f"/onboarding/{urllib.parse.quote(oid)}", body={"spec": spec})
    if status not in (200, 201):
        detail = filed.get("detail")
        raise Refused(f"the registry refused ({status}): {detail if isinstance(detail, str) else json.dumps(detail)}")
    print(f"filed change {filed['id']}: onboarding {oid} ({filed['state']}; approvals: "
          f"{', '.join(filed.get('required_approvals') or [])})", file=out)
    print(f"  {registry.base}/portal/#/changes/{filed['id']}", file=out)
    print(f"  once approved: {registry.base}/portal/#/onboarding/{oid}", file=out)
    return filed


def param(text: str) -> tuple[str, str]:
    name, sep, value = text.partition("=")
    if not sep or not name:
        raise argparse.ArgumentTypeError(f"{text!r} is not NAME=VALUE")
    return name, value


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Files a model onboarding request in the project registry.")
    sub = p.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("onboard")
    o.add_argument("--id", required=True, help="the request's id (a DNS label, at most 40 characters)")
    o.add_argument("--param", type=param, action="append", default=[], help="a workflow parameter, NAME=VALUE")
    o.add_argument("--note", default="")
    a = p.parse_args(argv)
    registry_url = os.environ.get("REGISTRY_URL", "http://registry.test")
    try:
        if not ID.fullmatch(a.id):
            raise Refused(f"the id {a.id!r} must be a DNS label of at most 40 characters")
        file_onboarding(HTTP(registry_url, sign_in(registry_url)), a.id, dict(a.param), a.note)
    except Refused as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
