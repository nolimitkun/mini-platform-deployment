#!/usr/bin/env python3
"""Points one KServe model of the platform catalog at a new release, as a project
registry change request.

    catalog_promote.py CHANGE_JSON

CHANGE_JSON is a run's catalog-change output (gitops-promote --catalog):
{"catalog": NAME, "deployment": "<namespace>/<slug>", "servedModel": ID, "transaction": WF}.

The catalog is the project registry's records (its /models), not a file in a repository:
this files `PATCH /models/<NAME>` with only the record's `deployment` and `servedModel`,
which the registry's approvers then decide on (a deployment change needs the platform
team and security). The registry checks it as any change: the records must render, and
a change that would move a project's model "auto" onto a deployment nobody serves is
refused. A model that is not in the catalog, or not provider KServe, is refused here:
adding one is a platform decision (placement, price), not a release.

Signing in, as you: REGISTRY_TOKEN if set (an access token of the registry's client),
else Keycloak's device login: it prints a link and a code to approve in the browser
where you are signed in to the platform. Proposing a catalog change needs the platform
team (platform-admins).

    REGISTRY_URL   the registry (default http://registry.test); its /portal/config.json
                   says where Keycloak is and which client to sign in to
    KEYCLOAK_URL   reach Keycloak here instead of at the issuer's host (a port-forward),
                   still as that host

A run the project registry submitted (an onboarding request) needs none of this: the
registry files its release itself once the run succeeds, a new name included (as a
KServe model with auto: false). This script is for a run submitted outside the registry.

Exit status: 0 change filed, 3 the record already points at the release, 1 refused.
"""
from __future__ import annotations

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
from pathlib import Path

NOTHING_TO_DO = 3
DEPLOYMENT = re.compile(r"[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9-]*")


class Refused(Exception):
    """The promotion can't be filed; the message says why."""


def check(change: dict) -> None:
    if not DEPLOYMENT.fullmatch(change.get("deployment") or ""):
        raise Refused(f"deployment must be namespace/name: {change.get('deployment')!r}")
    served = change.get("servedModel") or ""
    if not served or any(c.isspace() for c in served):
        raise Refused("servedModel must be a single non-empty token")
    if not change.get("catalog"):
        raise Refused("the change names no catalog model")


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


def promote(registry: HTTP, change: dict, out=sys.stdout) -> dict | None:
    """Files the change request; None when the record already points at the release."""
    check(change)
    name = change["catalog"]
    status, record = registry.call("GET", f"/models/{urllib.parse.quote(name)}")
    if status == 404:
        raise Refused(f"the catalog has no model {name!r}: add it on the platform first")
    if status != 200:
        raise Refused(f"reading model {name!r} from the registry: {status} {record.get('detail', record)}")
    spec = record.get("spec") or {}
    if spec.get("provider") != "KServe":
        raise Refused(f"catalog model {name!r} is not provider KServe")
    if (spec.get("deployment"), spec.get("servedModel")) == (change["deployment"], change["servedModel"]):
        print(f"catalog model {name} already points at {change['deployment']}", file=out)
        return None
    comment = (f"Release of the model onboarding pipeline run {change.get('transaction')} "
               f"(prod, smoke-tested): {change['deployment']}, served as {change['servedModel']}.")
    status, filed = registry.call("PATCH", f"/models/{urllib.parse.quote(name)}", body={
        "spec": {"deployment": change["deployment"], "servedModel": change["servedModel"]}, "comment": comment})
    if status == 403:
        raise Refused(f"the registry refused: {filed.get('detail')} (a catalog change is the platform team's)")
    if status != 200:
        detail = filed.get("detail")
        raise Refused(f"the registry refused ({status}): {detail if isinstance(detail, str) else json.dumps(detail)}")
    moves = ((filed.get("replay_report") or {}).get("auto") or {}).get("moves") or []
    print(f"filed change {filed['id']}: catalog model {name} -> {change['deployment']} "
          f"({filed['state']}; approvals: {', '.join(filed.get('required_approvals') or [])})", file=out)
    for m in moves:
        print(f"  auto for {m['project']}{' (' + m['task'] + ')' if m.get('task') else ''}: "
              f"{m.get('before')} -> {m.get('after')}", file=out)
    print(f"  {registry.base}/portal/#/changes/{filed['id']}", file=out)
    return filed


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 1
    change = json.loads(Path(sys.argv[1]).read_text())
    registry_url = os.environ.get("REGISTRY_URL", "http://registry.test")
    try:
        check(change)
        filed = promote(HTTP(registry_url, sign_in(registry_url)), change)
    except Refused as e:
        print(e, file=sys.stderr)
        return 1
    return 0 if filed else NOTHING_TO_DO


if __name__ == "__main__":
    sys.exit(main())
