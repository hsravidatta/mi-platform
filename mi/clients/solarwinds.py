"""SolarWinds Orion (SWIS REST API) client: SWQL queries over Basic auth.

    POST {SOLARWINDS_URL}/SolarWinds/InformationService/v3/Json/Query   {"query": "...", "parameters": {...}}
Default port on a real Orion server is 17774 (https). Read-only: the platform never writes to SolarWinds.
"""
from __future__ import annotations

from mi.clients import Logged
from mi.config import settings

STATUS = {1: "Up", 2: "Down", 3: "Warning", 9: "Unmanaged", 12: "Unreachable", 14: "Critical"}
PATH = "/SolarWinds/InformationService/v3/Json/Query"


class SolarWinds:
    def __init__(self) -> None:
        emulated = any(h in settings.solarwinds_url for h in ("localhost", "mock-solarwinds", "127.0.0.1"))
        self.c = Logged("solarwinds", settings.solarwinds_url.rstrip("/"), emulated=emulated,
                        auth=(settings.solarwinds_user, settings.solarwinds_password), timeout=20,
                        headers={"Accept": "application/json"})

    def query(self, swql: str, params: dict | None = None) -> list[dict]:
        r = self.c.request("POST", PATH, json={"query": swql, "parameters": params or {}})
        if r.status_code == 401:
            raise RuntimeError("SolarWinds 401: wrong Orion user or password")
        if r.status_code >= 400:
            raise RuntimeError(f"SolarWinds HTTP {r.status_code}: {r.text[:200]}")
        return r.json().get("results", [])

    def nodes(self, only_problems: bool = False, name: str | None = None) -> list[dict]:
        q = ("SELECT NodeID, Caption, IPAddress, MachineType, Location, Status, StatusDescription, CPULoad, "
             "PercentMemoryUsed, ResponseTime, PercentLoss FROM Orion.Nodes")
        where, params = [], {}
        if only_problems:
            where.append("Status <> 1")
        if name:
            where.append("Caption LIKE @name")
            params["name"] = f"%{name}%"
        rows = self.query(q + (" WHERE " + " AND ".join(where) if where else ""), params)
        for r in rows:
            r["StatusText"] = STATUS.get(r.get("Status"), str(r.get("Status")))
        return rows

    def interfaces(self, node: str | None = None, busy_pct: float | None = None) -> list[dict]:
        q = ("SELECT InterfaceID, NodeID, Caption, Status, InPercentUtil, OutPercentUtil, InErrorsToday "
             "FROM Orion.NPM.Interfaces")
        rows = self.query(q)
        if node:
            rows = [r for r in rows if node.lower() in str(r.get("NodeCaption") or "").lower()]
        if busy_pct is not None:
            rows = [r for r in rows if max(r.get("InPercentUtil") or 0, r.get("OutPercentUtil") or 0) >= busy_pct]
        for r in rows:
            r["StatusText"] = STATUS.get(r.get("Status"), str(r.get("Status")))
        return rows

    def alerts(self) -> list[dict]:
        return self.query("SELECT AlertActiveID, AlertObjectID, Name, EntityCaption, Severity, TriggeredDateTime, "
                          "TriggeredMessage FROM Orion.AlertActive")
