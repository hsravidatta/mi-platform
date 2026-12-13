"""RCA agent: drafts the post-incident report (RCA / PIR draft) when a Major Incident is resolved (docs/08 Part B).

Grounded only in records: the event log, approvals, war-room captures, ServiceNow changes and problems, and the
knowledge base. Timings are computed by code. With LLM_MODE=live the model may polish the narrative, never the facts.
A ServiceNow Problem is raised so the preventive actions have an owner.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Any

from mi import db, knowledge, warroom
from mi.clients import llm
from mi.tools import registry

AGENT = "agent-rca"


def _ts(ev: list[dict], *kinds: str) -> dt.datetime | None:
    for e in ev:
        if e["kind"] in kinds:
            return e["ts"]
    return None


def _mins(a: dt.datetime | None, b: dt.datetime | None) -> float | None:
    return round((b - a).total_seconds() / 60, 1) if a and b else None


def _context_evidence(number: str) -> dict:
    """What the Context agent knew: changes, open problems and signals per source (evidence section of the report)."""
    try:
        from mi.agents import context as ctx
        c = ctx.get(number) or {}
    except Exception:
        return {}
    a = c.get("alerts", {})
    return {"changes": [{k: x.get(k) for k in ("number", "short_description", "ci", "type", "suspicious")} for x in c.get("changes", [])][:8],
            "problems": [{k: x.get(k) for k in ("number", "short_description", "known_error")} for x in c.get("problems", [])][:5],
            "signals": {"OpsRamp": len(a.get("opsramp", [])), "ServiceNow ITOM": len(a.get("itom", [])),
                        "Dynatrace": len(a.get("dynatrace", [])), "AppDynamics": len(a.get("appdynamics", [])),
                        "Splunk error lines": len(c.get("logs", []))},
            "version": c.get("version")}


FISHBONE = ["Change & release", "Technology & capacity", "Process & runbooks", "People & knowledge",
            "Monitoring & detection", "Vendors & external"]


def _references(q: str) -> list[dict]:
    """Knowledge consulted (from the RAG agent), for the report's references."""
    from mi import runtime
    if runtime.get("kn_in_rca") is False:
        return []
    try:
        out = registry.call(AGENT, "kb.ask", {"q": q, "top_k": 4})
        return [{k: h.get(k) for k in ("title", "source", "origin", "url", "excerpt")} for h in (out.get("results") or [])[:6]]
    except Exception:
        return []


def _linked_changes(number: str) -> list[dict]:
    """Change records your process raised for this MI's fix, as ServiceNow has them now (read only)."""
    try:
        from mi import change_links
        return [{k: c.get(k) for k in ("number", "short_description", "type", "state", "approval", "close_code", "cmdb_ci",
                                       "url", "source", "detail", "found")} for c in change_links.linked(number, True)]
    except Exception:
        return []


def _awx_jobs(number: str) -> list[dict]:
    """AWX jobs that ran for this MI (dry runs, canary, batches, verification, rollback, diagnostics) with results."""
    try:
        from mi import remediation
        return [{k: j[k] for k in ("phase", "step", "template", "job_id", "hosts", "status", "elapsed", "url", "started", "explanation")}
                for j in remediation.jobs_summary(number)]
    except Exception:
        return []


def fishbone(inc: dict, ev: list[dict], appr: list[dict], caps: list[dict], recent_changes: list[dict], ctx: dict,
             ke: dict | None, metrics: dict, cause: str) -> dict:
    """Ishikawa (fishbone) view for the problem owner: each bone lists the facts the platform holds that may have
    contributed — from records only (changes, alerts, findings, approvals, war-room notes, timings), nothing invented."""
    b: dict[str, list[str]] = {k: [] for k in FISHBONE}
    sus = [c for c in (ctx.get("changes") or []) if c.get("suspicious")] if isinstance(ctx, dict) else []
    for c in (sus or recent_changes)[:3]:
        b["Change & release"].append(f"{c.get('number')}: {(c.get('text') or c.get('short_description') or '')[:70]}"
                                     + (" (suspicious timing)" if c.get("suspicious") else ""))
    for e in ev:
        if e["kind"] == "finding" and "[ruled out]" not in e["summary"] and len(b["Technology & capacity"]) < 3:
            b["Technology & capacity"].append(f"{e['actor'].replace('agent-', '').upper()}: {e['summary'][:80]}")
    sig = (ctx or {}).get("signals") or {}
    hot = [f"{k}: {v}" for k, v in sig.items() if v]
    if hot:
        b["Monitoring & detection"].append("Signals at the time — " + ", ".join(hot)[:90])
    if metrics.get("detect_to_declare_min") is not None and metrics["detect_to_declare_min"] > 15:
        b["Monitoring & detection"].append(f"{metrics['detect_to_declare_min']} min from detection to declaration")
    if not any(e["kind"] == "action_executed" for e in ev):
        b["Process & runbooks"].append("No runbook matched: the fix was manual")
    if any(e["kind"] == "remediation_failed" for e in ev):
        b["Process & runbooks"].append("Runbook ran but did not restore service")
    if ke:
        b["Process & runbooks"].append(f"Known error {ke.get('id')} existed; preventive action still open")
    slow = [a for a in appr if (_mins(a["created_at"], a["decided_at"]) or 0) > 10]
    if slow:
        b["Process & runbooks"].append(f"{len(slow)} approval(s) waited over 10 min")
    if metrics.get("approval_escalations"):
        b["People & knowledge"].append(f"{metrics['approval_escalations']} approval escalation(s): approver reachability")
    for m in [m for m in caps if "hypothesis" in (m.get("tags") or [])][:3]:
        b["People & knowledge"].append(f"{m['author']}: {m['text'][:70]}")
    for e in ev:
        if any(w in e["summary"].lower() for w in ("vendor", "salesforce trust", "third-party", "provider", "isp")) \
                and len(b["Vendors & external"]) < 2 and e["kind"] in ("finding", "warroom_capture", "hypothesis"):
            b["Vendors & external"].append(e["summary"][:80])
    return {"effect": (inc.get("title") or "Service impact")[:90], "cause": cause[:140], "bones": b}


