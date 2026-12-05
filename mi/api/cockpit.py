"""MI Cockpit read models: dashboard, agent fleet, MI workspace, history, reports, landscape.

Everything here is computed from the platform's own records (event log, approvals, war room, reports) plus live
probes (A2A agent cards, Temporal pollers, lab health). No numbers are typed in by hand.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import time

import httpx

from mi import access, db, landscape, warroom
from mi.config import settings

ACTIVE = "mode='mi' AND NOT historical AND stage NOT IN ('RESOLVED','REJECTED')"
STAGES = ["DETECTED", "QUALIFYING", "DECLARED", "INVESTIGATING", "MITIGATING", "MONITORING", "RESOLVED"]

INTERNAL = [
    # id, display name, role, autonomy, runs in
    ("mi-intake", "MI intake agent (ServiceNow)", "Watches ServiceNow for major incidents and starts one durable MI workflow per incident",
     "read-only (raises P1s from correlated alerts)", "worker + intake (Temporal ITSMSync)"),
    ("mi-commander", "MI Commander", "Single MI SPOC: triage, impact, proposes and runs the MI, merges findings", "orchestrates; no writes", "worker (Temporal)"),
    ("agent-runbook", "Runbook agent", "Finds the matching runbook, runs read-only diagnostics, proposes remediation", "read-only", "worker"),
    ("agent-summary", "Summary agent", "Versioned MI summary and exec updates (Teams, ServiceNow work notes)", "read-only", "worker"),
    ("agent-scribe", "War-room Scribe", "Tags SME messages (decision, action, impact, hypothesis); answers @mi", "read-only", "api"),
    ("agent-rca", "RCA agent", "Drafts the RCA/PIR report and raises the ServiceNow problem at resolution", "read-only + problem record", "worker"),
    ("svc-executor", "Executor", "The only component that writes: runs approved remediation steps", "write, approval-gated", "worker"),
]
FUNCTIONS = {
    "mi-intake": ["Reads every ServiceNow incident change every 5 seconds (Table API, watermark on sys_updated_on)",
                  "Sweeps all open major incidents every minute and at start-up: active P1s and anything proposed or "
                  "accepted in the MIM Workbench (query set in Admin → Integrations → ServiceNow)",
                  "Starts the MI workflow; skips the second declaration when ServiceNow already accepted the MI",
                  "Relays MIM Workbench accept/reject to the pending declaration; links related P2/P3s as children; "
                  "puts other P2s in watch mode",
                  "Raises a P1 in ServiceNow when OpsRamp alerts correlate and there is no MI yet",
                  "Keeps polling through ServiceNow outages (backs off) and reports the last error here"],
    "mi-commander": ["Single point of contact for every MI", "Triage: impact from CMDB, correlated alerts, similar past MIs",
                     "Selects investigating agents from the registry by their triggers", "Proposes and runs the MI "
                     "lifecycle in the editable workflow", "Merges findings into one hypothesis and remediation plan"],
    "agent-runbook": ["Finds the runbook that covers the incident's CIs", "Runs its read-only diagnostics",
                      "Proposes tiered remediation steps and verification checks"],
    "agent-summary": ["Versioned MI summary at each stage", "Exec update to Teams and ServiceNow work note",
                      "Includes war-room decisions and customer-impact notes"],
    "agent-scribe": ["Reads war-room messages (Cockpit, Teams channel, meeting transcripts)",
                     "Tags decisions, actions, customer impact, hypotheses", "Answers @mi questions"],
    "agent-rca": ["Drafts the RCA / PIR report at resolution", "Five whys, contributing factors, timeline, preventive actions",
                  "Raises the ServiceNow problem record"],
    "svc-executor": ["Runs approved remediation steps only", "Checks approval ID, tier and domain before each write"],
}
LOB_META = {"erp": ("ERP agent (SAP + Salesforce)", "ERP-SAP-Basis"), "network": ("Network agent", "Network-Ops"),
            "security": ("Security agent", "SecOps"), "cloud": ("Cloud agent", "Cloud-Platform")}


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _mins(a, b) -> float | None:
    return round((b - a).total_seconds() / 60, 1) if a and b else None


# ------------------------------------------------------------------ "now / next": what is the MI doing, who is it waiting for
def now_next(inc: dict, pending: list[dict], last: dict | None, awaiting_manual: bool) -> dict:
    stage = inc["stage"]
    if pending:
        p = pending[0]
        who = " or ".join(p.get("who_can") or ["MIM manager"])
        return {"state": "waiting_human", "headline": f"Approve: {p['title']}",
                "detail": f"{p['id']} · Tier {p['tier']} · {p.get('domain', '')} · {who} can approve or reject. The workflow is paused here "
                          f"(durably, in Temporal) and escalates if nobody answers."
                          + (f" Escalation level {p['escalation_level']}." if p["escalation_level"] else ""),
                "approval": p["id"]}
    if awaiting_manual:
        return {"state": "waiting_human", "headline": "Engineers are remediating in the war room",
                "detail": "No runbook matched, so the fix is human-led. The Scribe keeps capturing notes. When the "
                          "service is back, the MIM manager clicks “Mark resolved”.", "manual": True}
    doing = {
        "DETECTED": "Commander is triaging: impact from CMDB, correlated alerts, similar past incidents",
        "QUALIFYING": "Commander has proposed the MI and is waiting for the declaration decision",
        "DECLARED": "Opening the war room, inviting on-call SMEs, posting the first summary",
        "INVESTIGATING": "LOB agents (A2A) and the Runbook agent are investigating in parallel",
        "MITIGATING": "Executor is running approved remediation steps",
        "MONITORING": "Verifying recovery metrics before resolving",
        "RESOLVED": "Resolved. RCA agent drafts the report and raises the problem record",
        "WATCH": "Watching (P2): linked to a running MI or below MI criteria",
    }
    return {"state": "agents_working" if stage != "RESOLVED" else "done", "headline": doing.get(stage, stage),
            "detail": f"Last: {last['summary']}" if last else ""}


async def _wf_state(number: str) -> dict:
    try:
        from mi.api.app import temporal
        h = (await temporal()).get_workflow_handle(f"mi-{number}")
        return await asyncio.wait_for(h.query("state"), 3)
    except Exception:
        return {}


async def mi_card(inc: dict) -> dict:
    n = inc["number"]
    pend = [{**p, "domain": access.domain_of(p), "who_can": access.who_can_decide(p)} for p in db.q(
        "SELECT id, title, tier, escalation_level, created_at, step FROM mi_approval WHERE incident=%s AND status='pending' "
        "ORDER BY created_at", (n,))]
    last = db.q1("SELECT kind, actor, summary, ts FROM mi_event WHERE incident=%s ORDER BY id DESC LIMIT 1", (n,))
    st = await _wf_state(n)
    room = db.q1("SELECT count(*) FILTER (WHERE status='joined') AS joined, count(*) AS invited FROM mi_warroom_member "
                 "WHERE incident=%s", (n,))
    msgs = db.q1("SELECT count(*) AS n FROM mi_warroom_msg WHERE incident=%s AND source<>'agent'", (n,))["n"]
    kids = db.q1("SELECT count(*) AS n FROM mi_incident WHERE parent=%s", (n,))["n"]
    hyp = db.q1("SELECT summary, payload FROM mi_event WHERE incident=%s AND kind='hypothesis' ORDER BY id DESC LIMIT 1", (n,))
    if not hyp and inc.get("root_cause"):
        hyp = {"summary": inc["root_cause"], "payload": {}}
    return {**{k: inc[k] for k in ("number", "title", "priority", "stage", "service", "impacted_services", "created_at",
                                   "declared_at", "resolved_at")},
            "elapsed_min": _mins(inc["created_at"], inc.get("resolved_at") or _now()),
            "pending": pend, "last": last, "now": now_next(inc, pend, last, st.get("waiting_for_manual_resolution", False)),
            "awaiting_manual": st.get("waiting_for_manual_resolution", False), "paused": st.get("paused", False),
            "war_room": {**room, "messages": msgs}, "children": kids,
            "hypothesis": hyp["summary"] if hyp else None,
            "confidence": (hyp["payload"] or {}).get("confidence") if hyp else None,
            "stage_index": STAGES.index(inc["stage"]) if inc["stage"] in STAGES else 0}


# ------------------------------------------------------------------ agent fleet
_fleet_cache: dict = {"t": 0, "v": None}


async def _probe(lob: str, url: str) -> dict:
    t = time.time()
    try:
        async with httpx.AsyncClient(timeout=2.5) as c:
            r = await c.get(f"{url}/.well-known/agent-card.json")
            r.raise_for_status()
            card = r.json()
        return {"health": "up", "latency_ms": int((time.time() - t) * 1000), "card": card}
    except Exception as exc:
        return {"health": "down", "latency_ms": None, "error": type(exc).__name__, "card": {}}


async def _pollers() -> dict:
    try:
        from temporalio.api.enums.v1 import TaskQueueType
        from temporalio.api.taskqueue.v1 import TaskQueue
        from temporalio.api.workflowservice.v1 import DescribeTaskQueueRequest

        from mi.api.app import temporal
        c = await temporal()
        out = {}
        for name, typ in (("workflow", TaskQueueType.TASK_QUEUE_TYPE_WORKFLOW), ("activity", TaskQueueType.TASK_QUEUE_TYPE_ACTIVITY)):
            r = await asyncio.wait_for(c.workflow_service.describe_task_queue(DescribeTaskQueueRequest(
                namespace=settings.temporal_namespace, task_queue=TaskQueue(name=settings.task_queue), task_queue_type=typ)), 3)
            out[name] = len({p.identity for p in r.pollers})
        return {"ok": True, **out}
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}


def intake_status() -> dict:
    """What the MI intake agent (ITSMSync + intake router) last did, from Redis."""
    import json as _json

    import redis as _redis
    try:
        h = _redis.Redis.from_url(settings.redis_url, decode_responses=True).hgetall("itsm:intake")
    except Exception:
        h = {}
    out = {"last_poll": h.get("last_poll"), "last_sweep": h.get("last_sweep"), "changed": int(h.get("changed") or 0),
           "open_mis": int(h.get("open_mis") or 0), "watermark": h.get("watermark"), "error": h.get("error") or "",
           "open_mi_numbers": _json.loads(h["open_mi_numbers"]) if h.get("open_mi_numbers") else [],
           "query": settings.snow_mi_query}
    age = None
    if out["last_poll"]:
        age = (_now() - dt.datetime.fromisoformat(out["last_poll"])).total_seconds()
    out["age_s"] = round(age) if age is not None else None
    out["state"] = ("never" if age is None else "failing" if h.get("ok") == "0" else "stalled" if age > 120 else "ok")
    return out


async def agents() -> dict:
    if _fleet_cache["v"] and time.time() - _fleet_cache["t"] < 8:
        return _fleet_cache["v"]
    from mi import workflowdef
    from mi.agents import registry as agent_registry
    regs = agent_registry.agents()
    wf = workflowdef.active()
    probes = await asyncio.gather(*[_probe(a["id"], a["url"].rstrip("/")) for a in regs], _pollers())
    pollers = probes[-1]
    stats = {r["actor"]: r for r in db.q(
        "SELECT actor, count(*) FILTER (WHERE ts > now() - interval '24 hours') AS events_24h, max(ts) AS last_ts, "
        "(array_agg(incident ORDER BY id DESC) FILTER (WHERE incident IS NOT NULL))[1] AS last_incident, "
        "(array_agg(summary ORDER BY id DESC))[1] AS last_summary FROM mi_event WHERE actor_type<>'human' GROUP BY actor")}
    tools = {r["agent"]: r for r in db.q(
        "SELECT agent, count(*) AS calls_24h, count(*) FILTER (WHERE NOT allowed) AS denied_24h, "
        "round(avg(latency_ms)) AS avg_ms, max(ts) AS last_ts FROM mi_tool_call WHERE ts > now() - interval '24 hours' GROUP BY agent")}
    active = {r["number"] for r in db.q(f"SELECT number FROM mi_incident WHERE {ACTIVE}")}

    def activity(aid: str) -> dict:
        s, t = stats.get(aid, {}), tools.get(aid, {})
        last = max([x for x in (s.get("last_ts"), t.get("last_ts")) if x], default=None)
        busy = bool(last and (_now() - last).total_seconds() < 90 and s.get("last_incident") in active)
        return {"status": "busy" if busy else "idle", "current_incident": s.get("last_incident") if busy else None,
                "last_seen": last, "last_action": s.get("last_summary"), "events_24h": s.get("events_24h", 0),
                "tool_calls_24h": t.get("calls_24h", 0), "denied_24h": t.get("denied_24h", 0), "avg_tool_ms": t.get("avg_ms")}

    fleet = []
    worker_up = pollers.get("ok") and pollers.get("activity", 0) > 0
    intake = intake_status()
    for aid, name, role, autonomy, runs in INTERNAL:
        health = "up" if (runs == "api" or worker_up) else "down"
        extra = {}
        if aid == "mi-intake":
            if intake["state"] in ("failing", "stalled", "never"):
                health = "down"
            extra = {"intake": intake}
        fleet.append({"id": aid, "name": name, "kind": "platform", "owner": "MI platform team", "role": role,
                      "functions": FUNCTIONS.get(aid, []), "in_workflow": True, "enabled": True, "hosting": "platform",
                      "autonomy": autonomy, "runs_in": runs, "health": health, "protocol": "in-process",
                      "version": "0.3.0", **activity(aid), **extra})
    for a, p in zip(regs, probes[:-1]):
        card = p.get("card") or a.get("card") or {}
        in_wf = a["enabled"] and workflowdef.agent_enabled(wf, a["id"])
        fleet.append({"id": f"agent-{a['id']}", "name": a["name"] or card.get("name"), "kind": "LOB (A2A)",
                      "owner": a["owner"], "role": a["description"] or card.get("description") or "",
                      "functions": a["functions"], "autonomy": "read-only",
                      "runs_in": f"repo {a['repo']}" if a["hosting"] == "platform-repo" else "external (registered)",
                      "hosting": a["hosting"], "enabled": a["enabled"], "in_workflow": in_wf,
                      "health": p["health"] if a["enabled"] else "disabled", "latency_ms": p["latency_ms"],
                      "endpoint": a["url"].rstrip("/"), "protocol": "A2A JSON-RPC", "version": card.get("version"),
                      "skills": [s.get("name") for s in card.get("skills", [])], "triggers": a["triggers"],
                      "tools": a["tools"], **activity(f"agent-{a['id']}")})
    v = {"agents": fleet, "workers": pollers, "workflow_version": wf["version"],
         "total": sum(1 for a in fleet if a["health"] != "disabled"), "up": sum(1 for a in fleet if a["health"] == "up"),
         "busy": sum(1 for a in fleet if a["status"] == "busy")}
    _fleet_cache.update(t=time.time(), v=v)
    return v


# ------------------------------------------------------------------ dashboard
async def dashboard() -> dict:
    active = db.q(f"SELECT * FROM mi_incident WHERE {ACTIVE} ORDER BY priority, created_at")
    cards = await asyncio.gather(*[mi_card(i) for i in active])
    watch = db.q("SELECT number, title, priority, stage, parent FROM mi_incident WHERE mode IN ('watch') AND NOT historical "
                 "AND stage NOT IN ('RESOLVED','REJECTED') ORDER BY created_at DESC LIMIT 10")
    resolved = db.q("SELECT number, title, priority, impacted_services, service, created_at, declared_at, resolved_at, "
                    "root_cause, historical FROM mi_incident WHERE mode='mi' AND stage='RESOLVED' AND resolved_at IS NOT NULL "
                    "ORDER BY resolved_at DESC")
    last90 = [r for r in resolved if r["resolved_at"] > _now() - dt.timedelta(days=90)]
    dur = sorted(_mins(r["created_at"], r["resolved_at"]) for r in last90)
    ttd = sorted(x for x in (_mins(r["created_at"], r["declared_at"]) for r in last90) if x is not None)
    med = lambda xs: xs[len(xs) // 2] if xs else None  # noqa: E731
    weeks = []
    start = (_now() - dt.timedelta(weeks=12)).date()
    for w in range(12):
        a = start + dt.timedelta(weeks=w)
        b = a + dt.timedelta(weeks=1)
        rows = [r for r in resolved if a <= r["created_at"].date() < b]
        weeks.append({"week": a.isoformat(), "p1": sum(1 for r in rows if r["priority"] == 1),
                      "p2": sum(1 for r in rows if r["priority"] == 2), "total": len(rows)})
    pend = db.q1("SELECT count(*) AS n FROM mi_approval WHERE status='pending'")["n"]
    ag = await agents()
    ls = await asyncio.to_thread(landscape.snapshot)
    auto = db.q1("SELECT count(*) AS n FROM mi_report r JOIN mi_incident i ON i.number=r.incident WHERE NOT i.historical")["n"]
    return {
        "kpis": {"active_mis": len(active), "active_p1": sum(1 for a in active if a["priority"] == 1),
                 "pending_approvals": pend, "watching": len(watch),
                 "agents_up": ag["up"], "agents_total": ag["total"], "agents_busy": ag["busy"],
                 "mis_90d": len(last90), "mttr_median_min": med(dur), "time_to_declare_median_min": med(ttd),
                 "rca_drafted_by_agent": auto,
                 "landscape_issues": ls["counts"]["critical"] + ls["counts"]["warning"], "landscape_total": ls["total"]},
        "active": cards, "watch": watch,
        "recent": [{**{k: r[k] for k in ("number", "title", "priority", "root_cause", "historical", "resolved_at")},
                    "services": r["impacted_services"] or [r["service"]],
                    "duration_min": _mins(r["created_at"], r["resolved_at"])} for r in resolved[:8]],
        "trend": weeks, "agents": ag,
        "landscape": {k: ls[k] for k in ("total", "counts", "families", "sap_total", "salesforce_total")},
        "landscape_hot": [s for s in ls["systems"] if s["status"] in ("critical", "warning")][:8],
    }


# ------------------------------------------------------------------ MI workspace
async def workspace(number: str) -> dict | None:
    inc = db.q1("SELECT * FROM mi_incident WHERE number=%s", (number,))
    if not inc:
        return None
    card = await mi_card(inc)
    ev = db.q("SELECT * FROM mi_event WHERE incident=%s ORDER BY id", (number,))
    appr = [{**a, "domain": access.domain_of(a), "who_can": access.who_can_decide(a)}
            for a in db.q("SELECT * FROM mi_approval WHERE incident=%s ORDER BY created_at", (number,))]
    summ = db.q1("SELECT body, version FROM mi_summary WHERE incident=%s ORDER BY version DESC LIMIT 1", (number,))
    findings = [e for e in ev if e["kind"] in ("finding", "diagnostic", "runbook_match", "hypothesis")]
    executed = {(e["payload"] or {}).get("step") or e["summary"].split(" ")[0]: e for e in ev if e["kind"] == "action_executed"}
    plan = []
    for a in appr:
        if a["id"].endswith("-declare"):
            continue
        sid = (a["step"] or {}).get("id") or a["id"].split("-")[-1]
        ex = executed.get(sid)
        plan.append({"id": sid, "approval": a["id"], "title": a["title"], "tier": a["tier"], "change": a["change_number"],
                     "approval_status": a["status"], "decided_by": a["decided_by"],
                     "status": "done" if ex else ("awaiting approval" if a["status"] == "pending" else
                                                  "skipped" if a["status"] == "rejected" else "running"),
                     "result": ex["summary"] if ex else None})
    kids = db.q("SELECT number, title, priority, stage FROM mi_incident WHERE parent=%s ORDER BY number", (number,))
    rep = db.q1("SELECT body FROM mi_report WHERE incident=%s", (number,))
    return {"incident": {**inc, **card}, "events": ev, "approvals": appr, "summary": summ["body"] if summ else None,
            "findings": findings, "plan": plan, "children": kids, "stages": STAGES,
            "war_room": {"members": warroom.members(number), "messages": warroom.messages(number)[-200:],
                         "captured": warroom.captured(number)},
            "report": rep["body"] if rep else None}


def history(q: str = "") -> list[dict]:
    rows = db.q("SELECT i.number, i.title, i.priority, i.impacted_services, i.service, i.created_at, i.declared_at, "
                "i.resolved_at, i.root_cause, i.historical, (r.incident IS NOT NULL) AS has_report "
                "FROM mi_incident i LEFT JOIN mi_report r ON r.incident=i.number "
                "WHERE i.mode='mi' AND i.stage IN ('RESOLVED','REJECTED') ORDER BY i.created_at DESC")
    out = []
    for r in rows:
        if q and q.lower() not in " ".join(str(v) for v in r.values()).lower():
            continue
        out.append({**r, "services": r["impacted_services"] or [r["service"]],
                    "duration_min": _mins(r["created_at"], r["resolved_at"])})
    return out
