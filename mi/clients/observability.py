"""Read-only clients for the observability platforms: Dynatrace (Environment API v2), AppDynamics (Controller REST,
OAuth API client) and Splunk (REST search). The platform never writes to them."""
from __future__ import annotations

import time
from urllib.parse import quote

from mi.clients import Logged
from mi.config import settings

LOCAL = ("localhost", "127.0.0.1", "mock-observability")


def _emu(url: str) -> bool:
    return any(h in url for h in LOCAL)


class ObsError(RuntimeError):
    pass


def _check(r, product: str, auth_hint: str):
    if r.status_code in (401, 403):
        raise ObsError(f"{product} {r.status_code}: {auth_hint}")
    if r.status_code >= 400:
        raise ObsError(f"{product} HTTP {r.status_code}: {r.text[:200]}")
    return r.json()


class Dynatrace:
    def __init__(self) -> None:
        url = settings.dynatrace_url.rstrip("/")
        self.c = Logged("dynatrace", url, emulated=_emu(url), timeout=20,
                        headers={"Authorization": f"Api-Token {settings.dynatrace_token}", "Accept": "application/json"})

    def problems(self, minutes: int = 120, open_only: bool = True) -> list[dict]:
        p = {"from": f"now-{minutes}m", "pageSize": 50}
        if open_only:
            p["problemSelector"] = 'status("open")'
        j = _check(self.c.request("GET", "/api/v2/problems", params=p), "Dynatrace",
                   "the API token needs the problems.read scope")
        return [{"id": x.get("displayId"), "title": x.get("title"), "status": x.get("status"),
                 "severity": x.get("severityLevel"), "impact": x.get("impactLevel"),
                 "root_cause": (x.get("rootCauseEntity") or {}).get("name"),
                 "affected": [e.get("name") for e in x.get("affectedEntities", [])],
                 "impacted": [e.get("name") for e in x.get("impactedEntities", [])],
                 "zone": ", ".join(z.get("name", "") for z in x.get("managementZones", [])),
                 "start": x.get("startTime")} for x in j.get("problems", [])]

    def entities(self, selector: str = 'type("HOST")') -> list[dict]:
        j = _check(self.c.request("GET", "/api/v2/entities", params={"entitySelector": selector}), "Dynatrace",
                   "the API token needs the entities.read scope")
        return j.get("entities", [])


class AppDynamics:
    _tok: dict = {}

    def __init__(self) -> None:
        url = settings.appd_url.rstrip("/")
        self.c = Logged("appdynamics", url, emulated=_emu(url), timeout=20, headers={"Accept": "application/json"})

    def _token(self) -> str:
        t = AppDynamics._tok
        if t.get("v") and t.get("exp", 0) > time.time() + 30:
            return t["v"]
        r = self.c.request("POST", "/controller/api/oauth/access_token",
                           data={"grant_type": "client_credentials",
                                 "client_id": f"{settings.appd_client_id}@{settings.appd_account}",
                                 "client_secret": settings.appd_client_secret})
        j = _check(r, "AppDynamics", "check the API client name, account name and secret")
        t.update(v=j["access_token"], exp=time.time() + int(j.get("expires_in", 300)))
        return t["v"]

    def _get(self, path: str, **params) -> list | dict:
        r = self.c.request("GET", path, params={"output": "JSON", **params},
                           headers={"Authorization": f"Bearer {self._token()}"})
        return _check(r, "AppDynamics", "the API client needs a role with read access to the applications")

    def applications(self) -> list[dict]:
        return self._get("/controller/rest/applications")

    def violations(self, app: str | None = None, minutes: int = 60) -> list[dict]:
        apps = [app] if app else [a["name"] for a in self.applications()]
        out = []
        for name in apps:
            for v in self._get(f"/controller/rest/applications/{quote(name, safe='')}/problems/healthrule-violations",
                               **{"time-range-type": "BEFORE_NOW", "duration-in-mins": minutes}):
                out.append({"app": name, "rule": v.get("name"), "severity": v.get("severity"),
                            "status": v.get("incidentStatus"), "entity": (v.get("affectedEntityDefinition") or {}).get("name"),
                            "description": v.get("description"), "start": v.get("startTimeInMillis")})
        return out


class Splunk:
    def __init__(self) -> None:
        url = settings.splunk_url.rstrip("/")
        self.c = Logged("splunk", url, emulated=_emu(url), timeout=30,
                        headers={"Authorization": f"Bearer {settings.splunk_token}"})

    def info(self) -> dict:
        j = _check(self.c.request("GET", "/services/server/info", params={"output_mode": "json"}), "Splunk",
                   "use an authentication token (Settings → Tokens) with search rights")
        return (j.get("entry") or [{}])[0].get("content", {})

    def search(self, spl: str, earliest: str = "-60m", limit: int = 20) -> list[dict]:
        q = spl if spl.lstrip().startswith(("search ", "|")) else f"search {spl}"
        if "| head" not in q:
            q += f" | head {limit}"
        r = self.c.request("POST", "/services/search/jobs", data={"search": q, "exec_mode": "oneshot", "output_mode": "json",
                                                                  "earliest_time": earliest})
        j = _check(r, "Splunk", "the token's user needs the search capability on the index")
        return [{"time": x.get("_time"), "host": x.get("host"), "source": x.get("source"), "raw": x.get("_raw")}
                for x in j.get("results", [])]
