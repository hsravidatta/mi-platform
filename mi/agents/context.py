"""Context agent: one context pack per major incident, built from ServiceNow and the monitoring platforms.

    impact     CMDB relationships, two hops out from the incident's CI   (ServiceNow ITOM module)
    changes    change records on the impacted CIs in the 72 h before     (ServiceNow Change module)
    problems   open problems / known errors on those CIs and services    (ServiceNow Problem module)
    alerts     OpsRamp, ServiceNow ITOM Health (em_alert), Dynatrace, AppDynamics on the impacted scope
    logs       Splunk errors on the impacted hosts
    history    similar past major incidents and knowledge articles

The Commander triages from it, the LOB agents receive it in their A2A request, the Comms agent writes from it and
the RCA cites it. It is rebuilt at triage and refreshed while the MI is open (every 10 minutes by the comms cadence
poller, or on demand from the MI's Context tab). Read-only: every call goes through the governed tool API.
"""
from __future__ import annotations

import datetime as dt
from typing import Any

from mi import db, events
from mi.config import settings
from mi.tools import registry

AGENT = "agent-context"
SQL = """
CREATE TABLE IF NOT EXISTS mi_context (
  incident TEXT PRIMARY KEY,
  version INT NOT NULL DEFAULT 1,
  body JSONB NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def init() -> None:
    db.q(SQL)


def _t(tool: str, args: dict, number: str) -> Any:
    try:
        return registry.call(AGENT, tool, args, incident=number)
    except Exception as exc:                      # a source being down never stops the pack: it is reported
        return {"_error": f"{type(exc).__name__}: {exc}"[:200]}


def _impact(ci: str, service: str, number: str) -> tuple[list[str], list[str]]:
    cis = {ci} if ci else set()
    services = {service} if service else set()
    if not (ci and settings.snow_mod_itom):
        return sorted(cis), sorted(services)
    rels = (_t("sn.cmdb.relationships", {"ci": ci}, number) or {}).get("relationships", [])
    parents = set()
    for r in rels:
        for name in (r.get("parent"), r.get("child")):
            if name:
                (services if name[0].isupper() else cis).add(name)
        if r.get("child") == ci and r.get("parent") and not r["parent"][0].isupper():
            parents.add(r["parent"])
    for c in list(cis):                           # second hop
        if c == ci:
            continue
        for r in (_t("sn.cmdb.relationships", {"ci": c}, number) or {}).get("relationships", []):
            if r.get("parent") and r["parent"][0].isupper():
                services.add(r["parent"])         # services that depend on the impacted CIs
            if c in parents and r.get("parent") == c and r.get("child"):
                cis.add(r["child"])               # the application's other dependencies (its jobs, hosts, DNS...)
    return sorted(c for c in cis if c), sorted(s for s in services if s)


def _ts(v) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(str(v).replace(" ", "T").replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except (ValueError, TypeError):
        return None


def _suspicious(chg: dict, start: dt.datetime) -> str | None:
    """Why a change deserves a look: implemented / ended in the 48 h before the incident, or an emergency change.
    Changes the MI platform raised itself (remediation of an MI) are never suspects."""
    if str(chg.get("short_description", "")).startswith("[INC"):
        return None
    for k in ("end", "start"):
        t = _ts(chg.get(k))
        if t and dt.timedelta(0) <= start - t <= dt.timedelta(hours=48):
            h = int((start - t).total_seconds() // 3600)
            return f"{'ended' if k == 'end' else 'started'} {h} h before the incident"
    if str(chg.get("type", "")).lower() == "emergency":
        return "emergency change"
    return None


def build(number: str) -> dict:
    inc = _t("sn.incident.get", {"number": number}, number) or {}
    row = db.q1("SELECT created_at FROM mi_incident WHERE number=%s", (number,))
    start = (row or {}).get("created_at") or dt.datetime.now(dt.timezone.utc)
    ci, service = inc.get("cmdb_ci", "") or "", inc.get("business_service", "") or ""
    cis, services = _impact(ci, service, number)
    errors: dict[str, str] = {}

    def keep(name: str, res: Any, key: str) -> list:
        if isinstance(res, dict) and res.get("_error"):
            errors[name] = res["_error"]
            return []
        return (res or {}).get(key, []) if isinstance(res, dict) else []

    changes = keep("ServiceNow Change", _t("sn.change.window", {"cis": cis, "hours": 72}, number), "changes") \
        if settings.snow_mod_change else []
    changes = [c for c in changes if not (_ts(c.get("created")) and _ts(c.get("created")) > start)]  # responses, not causes
    for c in changes:
        c["suspicious"] = _suspicious(c, start)
        if str(c.get("short_description", "")).startswith("[INC"):
            c["note"] = "raised by the MI platform for an earlier MI"
    changes.sort(key=lambda c: (c["suspicious"] is None, c.get("number") or ""))
    problems = keep("ServiceNow Problem", _t("sn.problem.open", {"cis": cis, "services": services}, number), "problems") \
        if settings.snow_mod_problem else []

    scope = set(cis) | set(services)
    ops = keep("OpsRamp", _t("opsramp.alerts", {"minutes": 60}, number), "alerts")
    ops_rel = [a for a in ops if a.get("resource") in scope or a.get("app") in scope] or ops[:10]
    itom = keep("ServiceNow ITOM", _t("sn.itom.alerts", {"cis": cis}, number), "alerts") if settings.snow_mod_itom else []
    dtp = keep("Dynatrace", _t("dynatrace.problems", {"minutes": 120}, number), "problems")
    dtp_rel = [p for p in dtp if scope & set((p.get("affected") or []) + (p.get("impacted") or []) + [p.get("root_cause")])]
    appd = []
    for svc in services[:3]:
        appd += keep("AppDynamics", _t("appd.violations", {"app": svc, "minutes": 60}, number), "violations")
    logs = []
    for host in [c for c in cis if not c[0].isupper()][:3]:
        res = _t("splunk.search", {"host": host, "minutes": 60, "limit": 5}, number)
        logs += [{**e, "query_host": host} for e in keep("Splunk", res, "events")]
    sim = _t("sn.history.similar", {"ci": ci}, number) if ci else {"incidents": [], "problems": []}
    symptoms = " ".join([inc.get("short_description", "")] + [a.get("subject", "") for a in ops_rel[:5]])
    kb = keep("Knowledge", _t("kb.search", {"q": symptoms}, number), "results")
    from mi import runtime as _rt
    ext = {}
    if _rt.get("kn_in_context") is not False:            # RAG agent / Confluence / SharePoint, with citations
        ext = _t("kb.ask", {"q": symptoms, "top_k": 4}, number)
        if isinstance(ext, dict) and ext.get("_error"):
            errors.append(f"Knowledge sources: {ext['_error']}")
            ext = {}

    body = {"incident": {"number": number, "short_description": inc.get("short_description"), "ci": ci, "service": service,
                         "priority": inc.get("priority"), "opened": start.isoformat()},
            "impacted_cis": cis, "impacted_services": services, "changes": changes[:15], "problems": problems[:10],
            "alerts": {"opsramp": ops_rel[:20], "itom": itom[:20], "dynatrace": dtp_rel[:10], "appdynamics": appd[:10]},
            "logs": logs[:15], "similar": sim if isinstance(sim, dict) and not sim.get("_error") else {"incidents": [], "problems": []},
            "kb": kb[:5], "knowledge": {"answer": ext.get("answer", ""), "results": (ext.get("results") or [])[:8],
                                        "sources": ext.get("sources") or {}}, "errors": errors, "built_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    body["headline"] = headline(body)
    prev = db.q1("SELECT version, body FROM mi_context WHERE incident=%s", (number,))
    ver = (prev["version"] + 1) if prev else 1
    db.q("INSERT INTO mi_context (incident, version, body, updated_at) VALUES (%s,%s,%s,now()) "
         "ON CONFLICT (incident) DO UPDATE SET version=EXCLUDED.version, body=EXCLUDED.body, updated_at=now()",
         (number, ver, db.j(body)))
    if not prev or prev["body"].get("headline") != body["headline"]:
        events.emit(number, AGENT, "context_updated", f"Context v{ver}: {body['headline']}",
                    evidence=[c["number"] for c in changes if c.get("suspicious")][:3])
    return {**body, "version": ver}


def headline(b: dict) -> str:
    a = b["alerts"]
    sus = [c for c in b["changes"] if c.get("suspicious")]
    parts = [f"{len(b['impacted_cis'])} CI(s), {len(b['impacted_services'])} service(s)",
             f"{len(b['changes'])} change(s) in 72 h" + (f" ({', '.join(c['number'] for c in sus[:2])} worth a look)" if sus else ""),
             f"{len(b['problems'])} open problem(s)",
             f"alerts: OpsRamp {len(a['opsramp'])}, ITOM {len(a['itom'])}, Dynatrace {len(a['dynatrace'])}, "
             f"AppDynamics {len(a['appdynamics'])}", f"{len(b['logs'])} Splunk error line(s)"]
    if b.get("errors"):
        parts.append("unavailable: " + ", ".join(b["errors"]))
    return " · ".join(parts)


def get(number: str) -> dict | None:
    r = db.q1("SELECT version, body, updated_at FROM mi_context WHERE incident=%s", (number,))
    return {**r["body"], "version": r["version"], "updated_at": r["updated_at"]} if r else None


def for_agents(number: str) -> dict:
    """The compact part LOB agents get in their A2A request."""
    c = get(number) or {}
    return {"changes": [{k: x.get(k) for k in ("number", "short_description", "ci", "type", "suspicious")}
                        for x in c.get("changes", [])][:8],
            "problems": [{k: x.get(k) for k in ("number", "short_description", "ci", "known_error")}
                         for x in c.get("problems", [])][:5],
            "dynatrace": c.get("alerts", {}).get("dynatrace", [])[:5]}
