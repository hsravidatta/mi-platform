"""ServiceNow Table API client. Identical for a real PDI and for the mock (ITSM_ADAPTER=pdi|mock)."""
from __future__ import annotations

from typing import Any

from mi.clients import Logged
from mi.config import settings


class SnError(RuntimeError):
    """A ServiceNow call failed; the message says why in plain words (shown in logs, Admin and health checks)."""


def explain(r) -> str:
    ctype = r.headers.get("content-type", "")
    body = r.text[:2000]
    if "hibernat" in body.lower():
        return "the instance is hibernating: wake it at developer.servicenow.com (Start building / Wake instance)"
    if r.status_code == 401:
        return ("401 not authenticated: wrong user or password, the account is locked, or it lacks 'web service "
                "access'. If the password has $ or # characters, set it in Admin → Connections instead of .env")
    if r.status_code == 403:
        return "403 forbidden: the user lacks a role/ACL for this table (needs itil; major_incident_manager for MIM)"
    if r.status_code == 404:
        return f"404 not found: {r.request.url.path} (plugin not active or table name wrong)"
    if r.status_code == 429:
        return "429 rate limited by the instance"
    if "json" not in ctype:
        return f"HTTP {r.status_code} returned {ctype or 'no content type'}, not JSON: wrong URL, SSO page or proxy page?"
    try:
        err = r.json().get("error") or {}
        return f"HTTP {r.status_code}: {err.get('message', '')} {err.get('detail', '') or ''}".strip()
    except Exception:
        return f"HTTP {r.status_code}"


def _ok(r):
    if r.status_code >= 400 or "json" not in r.headers.get("content-type", "") or "hibernat" in r.text[:2000].lower():
        raise SnError(explain(r))
    return r


def flatten(row: dict) -> dict:
    """sysparm_display_value=all → {field: display}; keeps raw UTC timestamps as _raw_<field>."""
    out = {}
    for k, v in row.items():
        if isinstance(v, dict) and "display_value" in v:
            out[k] = v.get("display_value")
            if k in ("sys_updated_on", "sys_created_on", "opened_at"):
                out[f"_raw_{k}"] = v.get("value")
        else:
            out[k] = v
    return out


class ServiceNow:
    def __init__(self) -> None:
        self.c = Logged("servicenow", settings.snow_url.rstrip("/"), emulated=settings.itsm_adapter != "pdi",
                        auth=(settings.snow_user, settings.snow_password), timeout=settings.snow_timeout,
                        headers={"Accept": "application/json", "Content-Type": "application/json"})

    # -- reads (display values so references come back as names on a real PDI)
    def query(self, table: str, query: str, limit: int = 100, offset: int = 0, fields: str | None = None,
              display: str = "true") -> list[dict]:
        params: dict[str, Any] = {"sysparm_query": query, "sysparm_limit": limit, "sysparm_offset": offset,
                                  "sysparm_display_value": display, "sysparm_exclude_reference_link": "true"}
        if fields:
            params["sysparm_fields"] = fields
        r = _ok(self.c.request("GET", f"/api/now/table/{table}", params=params))
        rows = r.json().get("result", [])
        return [flatten(x) for x in rows] if display == "all" else rows

    def get(self, table: str, sys_id: str) -> dict:
        r = self.c.request("GET", f"/api/now/table/{table}/{sys_id}",
                           params={"sysparm_display_value": "true", "sysparm_exclude_reference_link": "true"})
        _ok(r)
        return r.json()["result"]

    def find_one(self, table: str, query: str) -> dict | None:
        rows = self.query(table, query, limit=1)
        return rows[0] if rows else None

    # -- writes (accept display values for reference fields on a real PDI)
    def create(self, table: str, data: dict) -> dict:
        r = self.c.request("POST", f"/api/now/table/{table}", json=data,
                           params={"sysparm_input_display_value": "true"})
        _ok(r)
        return r.json()["result"]

    def update(self, table: str, sys_id: str, data: dict) -> dict:
        r = self.c.request("PATCH", f"/api/now/table/{table}/{sys_id}", json=data,
                           params={"sysparm_input_display_value": "true"})
        _ok(r)
        return r.json()["result"]

    # -- Attachment API
    def attach(self, table: str, sys_id: str, file_name: str, content_type: str, data: bytes) -> dict:
        r = self.c.request("POST", "/api/now/attachment/file", content=data,
                           params={"table_name": table, "table_sys_id": sys_id, "file_name": file_name},
                           headers={"Content-Type": content_type, "Accept": "application/json"})
        _ok(r)
        return r.json()["result"]

    def attachments(self, table: str, sys_id: str, file_name: str = "") -> list[dict]:
        q = f"table_name={table}^table_sys_id={sys_id}" + (f"^file_name={file_name}" if file_name else "")
        r = _ok(self.c.request("GET", "/api/now/attachment", params={"sysparm_query": q, "sysparm_limit": 50}))
        return r.json().get("result", [])

    def delete_attachment(self, sys_id: str) -> None:
        r = self.c.request("DELETE", f"/api/now/attachment/{sys_id}")
        if r.status_code not in (200, 204, 404):
            _ok(r)

    def work_note(self, table: str, sys_id: str, note: str) -> None:
        from mi import runtime
        self.update(table, sys_id, {"work_notes": f"[MI-AI] {runtime.brand(note)}"})

    def change(self, kind: str, data: dict, template: str = "") -> dict:
        """Change Management API: normal / emergency, or standard from a template (sys_id)."""
        path = f"/api/sn_chg_rest/change/standard/{template}" if kind == "standard" else f"/api/sn_chg_rest/change/{kind}"
        r = _ok(self.c.request("POST", path, json=data))
        res = r.json()["result"]
        return {k: (v.get("display_value") if isinstance(v, dict) else v) for k, v in res.items()}

    def emergency_change(self, data: dict) -> dict:
        r = _ok(self.c.request("POST", "/api/sn_chg_rest/change/emergency", json=data))
        res = r.json()["result"]
        # Change Management API returns {field: {value, display_value}} on a real instance
        return {k: (v.get("display_value") if isinstance(v, dict) else v) for k, v in res.items()}
