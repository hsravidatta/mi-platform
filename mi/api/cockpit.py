"""MI Cockpit read models: dashboard, agent fleet, MI workspace, history, reports.

Everything here is computed from the platform's own records (event log, approvals, war room, reports) plus live
probes (A2A agent cards, Temporal pollers, lab health). No numbers are typed in by hand.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import time

import httpx

from mi import access, db, warroom
from mi.config import settings

ACTIVE = "mode='mi' AND NOT historical AND stage NOT IN ('RESOLVED','REJECTED')"
STAGES = ["DETECTED", "QUALIFYING", "DECLARED", "INVESTIGATING", "MITIGATING", "MONITORING", "RESOLVED"]

INTERNAL = [
    # id, display name, role, autonomy, runs in
    ("mi-intake", "MI intake agent (ServiceNow)", "Watches ServiceNow for major incidents and starts one durable MI workflow per incident",
     "read-only (raises P1s from correlated alerts)", "worker + intake (Temporal ITSMSync)"),
    ("agent-context", "Context agent", "One context pack per MI: CMDB impact, changes, problems, alerts from every source, Splunk errors", "read-only", "worker"),
    ("mi-commander", "MI Commander", "Single MI SPOC: triage from the context pack, proposes and runs the MI, merges findings", "orchestrates; no writes", "worker (Temporal)"),
    ("agent-comms", "Comms agent", "War-room and executive updates on a cadence and at milestones, approved by the MI owner", "drafts only; humans post", "worker (CommsWorkflow)"),
    ("agent-runbook", "Runbook agent", "Finds the matching runbook, runs read-only diagnostics, proposes remediation", "read-only", "worker"),
    ("agent-summary", "Summary agent", "Versioned MI summary: the facts the Comms agent writes from", "read-only", "worker"),
    ("agent-warroom-action", "War-room Action agent", "Reads war-room messages (Cockpit and Teams) and proposes the next step to the MI owner: resolve, monitoring, remediation, update, bring in a team", "proposes only; the owner confirms", "api"),
    ("agent-scribe", "War-room Scribe", "Tags SME messages (decision, action, impact, hypothesis); answers @mi", "read-only", "api"),
    ("agent-rca", "RCA agent", "Drafts the RCA/PIR report and raises the ServiceNow problem at resolution", "read-only + problem record", "worker"),
    ("agent-task", "Task agent", "Runs workflow agent steps from their skills: the skill's checks with the tools granted to the step, then a report", "read-only (granted tools only)", "worker"),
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
    "agent-warroom-action": ["'Ticket can be closed', 'service restored', 'users confirm' → proposes Mark resolved with the note prefilled",
                             "'Restarted', 'rolled back', 'failed over' → proposes Monitoring (or moves there itself if an admin allows it)",
                             "'Please restart …', 'can we roll back' → proposes a remediation action: it runs only through an approved step",
                             "'Update the execs' → asks the Comms agent for a draft; 'need a DBA / network' → proposes inviting that on-call team",
                             "Acknowledges in the war room; never resolves or changes anything without the owner"],
    "agent-context": ["CMDB impact two hops out from the incident's CI (ServiceNow ITOM)",
                      "Changes on the impacted CIs in the 72 h before; flags emergency changes and those within 24 h",
                      "Open problems and known errors on the impacted CIs and services",
                      "Alerts from OpsRamp, ServiceNow ITOM Health, Dynatrace and AppDynamics on the impacted scope",
                      "Splunk errors on the impacted hosts; similar past MIs and knowledge articles",
                      "Feeds triage, the investigating agents (in their A2A request), the Comms agent and the RCA",
                      "Refreshed every 10 minutes while the MI is open, or on demand"],
    "agent-comms": ["Initial notification within 15 minutes of declaration",
                    "Then every 30 minutes or at each milestone (cause identified, fix approved, fix applied, "
                    "recovering, resolved), whichever comes first; a final update after resolution",
                    "Two texts from the same facts: technical for the war room, business for executives",
                    "The MI owner approves and may edit; MIM managers can push an update at any time",
                    "Posts to the war-room and exec Teams channels and as a ServiceNow work note",
                    "Reminds the owner when an update is due; cadence is set on the Workflow page"],
    "agent-summary": ["Versioned MI summary at each stage", "Exec update to Teams and ServiceNow work note",
                      "Includes war-room decisions and customer-impact notes"],
    "agent-scribe": ["Reads war-room messages (Cockpit, Teams channel, meeting transcripts)",
                     "Tags decisions, actions, customer impact, hypotheses", "Answers @mi questions"],
    "agent-rca": ["Drafts the RCA / PIR report at resolution", "Five whys, contributing factors, timeline, preventive actions",
                  "Raises the ServiceNow problem record"],
    "agent-task": ["Runs the agent steps a workflow admin adds with the Task agent (Workflow page)",
                   "Follows the step's skills: runs each skill's checks through the governed tool API",
                   "Can only use the tools granted to the step (and needed by its skills), for that incident only",
                   "Writes a report from the results (LLM optional); never changes anything"],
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
    """Live workflow state (one MI only: the workspace). Lists never query Temporal: they read the database."""
    try:
        from mi.api.app import temporal
        h = (await temporal()).get_workflow_handle(f"mi-{number}")
        return await asyncio.wait_for(h.query("state"), 3)
    except Exception:
        return {}


def _latest(numbers: list[str], kinds: tuple[str, ...]) -> dict[str, dict]:
    if not numbers:
        return {}
    return {r["incident"]: r for r in db.q(
        "SELECT DISTINCT ON (incident) incident, kind, actor, summary, ts, payload FROM mi_event "
        "WHERE incident = ANY(%s) AND kind = ANY(%s) ORDER BY incident, id DESC", (numbers, list(kinds)))}


def cards_for(rows: list[dict]) -> list[dict]:
    """Card data for many MIs with a fixed number of queries (not per MI), so 25+ MIs stay fast.
    awaiting_manual / paused / resolve_error come from events, not from Temporal queries."""
    nums = [r["number"] for r in rows]
    if not nums:
        return []
    pend: dict[str, list] = {}
    for p in db.q("SELECT incident, id, title, tier, escalation_level, created_at, step FROM mi_approval "
                  "WHERE status='pending' AND incident = ANY(%s) ORDER BY created_at", (nums,)):
        pend.setdefault(p["incident"], []).append({**p, "domain": access.domain_of(p), "who_can": access.who_can_decide(p)})
    last = {r["incident"]: r for r in db.q(
        "SELECT DISTINCT ON (incident) incident, kind, actor, summary, ts FROM mi_event WHERE incident = ANY(%s) "
        "ORDER BY incident, id DESC", (nums,))}
    manual = _latest(nums, ("awaiting_manual", "manual_resolution", "resolved"))
    rfail = _latest(nums, ("resolve_failed", "resolved"))
    paused = _latest(nums, ("override",))
    hyp = _latest(nums, ("hypothesis",))
    room = {r["incident"]: r for r in db.q(
        "SELECT incident, count(*) FILTER (WHERE status='joined') AS joined, count(*) AS invited FROM mi_warroom_member "
        "WHERE incident = ANY(%s) GROUP BY incident", (nums,))}
    msgs = {r["incident"]: r["n"] for r in db.q(
        "SELECT incident, count(*) AS n FROM mi_warroom_msg WHERE incident = ANY(%s) AND source<>'agent' GROUP BY incident", (nums,))}
    comms_p = {r["incident"]: r for r in db.q(
        "SELECT DISTINCT ON (incident) incident, id, kind, due_at, stale FROM mi_comms WHERE status='pending' "
        "AND incident = ANY(%s) ORDER BY incident, id DESC", (nums,))}
    kids = {r["parent"]: r["n"] for r in db.q(
        "SELECT parent, count(*) AS n FROM mi_incident WHERE parent = ANY(%s) GROUP BY parent", (nums,))}
    out = []
    for inc in rows:
        n = inc["number"]
        p, lst = pend.get(n, []), last.get(n)
        awaiting = (manual.get(n) or {}).get("kind") == "awaiting_manual" and inc["stage"] != "RESOLVED"
        rf = rfail.get(n)
        resolve_error = rf["summary"] if rf and rf["kind"] == "resolve_failed" and inc["stage"] != "RESOLVED" else None
        is_paused = bool(paused.get(n) and "'pause'" in paused[n]["summary"])
        h = hyp.get(n) or ({"summary": inc["root_cause"], "payload": {}} if inc.get("root_cause") else None)
        now = now_next(inc, p, lst, awaiting)
        if resolve_error and not p:
            now = {"state": "waiting_human", "headline": "Couldn't resolve in ServiceNow", "detail": resolve_error,
                   "resolve_error": True}
        out.append({**{k: inc.get(k) for k in ("number", "title", "priority", "stage", "service", "impacted_services",
                                               "created_at", "declared_at", "resolved_at", "owner", "owner_name", "owned_at")},
                    "elapsed_min": _mins(inc["created_at"], inc.get("resolved_at") or _now()),
                    "pending": p, "last": lst, "now": now, "awaiting_manual": awaiting, "paused": is_paused,
                    "resolve_error": resolve_error, "comms_pending": comms_p.get(n),
                    "war_room": {"joined": (room.get(n) or {}).get("joined", 0), "invited": (room.get(n) or {}).get("invited", 0),
                                 "messages": msgs.get(n, 0)},
                    "children": kids.get(n, 0), "hypothesis": h["summary"] if h else None,
                    "confidence": (h.get("payload") or {}).get("confidence") if h else None,
                    "stage_index": STAGES.index(inc["stage"]) if inc["stage"] in STAGES else 0})
    return out


async def mi_card(inc: dict) -> dict:
    return (await asyncio.to_thread(cards_for, [inc]))[0]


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
    regs, wf = await asyncio.to_thread(lambda: (agent_registry.agents(), workflowdef.active()))
    probes = await asyncio.gather(*[_probe(a["id"], a["url"].rstrip("/")) for a in regs], _pollers())
    pollers = probes[-1]
    def _stats():
        st = {r["actor"]: r for r in db.q(
            "SELECT actor, count(*) FILTER (WHERE ts > now() - interval '24 hours') AS events_24h, max(ts) AS last_ts, "
            "(array_agg(incident ORDER BY id DESC) FILTER (WHERE incident IS NOT NULL))[1] AS last_incident, "
            "(array_agg(summary ORDER BY id DESC))[1] AS last_summary FROM mi_event "
            "WHERE actor_type<>'human' AND ts > now() - interval '7 days' GROUP BY actor")}
        tl = {r["agent"]: r for r in db.q(
            "SELECT agent, count(*) AS calls_24h, count(*) FILTER (WHERE NOT allowed) AS denied_24h, "
            "round(avg(latency_ms)) AS avg_ms, max(ts) AS last_ts FROM mi_tool_call WHERE ts > now() - interval '24 hours' GROUP BY agent")}
        ac = {r["number"] for r in db.q(f"SELECT number FROM mi_incident WHERE {ACTIVE}")}
        return st, tl, ac
    stats, tools, active = await asyncio.to_thread(_stats)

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
_dash_cache: dict = {"t": 0.0, "v": None}
_dash_lock = asyncio.Lock()


async def dashboard() -> dict:
    """Shared by every viewer and cached for 3 s: a burst of events or many open browsers costs one computation."""
    if _dash_cache["v"] is not None and time.time() - _dash_cache["t"] < 3:
        return _dash_cache["v"]
    async with _dash_lock:
        if _dash_cache["v"] is not None and time.time() - _dash_cache["t"] < 3:
            return _dash_cache["v"]
        ag = await agents()
        v = await asyncio.to_thread(_dashboard_db, ag)
        _dash_cache.update(t=time.time(), v=v)
        return v


def _dash_cards() -> int:
    try:
        from mi import runtime
        return max(3, int(runtime.get("dash_cards") or 12))
    except Exception:
        return 12


def _dashboard_db(ag: dict) -> dict:
    """Built for hundreds of running MIs: counts and the stage × priority matrix are SQL aggregates; full cards are
    built only for a bounded set (P1s first, then any with a pending approval). Each viewer's own MIs are added per
    request by my_cards()."""
    agg = db.q1(f"SELECT count(*) AS n, count(*) FILTER (WHERE priority=1) AS p1, count(*) FILTER (WHERE owner IS NULL) AS unowned, "
                f"count(*) FILTER (WHERE number IN (SELECT incident FROM mi_approval WHERE status='pending')) AS deciding "
                f"FROM mi_incident WHERE {ACTIVE}") or {}
    matrix = db.q(f"SELECT stage, priority, count(*) AS n FROM mi_incident WHERE {ACTIVE} GROUP BY 1, 2")
    top = db.q(f"SELECT * FROM mi_incident WHERE {ACTIVE} ORDER BY (number IN (SELECT incident FROM mi_approval "
               f"WHERE status='pending')) DESC, priority, created_at DESC LIMIT %s", (_dash_cards(),))
    cards = cards_for(top)
    watch = db.q("SELECT number, title, priority, stage, parent FROM mi_incident WHERE mode IN ('watch') AND NOT historical "
                 "AND stage NOT IN ('RESOLVED','REJECTED') ORDER BY created_at DESC LIMIT 10")
    nwatch = (db.q1("SELECT count(*) AS n FROM mi_incident WHERE mode='watch' AND NOT historical "
                    "AND stage NOT IN ('RESOLVED','REJECTED')") or {"n": 0})["n"]
    stats = db.q1("SELECT count(*) AS n, percentile_disc(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM resolved_at-created_at)/60) AS mttr, "
                  "percentile_disc(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM declared_at-created_at)/60) "
                  "FILTER (WHERE declared_at IS NOT NULL) AS ttd FROM mi_incident WHERE mode='mi' AND stage='RESOLVED' "
                  "AND resolved_at > now() - interval '90 days'") or {}
    start = (_now() - dt.timedelta(weeks=12)).date()
    wk = {str(r["w"]): r for r in db.q(
        "SELECT ((created_at::date - %(s)s::date) / 7) AS w, count(*) FILTER (WHERE priority=1) AS p1, "
        "count(*) FILTER (WHERE priority=2) AS p2, count(*) AS total FROM mi_incident WHERE mode='mi' AND stage='RESOLVED' "
        "AND resolved_at IS NOT NULL AND created_at::date >= %(s)s::date GROUP BY 1", {"s": start})}
    weeks = [{"week": (start + dt.timedelta(weeks=w)).isoformat(), "p1": wk.get(str(w), {}).get("p1", 0),
              "p2": wk.get(str(w), {}).get("p2", 0), "total": wk.get(str(w), {}).get("total", 0)} for w in range(12)]
    recent = db.q("SELECT number, title, priority, impacted_services, service, created_at, resolved_at, root_cause, historical "
                  "FROM mi_incident WHERE mode='mi' AND stage='RESOLVED' AND resolved_at IS NOT NULL ORDER BY resolved_at DESC LIMIT 8")
    pend = db.q1("SELECT count(*) AS n FROM mi_approval WHERE status='pending'")["n"]
    auto = db.q1("SELECT count(*) AS n FROM mi_report r JOIN mi_incident i ON i.number=r.incident WHERE NOT i.historical")["n"]
    num = lambda v: None if v is None else round(float(v))  # noqa: E731
    return {
        "kpis": {"active_mis": agg.get("n", 0), "active_p1": agg.get("p1", 0), "unowned": agg.get("unowned", 0),
                 "deciding": agg.get("deciding", 0), "pending_approvals": pend, "watching": nwatch,
                 "agents_up": ag["up"], "agents_total": ag["total"], "agents_busy": ag["busy"],
                 "mis_90d": stats.get("n", 0), "mttr_median_min": num(stats.get("mttr")),
                 "time_to_declare_median_min": num(stats.get("ttd")), "rca_drafted_by_agent": auto},
        "matrix": [{"stage": m["stage"], "priority": m["priority"], "n": m["n"]} for m in matrix],
        "active": cards, "active_truncated": agg.get("n", 0) > len(cards), "watch": watch,
        "recent": [{**{k: r[k] for k in ("number", "title", "priority", "root_cause", "historical", "resolved_at")},
                    "services": r["impacted_services"] or [r["service"]],
                    "duration_min": _mins(r["created_at"], r["resolved_at"])} for r in recent],
        "trend": weeks, "agents": ag,
    }


def my_cards(login: str, limit: int = 6) -> dict:
    """The viewer's own running MIs (cheap: indexed by owner) for the dashboard's 'yours first' list."""
    rows = db.q(f"SELECT * FROM mi_incident WHERE {ACTIVE} AND owner=%s ORDER BY priority, created_at DESC LIMIT %s",
                (login, limit))
    n = (db.q1(f"SELECT count(*) AS n FROM mi_incident WHERE {ACTIVE} AND owner=%s", (login,)) or {"n": 0})["n"]
    return {"cards": cards_for(rows), "count": n}


# ------------------------------------------------------------------ MI workspace
async def _wf_status(number: str) -> str | None:
    """RUNNING / COMPLETED / FAILED / TERMINATED / ... of the MI workflow, or None if there is none."""
    try:
        from mi.api.app import temporal
        d = await asyncio.wait_for((await temporal()).get_workflow_handle(f"mi-{number}").describe(), 3)
        return d.status.name if d.status else None
    except Exception:
        return None


async def wf_failure(number: str) -> dict | None:
    """Why the MI workflow stopped: the failing step and its error (from the workflow history)."""
    try:
        from mi.api.app import temporal
        from temporalio.api.enums.v1 import EventType
        h = await asyncio.wait_for((await temporal()).get_workflow_handle(f"mi-{number}").fetch_history(), 5)
        ev = {e.event_id: e for e in h.events}
        step, msg = "", ""
        for e in reversed(h.events):
            if e.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_FAILED:
                f = e.workflow_execution_failed_event_attributes.failure
                msg = f.message
                while f.HasField("cause"):
                    f = f.cause
                    msg = f.message or msg
            if e.event_type in (EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED, EventType.EVENT_TYPE_ACTIVITY_TASK_TIMED_OUT):
                a = (e.activity_task_failed_event_attributes if e.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED
                     else e.activity_task_timed_out_event_attributes)
                sch = ev.get(a.scheduled_event_id)
                step = sch.activity_task_scheduled_event_attributes.activity_type.name if sch else ""
                if e.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED and a.failure.message:
                    msg = a.failure.message
                    f = a.failure
                    while f.HasField("cause"):
                        f = f.cause
                        msg = f.message or msg
                elif not msg:
                    msg = "the step timed out"
                break
        return {"step": step, "message": (msg or "")[:400]}
    except Exception:
        return None


async def workspace(number: str) -> dict | None:
    inc = await asyncio.to_thread(db.q1, "SELECT * FROM mi_incident WHERE number=%s", (number,))
    if not inc:
        return None
    card, wf_status = await asyncio.gather(mi_card(inc), _wf_status(number))
    card["workflow_status"] = wf_status
    card["workflow_stopped"] = bool(inc["mode"] == "mi" and inc["stage"] not in ("RESOLVED", "REJECTED", "WATCH")
                                    and wf_status not in (None, "RUNNING", "CONTINUED_AS_NEW"))
    if card["workflow_stopped"] and wf_status in ("FAILED", "TIMED_OUT"):
        card["workflow_failure"] = await wf_failure(number)
    return await asyncio.to_thread(_workspace_db, number, inc, card)


def _workspace_db(number: str, inc: dict, card: dict) -> dict:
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
            "war_room": {"members": warroom.members(number), "messages": warroom.latest(number, 150),
                         "messages_total": warroom.count(number),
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
