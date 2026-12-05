"""ServiceNow Table API client. Identical for a real PDI and for the mock (ITSM_ADAPTER=pdi|mock)."""
from __future__ import annotations

from typing import Any

from mi.clients import Logged
from mi.config import settings


class ServiceNow:
    def __init__(self) -> None:
        self.c = Logged("servicenow", settings.snow_url, emulated=settings.itsm_adapter != "pdi",
                        auth=(settings.snow_user, settings.snow_password),
                        headers={"Accept": "application/json", "Content-Type": "application/json"})

    # -- reads (display values so references come back as names on a real PDI)
    def query(self, table: str, query: str, limit: int = 100, offset: int = 0, fields: str | None = None) -> list[dict]:
        params: dict[str, Any] = {"sysparm_query": query, "sysparm_limit": limit, "sysparm_offset": offset,
                                  "sysparm_display_value": "true", "sysparm_exclude_reference_link": "true"}
        if fields:
            params["sysparm_fields"] = fields
        r = self.c.request("GET", f"/api/now/table/{table}", params=params)
        r.raise_for_status()
        return r.json().get("result", [])

    def get(self, table: str, sys_id: str) -> dict:
        r = self.c.request("GET", f"/api/now/table/{table}/{sys_id}",
                           params={"sysparm_display_value": "true", "sysparm_exclude_reference_link": "true"})
        r.raise_for_status()
        return r.json()["result"]

    def find_one(self, table: str, query: str) -> dict | None:
        rows = self.query(table, query, limit=1)
        return rows[0] if rows else None

    # -- writes (accept display values for reference fields on a real PDI)
    def create(self, table: str, data: dict) -> dict:
        r = self.c.request("POST", f"/api/now/table/{table}", json=data,
                           params={"sysparm_input_display_value": "true"})
        r.raise_for_status()
        return r.json()["result"]

    def update(self, table: str, sys_id: str, data: dict) -> dict:
        r = self.c.request("PATCH", f"/api/now/table/{table}/{sys_id}", json=data,
                           params={"sysparm_input_display_value": "true"})
        r.raise_for_status()
        return r.json()["result"]

    def work_note(self, table: str, sys_id: str, note: str) -> None:
        self.update(table, sys_id, {"work_notes": f"[MI-AI] {note}"})

    def emergency_change(self, data: dict) -> dict:
        r = self.c.request("POST", "/api/sn_chg_rest/change/emergency", json=data)
        r.raise_for_status()
        res = r.json()["result"]
        # Change Management API returns {field: {value, display_value}} on a real instance
        return {k: (v.get("display_value") if isinstance(v, dict) else v) for k, v in res.items()}
