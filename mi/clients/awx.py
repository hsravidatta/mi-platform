"""AWX / Ansible Automation Platform controller REST client (API v2).

Only what remediation needs: inventory hosts, job templates, launching a template with `limit`, `extra_vars`,
`job_type` (run | check) and `credentials`, following the job (status, events, per-host summaries), cancelling,
and machine credentials the platform pushes from its vault.

For a launch to accept those fields the job template must have "Prompt on launch" ticked for Limit, Variables,
Job type and Credentials; `template_check()` reports which are missing.
"""
from __future__ import annotations

import time
from typing import Any

import httpx


class AwxError(Exception):
    pass


def _get(key: str, default: Any = None) -> Any:
    from mi import runtime
    v = runtime.get(key)
    return default if v in (None, "") else v


def mode() -> str:
    return str(_get("awx_mode", "emulator"))


def token() -> str:
    name = _get("awx_token_vault")
    if name:
        from mi import vault
        return str(vault.read(name).get("token", ""))
    return str(_get("awx_token", "") or ("emulator-token" if mode() == "emulator" else ""))


class Awx:
    def __init__(self) -> None:
        if mode() == "off":
            raise AwxError("AWX integration is off (Admin → Remediation → AWX)")
        self.base = str(_get("awx_url", "http://localhost:8900")).rstrip("/") + str(_get("awx_api_prefix", "/api/v2"))
        tok = token()
        if not tok:
            raise AwxError("no AWX token: set it in Admin → Remediation → AWX, or name a vault secret holding it")
        from mi import runtime
        verify = runtime.get("tls_verify") is not False
        self.http = httpx.Client(headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                                 timeout=30, verify=verify)

    # ---------------------------------------------------------------- raw
    def _req(self, method: str, path: str, **kw) -> Any:
        url = path if path.startswith("http") else f"{self.base}/{path.lstrip('/')}"
        try:
            r = self.http.request(method, url, **kw)
        except httpx.HTTPError as exc:
            raise AwxError(f"AWX unreachable: {exc}") from exc
        if r.status_code == 401:
            raise AwxError("AWX refused the token (HTTP 401): expired or revoked")
        if r.status_code == 403:
            raise AwxError(f"AWX: not allowed (HTTP 403) on {path}: the token's user needs Execute/Read there")
        if r.status_code >= 400:
            raise AwxError(f"AWX HTTP {r.status_code} on {method} {path}: {r.text[:240]}")
        return r.json() if r.content else {}

    def _all(self, path: str, max_items: int = 5000, **params) -> list[dict]:
        out, nxt = [], path
        params.setdefault("page_size", 200)
        while nxt:
            j = self._req("GET", nxt, params=params if nxt == path else None)
            out += j.get("results", [])
            nxt = j.get("next")
            if nxt and nxt.startswith("/"):
                nxt = self.base.split("/api/")[0] + nxt
            if len(out) >= max_items:
                break
        return out

    # ---------------------------------------------------------------- reads
    def ping(self) -> dict:
        return self._req("GET", "ping/")

    def me(self) -> dict:
        r = self._req("GET", "me/").get("results") or [{}]
        return r[0]

    def inventory(self, name: str) -> dict | None:
        r = self._all("inventories/", name=name)
        return r[0] if r else None

    def hosts(self, inventory_id: int) -> list[dict]:
        return self._all(f"inventories/{inventory_id}/hosts/")

    def add_host(self, inventory_id: int, name: str, variables: dict) -> dict:
        import json as _json
        return self._req("POST", f"inventories/{inventory_id}/hosts/", json={"name": name, "variables": _json.dumps(variables)})

    def update_host(self, host_id: int, variables: dict) -> dict:
        import json as _json
        return self._req("PATCH", f"hosts/{host_id}/", json={"variables": _json.dumps(variables)})

    def delete_host(self, host_id: int) -> None:
        self._req("DELETE", f"hosts/{host_id}/")

    def job_templates(self) -> list[dict]:
        return self._all("job_templates/")

    def template(self, name_or_id: str | int) -> dict | None:
        if str(name_or_id).isdigit():
            try:
                return self._req("GET", f"job_templates/{name_or_id}/")
            except AwxError:
                return None
        r = self._all("job_templates/", name=str(name_or_id))
        return r[0] if r else None

    @staticmethod
    def template_check(t: dict) -> list[str]:
        """Prompts the platform needs that this template doesn't ask for."""
        need = {"ask_limit_on_launch": "Limit", "ask_variables_on_launch": "Variables",
                "ask_job_type_on_launch": "Job type (for check mode)", "ask_credential_on_launch": "Credentials"}
        return [label for k, label in need.items() if not t.get(k)]

    # ---------------------------------------------------------------- jobs
    def launch(self, template_id: int, limit: str, extra_vars: dict, job_type: str = "run",
               credentials: list[int] | None = None, verbosity: int | None = None) -> dict:
        body: dict = {"limit": limit, "extra_vars": extra_vars, "job_type": job_type}
        if verbosity:
            body["verbosity"] = verbosity
        if credentials:
            body["credentials"] = credentials
        j = self._req("POST", f"job_templates/{template_id}/launch/", json=body)
        if j.get("ignored_fields"):
            ign = j["ignored_fields"]
            if "limit" in ign:          # never run a job on more than we asked for
                self.cancel(j.get("job") or j.get("id"))
                raise AwxError("AWX ignored the limit (the template doesn't prompt for Limit): job cancelled")
        return j

    def job(self, job_id: int) -> dict:
        return self._req("GET", f"jobs/{job_id}/")

    def events(self, job_id: int, after: int = 0) -> list[dict]:
        return self._all(f"jobs/{job_id}/job_events/", counter__gt=after, order_by="counter")

    def host_summaries(self, job_id: int) -> list[dict]:
        return self._all(f"jobs/{job_id}/job_host_summaries/")

    def stdout(self, job_id: int) -> str:
        try:
            r = self.http.get(f"{self.base}/jobs/{job_id}/stdout/", params={"format": "txt"})
            if r.headers.get("content-type", "").startswith("application/json"):
                return r.json().get("content", "")
            return r.text
        except httpx.HTTPError as exc:
            return f"(stdout unavailable: {exc})"

    def trace(self, host: str, credential: int | None) -> dict:
        """Emulator only: the step-by-step connection trace from where Ansible runs."""
        root = self.base.split("/api/")[0]
        try:
            r = self.http.post(f"{root}/_lab/trace", json={"host": host, "credential": credential}, timeout=180)
        except httpx.HTTPError as exc:
            raise AwxError(f"AWX emulator unreachable for the trace: {exc}") from exc
        if r.status_code >= 400:
            raise AwxError(f"trace: HTTP {r.status_code} {r.text[:200]}")
        return r.json()

    def cancel(self, job_id: int) -> None:
        try:
            self._req("POST", f"jobs/{job_id}/cancel/")
        except AwxError:
            pass

    def wait(self, job_id: int, timeout_s: int, on_event=None, heartbeat=None) -> dict:
        """Follow a job to the end; on_event(event) for each new event; cancel after timeout_s."""
        last, end = 0, time.time() + timeout_s
        while True:
            j = self.job(job_id)
            if on_event:
                for e in self.events(job_id, last):
                    last = max(last, int(e.get("counter", 0)))
                    on_event(e)
            if heartbeat:
                heartbeat(job_id)
            if j.get("status") in ("successful", "failed", "error", "canceled"):
                return j
            if time.time() > end:
                self.cancel(job_id)
                raise AwxError(f"job {job_id} still {j.get('status')} after {timeout_s // 60} min: cancelled")
            time.sleep(1.5)

    # ---------------------------------------------------------------- credentials
    def credential_type(self, kind: str = "ssh") -> int:
        r = self._all("credential_types/", kind=kind, managed=True) or self._all("credential_types/", kind=kind)
        if not r:
            raise AwxError(f"AWX has no '{kind}' credential type")
        return int(r[0]["id"])

    def organization(self, name: str) -> int:
        r = self._all("organizations/", name=name)
        if not r:
            raise AwxError(f"AWX organization '{name}' not found")
        return int(r[0]["id"])

    def upsert_machine_credential(self, name: str, org: str, inputs: dict, description: str = "") -> int:
        """Create or update a Machine credential (AWX encrypts the inputs; they are never readable back)."""
        body = {"name": name, "description": description, "credential_type": self.credential_type("ssh"),
                "organization": self.organization(org), "inputs": inputs}
        found = self._all("credentials/", name=name)
        if found:
            self._req("PATCH", f"credentials/{found[0]['id']}/", json={"inputs": inputs, "description": description})
            return int(found[0]["id"])
        return int(self._req("POST", "credentials/", json=body)["id"])

    def credential(self, name_or_id: str | int) -> dict | None:
        if str(name_or_id).isdigit():
            try:
                return self._req("GET", f"credentials/{name_or_id}/")
            except AwxError:
                return None
        r = self._all("credentials/", name=str(name_or_id))
        return r[0] if r else None