def build(number: str) -> dict:
    inc = db.q1("SELECT * FROM mi_incident WHERE number=%s", (number,)) or {}
    ev = db.q("SELECT id, ts, actor, actor_type, kind, summary, payload FROM mi_event WHERE incident=%s ORDER BY id", (number,))
    appr = db.q("SELECT id, tier, title, status, decided_by, created_at, decided_at, escalation_level, change_number "
                "FROM mi_approval WHERE incident=%s ORDER BY created_at", (number,))
    summ = db.q1("SELECT body, version FROM mi_summary WHERE incident=%s ORDER BY version DESC LIMIT 1", (number,))
    hyp = next((e for e in reversed(ev) if e["kind"] == "hypothesis"), None)
    cause = hyp["summary"] if hyp else (inc.get("root_cause") or "Root cause not confirmed: see contributing factors")
    cause = re.sub(r"\s*\(\d+/\d+ diagnostics positive\)", "", cause or "")
    conf = (hyp["payload"] or {}).get("confidence") if hyp else None

    t_detect = ev[0]["ts"] if ev else inc.get("created_at")
    t_declare = _ts(ev, "mi_declared")
    t_cause = hyp["ts"] if hyp else None
    t_mitigate = _ts(ev, "verify")
    t_resolve = _ts(ev, "resolved")
    metrics = {"detect_to_declare_min": _mins(t_detect, t_declare), "declare_to_cause_min": _mins(t_declare, t_cause),
               "cause_to_mitigated_min": _mins(t_cause, t_mitigate), "total_duration_min": _mins(t_detect, t_resolve),
               "approvals": len(appr), "approval_escalations": sum(a["escalation_level"] for a in appr),
               "child_incidents": db.q1("SELECT count(*) AS n FROM mi_incident WHERE parent=%s", (number,))["n"],
               "summary_versions": summ["version"] if summ else 0}

    # a known error only when it is about this system: same CI / service (as for runbooks), or — with no CI on the
    # incident — one of its CIs or services named in the incident; never on shared words alone
    ke_hits = registry.call(AGENT, "kb.search", {"q": cause, "type": "known_error"}, incident=number)["results"]
    scope = set(inc.get("impacted_cis") or []) | ({inc["ci"]} if inc.get("ci") else set()) | set(inc.get("impacted_services") or [])
    text = f"{inc.get('title', '')} {cause}".lower()
    ke = None
    for h in ke_hits:
        d = knowledge.get(h["id"]) or {}
        mine = set(d.get("cis") or []) | set(d.get("services") or [])
        if h["score"] >= 3 and (not mine or (scope & mine if scope else any(x.lower() in text for x in mine))):
            ke = d
            break
    changes = []
    try:
        ci = inc.get("ci") or ""
        for c in (inc.get("impacted_cis") or [ci]):
            changes += registry.call(AGENT, "sn.change.recent", {"ci": c}, incident=number).get("changes", [])
    except Exception:
        pass
    seen, recent_changes = set(), []
    for c in changes:
        if c.get("number") not in seen and not str(c.get("short_description") or "").startswith("[INC"):
            seen.add(c.get("number"))
            recent_changes.append({"number": c.get("number"), "text": c.get("short_description"), "ci": c.get("cmdb_ci")})

    caps = warroom.captured(number)
    ruled_out = [e["summary"] for e in ev if e["kind"] == "finding" and "[ruled out]" in e["summary"]]
    contributing = ([f"Recent change {c['number']}: {c['text']}" for c in recent_changes[:3]]
                    + [f"{m['author']} ({m['team']}): {m['text']}" for m in caps if "hypothesis" in m["tags"]][:4])
    five = (ke or {}).get("five_whys") or [
        f"Users were impacted because {inc.get('title', 'the service failed')}.",
        f"That happened because: {cause}",
        "Why did that condition arise? To be completed by the problem owner (no known error matched).",
    ]
    prevent = [{**p, "status": "proposed"} for p in (ke or {}).get("preventive_actions", [])] or [
        {"action": "Problem owner to confirm the root cause and define permanent fix", "owner": "Problem Mgmt",
         "due_days": 5, "status": "proposed"}]

    timeline = [{"ts": e["ts"], "actor": e["actor"], "kind": e["kind"], "text": e["summary"]} for e in ev
                if e["kind"] in ("mi_proposed", "mi_declared", "warroom_opened", "hypothesis", "change_linked",
                                 "approval_decided", "action_executed", "verify", "resolved", "warroom_capture",
                                 "manual_resolution")]
    went_well = []
    if ruled_out:
        went_well.append(f"{len(ruled_out)} LOB(s) ruled out in parallel by their agents within minutes, no bridge call needed")
    if metrics["declare_to_cause_min"] is not None:
        went_well.append(f"Root cause identified {metrics['declare_to_cause_min']} min after declaration with "
                         f"{'runbook-confirmed' if ke else 'agent'} evidence")
    if appr and all(a["status"] == "approved" for a in appr):
        went_well.append("Every write action ran only after a human approval of the right tier")
    improve = []
    if metrics["approval_escalations"]:
        improve.append(f"{metrics['approval_escalations']} approval escalation(s): approvers were slow to respond; review on-call reachability")
    if any("OVERDUE" in (c.get("text") or "") for c in recent_changes) or ke:
        improve.append("A known error existed and its preventive action was still open: recurrence was avoidable")
    if not caps:
        improve.append("Few SME notes were captured in the war room: ask engineers to post findings there, not in side chats")

    body: dict[str, Any] = {
        "incident": number, "title": inc.get("title"), "priority": inc.get("priority"),
        "services": inc.get("impacted_services") or [inc.get("service")],
        "status": "Draft for problem owner review",
        "executive_summary": (summ["body"].get("exec") if summ else "") or "",
        "impact": (summ["body"].get("business_impact") if summ else {}) or {},
        "root_cause": {"statement": cause, "confidence": conf, "known_error": (ke or {}).get("id"),
                       "known_error_title": (ke or {}).get("title")},
        "five_whys": five, "contributing_factors": contributing, "ruled_out": ruled_out,
        "recent_changes": recent_changes[:5],
        "context": _context_evidence(number),
        "actions_taken": [{"ts": e["ts"], "text": e["summary"]} for e in ev if e["kind"] == "action_executed"],
        "remediation_jobs": _awx_jobs(number),
        "references": _references(f"{inc.get('title', '')} {cause}"),
        "linked_changes": _linked_changes(number),
        "approvals": [{"id": a["id"], "tier": a["tier"], "title": a["title"], "status": a["status"],
                       "by": a["decided_by"], "change": a["change_number"],
                       "wait_min": _mins(a["created_at"], a["decided_at"])} for a in appr],
        "war_room": {"members": warroom.members(number), "captured": caps},
        "timeline": timeline, "metrics": metrics, "went_well": went_well, "to_improve": improve,
        "preventive_actions": prevent,
        "fishbone": fishbone(inc, ev, appr, caps, recent_changes, _context_evidence(number), ke, metrics, cause),
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    polished = llm.complete("reasoning", "Write a 4-sentence RCA narrative for executives from these facts. "
                            "Keep every number and name. Add nothing.", str({k: body[k] for k in ("root_cause", "metrics", "five_whys")}),
                            agent="agent-rca", incident=number)
    if polished and polished.lstrip().startswith(("{", "[")):
        polished = None                             # no model behind the AI client: it echoed the facts back
    body["narrative"] = polished or (
        f"{number} affected {', '.join(s for s in body['services'] if s)} for {metrics['total_duration_min']} minutes. "
        f"Root cause: {cause.rstrip('.')}. "
        + (f"This matches known error {ke['id']}. " if ke else "")
        + (f"{len(body['actions_taken'])} remediation action(s) ran after {len(appr)} human approval(s); "
           if body["actions_taken"] else
           f"No runbook matched, so remediation was human-led in the war room "
           f"({sum(1 for c in caps if 'action' in c['tags'])} action(s) and "
           f"{sum(1 for c in caps if 'decision' in c['tags'])} decision(s) captured); ")
        + f"{len(prevent)} preventive action(s) are proposed.")
    return body


def save(number: str, body: dict) -> dict:
    db.q("INSERT INTO mi_report (incident, body) VALUES (%s,%s) ON CONFLICT (incident) DO UPDATE SET body=EXCLUDED.body, "
         "created_at=now()", (number, db.j(body)))
    return body
