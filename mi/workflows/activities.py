"""Temporal activities: all side effects (ServiceNow, Teams, agents, lab, DB) live here.
Workflows stay deterministic and call these by name."""
from __future__ import annotations

import datetime as dt
import json
import logging
from typing import Any

import nats
from temporalio import activity

from mi import db, events, runtime, warroom
from mi.agents import a2a_client, commander, rca, runbook, summary
from mi.clients import teams
from mi.clients.opsramp import OpsRamp
from mi.clients.servicenow import ServiceNow
from mi.config import settings
from mi.tools import registry

log = logging.getLogger("mi.activities")


def _sn() -> ServiceNow:
    return ServiceNow()


def _inc(number: str) -> dict:
    return _sn().find_one("incident", f"number={number}") or {}


def _upsert_incident(number: str, **fields: Any) -> None:
    cols = ["number"] + list(fields)
    vals = [number] + [db.j(v) if isinstance(v, (list, dict)) else v for v in fields.values()]
    upd = ", ".join(f"{c}=EXCLUDED.{c}" for c in fields) + ", updated_at=now()"
    db.q(f"INSERT INTO mi_incident ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) "
         f"ON CONFLICT (number) DO UPDATE SET {upd}", tuple(vals))


def _prio(value: Any) -> int:
    s = str(value or "5").strip()
    return int(s[0]) if s[:1].isdigit() else 5


# ------------------------------------------------------------------ lifecycle
@activity.defn(name="set_stage")
def set_stage(number: str, stage: str, note: str = "") -> None:
    db.q("UPDATE mi_incident SET stage=%s, updated_at=now() WHERE number=%s", (stage, number))
    events.emit(number, "mi-commander", "state_change", f"Stage → {stage}" + (f": {note}" if note else ""),
                payload={"stage": stage}, actor_type="system")


@activity.defn(name="triage")
def triage(number: str, wf: dict | None = None) -> dict:
    from mi import workflowdef
    inc = _inc(number)
    _upsert_incident(number, sys_id=inc.get("sys_id"), title=inc.get("short_description"),
                     priority=_prio(inc.get("priority")), mode="mi", service=inc.get("business_service"),
                     ci=inc.get("cmdb_ci"), stage="QUALIFYING")
    events.emit(number, "mi-commander", "state_change", "Stage → QUALIFYING: triage started", actor_type="system",
                payload={"stage": "QUALIFYING"})
    allowed = None
    if wf:
        m = dict(workflowdef.cfg(wf, "investigate", "agents", {}) or {})
        m["__default__"] = bool(workflowdef.cfg(wf, "investigate", "default_new_agents", True))
        allowed = m
    t = commander.triage(number, allowed)
    _upsert_incident(number, impacted_cis=t["impacted_cis"], impacted_services=t["impacted_services"])
    events.emit(number, "mi-commander", "triage", t["narrative"], evidence=t["evidence"],
                payload={"lobs": t["lobs"], "agent_reasons": t.get("agent_reasons", {}),
                         "impacted_services": t["impacted_services"], "alerts": len(t["alerts"]),
                         "similar": t["similar"], "kb": t["kb"], "recommend_mi": t["recommend_mi"],
                         "workflow_version": (wf or {}).get("version")})
    _link_existing_children(number, t["impacted_cis"], t["impacted_services"])
    return {k: t[k] for k in ("lobs", "recommend_mi", "impacted_cis", "impacted_services", "narrative", "evidence")} | {
        "agent_reasons": t.get("agent_reasons", {}),
        "symptoms": " ".join([inc.get("short_description", "")] + [a["subject"] for a in t["alerts"][:6]])}


def _link_existing_children(number: str, cis: list[str], services: list[str]) -> None:
    sn = _sn()
    for row in sn.query("incident", "active=true^parent_incidentISEMPTY", limit=200):
        if row.get("number") == number or _prio(row.get("priority")) == 1:
            continue
        if row.get("cmdb_ci") in cis or row.get("business_service") in services:
            link_child(number, row)


def link_child(parent: str, row: dict) -> None:
    sn = _sn()
    sn.update("incident", row["sys_id"], {"parent_incident": parent,
                                          "work_notes": f"[MI-AI] Linked as child of Major Incident {parent} (shared CI/service)."})
    _upsert_incident(row["number"], sys_id=row["sys_id"], title=row.get("short_description"),
                     priority=_prio(row.get("priority")), mode="child", parent=parent,
                     service=row.get("business_service"), ci=row.get("cmdb_ci"), stage="CHILD")
    events.emit(parent, "mi-coordinator", "child_linked",
                f"{row['number']} (P{_prio(row.get('priority'))}) linked as child: {row.get('short_description')}",
                evidence=[f"inc:{row['number']}"])


@activity.defn(name="propose_mi")
def propose_mi(number: str, narrative: str) -> None:
    inc = _inc(number)
    _sn().update("incident", inc["sys_id"], {"major_incident_state": "proposed",
                                             "work_notes": f"[MI-AI] Proposed as Major Incident. {narrative}"})
    events.emit(number, "mi-commander", "mi_proposed", "Proposed as Major Incident in ServiceNow (major_incident_state=proposed)")


@activity.defn(name="declare_mi")
def declare_mi(number: str, decided_by: str) -> None:
    inc = _inc(number)
    if str(inc.get("major_incident_state", "")).lower() != "accepted":
        _sn().update("incident", inc["sys_id"], {"major_incident_state": "accepted"})
    _sn().work_note("incident", inc["sys_id"], f"Major Incident declared (accepted by {decided_by}). War room opened.")
    db.q("UPDATE mi_incident SET declared_at=now() WHERE number=%s", (number,))
    events.emit(number, "mi-commander", "mi_declared", f"Major Incident declared — accepted by {decided_by}")


@activity.defn(name="open_warroom")
def open_warroom(number: str, lobs: list[str]) -> int:
    inc = _inc(number)
    row = db.q1("SELECT impacted_services, title FROM mi_incident WHERE number=%s", (number,)) or {}
    text = " ".join([row.get("title") or "", " ".join(row.get("impacted_services") or [])]).lower()
    extra = ["messaging"] if any(k in text for k in ("mail", "exchange", "outlook", "smtp")) else []
    people = warroom.open_room(number, lobs, extra)
    from mi import m365
    if m365.mode() != "off":
        try:
            if inc:
                m365.bind_from_servicenow(number, inc)
            m365.bind_defaults(number)
        except Exception as exc:
            events.emit(number, "mi-commander", "teams_bind_failed", f"Teams channels not set: {exc}", actor_type="system")
    link = f"{settings.public_base_url}/#/mi/{number}/warroom"
    _post_template(number, "declared", actions=[("Join war room", link),
                                                ("Open MI workspace", f"{settings.public_base_url}/#/mi/{number}")])
    return len(people)


def _post_template(number: str, which: str, actions: list | None = None, channels: tuple = ("warroom", "exec"),
                   extra: dict | None = None) -> None:
    """Post the message templates for a moment (declared / update / resolved) to the war room and exec channels.
    Wording comes from Admin → Agents → Message templates; values from the MI's data (no AI)."""
    from mi import comms_templates
    from mi.agents import comms
    try:
        v = comms.facts(number, "resolved" if which in ("resolved", "rca") else "update")
        v.update({k: val for k, val in (extra or {}).items() if val not in (None, "")})
    except Exception as exc:
        log.warning("message facts for %s failed: %s", number, exc)
        return
    for ch in channels:
        if f"{ch}.{which}" not in comms_templates.DEFAULTS:
            continue
        m = comms_templates.message(f"{ch}.{which}", v)
        if not m:
            continue                                   # template switched off
        title, body = m
        if ch == "exec" and not comms.exec_channel(number):
            continue
        teams.post(teams.card(title, text=body, actions=actions if ch == "warroom" else None),
                   **({"channel": "exec"} if ch == "exec" else {}), incident=number)


@activity.defn(name="reject_mi")
def reject_mi(number: str, decided_by: str) -> None:
    inc = _inc(number)
    _sn().update("incident", inc["sys_id"], {"major_incident_state": "rejected",
                                             "work_notes": f"[MI-AI] Major Incident proposal rejected by {decided_by}."})
    db.q("UPDATE mi_incident SET mode='watch', stage='REJECTED' WHERE number=%s", (number,))
    events.emit(number, "mi-commander", "mi_rejected", f"Major Incident proposal rejected by {decided_by}")


@activity.defn(name="summarize")
def summarize(number: str, post_exec: bool = False) -> dict:
    body = summary.save(number, summary.build(number))
    events.emit(number, "agent-summary", "summary_updated",
                f"Major Incident Summary v{body['version']}: {body['headline']}",
                evidence=body["current_understanding"]["evidence"],
                payload={"version": body["version"], "changed": body["changed_since_previous"]})
    from mi import workflowdef
    if workflowdef.enabled(workflowdef.active(), "comms"):
        return {"version": body["version"]}     # the Comms agent posts updates (with owner approval)
    inc = _inc(number)
    if inc:
        _sn().work_note("incident", inc["sys_id"], f"MI Summary v{body['version']}: {body['exec']}")
    if post_exec:
        _post_template(number, "update", channels=("exec",))
    return {"version": body["version"]}


# ------------------------------------------------------------------ investigation
@activity.defn(name="investigate_lob")
def investigate_lob(lob: str, context: dict) -> dict:
    number = context["number"]
    try:                                       # the Context agent's pack travels with the request
        from mi.agents import context as ctx
        context = {**context, "context": ctx.for_agents(number)}
    except Exception:
        pass
    # The LOB agents follow Admin → AI models (mode, LiteLLM URL, model alias) instead of their own .env; their API
    # key stays their own (never sent to an agent).
    context = {**context, "llm": {"mode": settings.llm_mode, "base_url": settings.litellm_url or "",
                                  "model": settings.model_fast}}
    try:                                       # skills and tools of the investigation step and of the agent itself
        from mi.agents import agent_steps
        context = {**context, **agent_steps.investigate_extras(number, lob, context)}
    except Exception as exc:
        activity.logger.warning("skills/tools for %s not added: %s", lob, exc)
    try:
        f = a2a_client.investigate(lob, context)
    except Exception as exc:
        f = {"lob": lob, "status": "inconclusive", "hypothesis": f"{lob} agent unavailable: {exc}", "confidence": 0.0,
             "evidence": []}
    try:                                       # the LOB agent reports its own model calls with the finding
        from mi import usage
        usage.record_remote(number, f"agent-{lob}", f.pop("llm_usage", None))
    except Exception:
        pass
    events.emit(number, f"agent-{lob}", "finding", f"[{f['status'].replace('_', ' ')}] {f['hypothesis']}",
                evidence=f.get("evidence", []), payload={"confidence": f.get("confidence"), "lob": lob, "via": "A2A"})
    return f


@activity.defn(name="run_agent_step")
def run_agent_step(number: str, st: dict, extra: dict) -> dict:
    """An agent step a workflow admin added (Workflow page): its agent, skills and tools, at its hook."""
    from mi.agents import agent_steps
    return agent_steps.run(number, st, extra)


@activity.defn(name="run_runbook_agent")
def run_runbook_agent(number: str, symptoms: str) -> dict:
    r = runbook.run(number, symptoms)
    for d in r.get("results", []):
        events.emit(number, "agent-runbook", "diagnostic", f"{'✓' if d['positive'] else '·'} {d['name']}: {d['result']}",
                    evidence=[f"{r['runbook_id']}:{d['id']}"], payload={"action": d["action"]})
    events.emit(number, "agent-runbook", "runbook_match", r["diagnosis"], evidence=[r.get("runbook_id") or ""],
                payload={"applies": r["applies"], "confidence": r["confidence"]})
    return r


@activity.defn(name="commander_merge")
def commander_merge(number: str, findings: list[dict], rb: dict) -> dict:
    m = commander.merge(findings, rb)
    events.emit(number, "mi-commander", "hypothesis" if m["confidence"] else "investigation_open", m["hypothesis"], evidence=m["evidence"],
                payload={"confidence": m["confidence"], "ruled_out": m["ruled_out"], "runbook": m["runbook"]})
    return m


# ------------------------------------------------------------------ approvals
@activity.defn(name="create_approval")
def create_approval(req: dict) -> None:
    db.q("INSERT INTO mi_approval (id, incident, workflow_id, tier, title, why, blast_radius, rollback, change_number, step) "
         "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO NOTHING",
         (req["id"], req["incident"], req["workflow_id"], req["tier"], req["title"], req.get("why"),
          req.get("blast_radius"), req.get("rollback"), req.get("change_number"), db.j(req.get("step") or {})))
    events.emit(req["incident"], "mi-commander", "approval_requested",
                f"Approval needed {req['id']} (Tier {req['tier']}): {req['title']}",
                payload={"approval_id": req["id"], "tier": req["tier"], "change": req.get("change_number")})
    link = f"{settings.public_base_url}/approvals/{req['id']}"
    teams.post(teams.card(f"Approval needed · {req['id']} · Tier {req['tier']}",
                          [("Incident", req["incident"]), ("Action", req["title"]), ("Why", req.get("why") or ""),
                           ("Blast radius", req.get("blast_radius") or "—"), ("Rollback", req.get("rollback") or "—")]
                          + ([("Change", req["change_number"])] if req.get("change_number") else []),
                          actions=[("Approve", f"{link}?d=approve"), ("Reject", f"{link}?d=reject"),
                                   ("Open in MI Cockpit", f"{settings.public_base_url}/#inc={req['incident']}")]), incident=req["incident"])


@activity.defn(name="escalate_approval")
def escalate_approval(approval_id: str, level: int, to: str) -> None:
    row = db.q1("UPDATE mi_approval SET escalation_level=%s WHERE id=%s RETURNING incident, title", (level, approval_id))
    if row:
        events.emit(row["incident"], "mi-commander", "approval_escalated",
                    f"{approval_id} not decided in time → escalated to {to}", actor_type="system")
        teams.post(teams.card(f"⏰ Escalation: {approval_id} still pending", text=f"{row['title']} — escalated to {to}"),
                   incident=row.get("incident"))


@activity.defn(name="record_decision")
def record_decision(approval_id: str, decision: dict) -> None:
    row = db.q1("UPDATE mi_approval SET status=%s, decided_by=%s, reason=%s, decided_at=now() WHERE id=%s RETURNING incident",
                ("approved" if decision["decision"] == "approve" else "rejected", decision.get("by"),
                 decision.get("reason"), approval_id))
    if row:
        events.emit(row["incident"], decision.get("by", "human"), "approval_decided",
                    f"{approval_id} {decision['decision']}d by {decision.get('by')}" +
                    (f" ({decision.get('reason')})" if decision.get("reason") else ""), actor_type="human")


# ------------------------------------------------------------------ remediation
@activity.defn(name="execute_step")
def execute_step(number: str, step: dict, approval_id: str | None) -> dict:
    if step["tier"] >= 2:
        row = db.q1("SELECT status FROM mi_approval WHERE id=%s", (approval_id,)) if approval_id else None
        if not row or row["status"] != "approved":
            events.emit(number, "svc-executor", "policy_denied", f"Refused {step['action']}: no approved action record",
                        actor_type="system")
            raise RuntimeError("execution refused: no approval")
    params = dict(step.get("params") or {}, approval_id=approval_id)
    out = registry.call("svc-executor", step["action"], params, incident=number)
    events.emit(number, "svc-executor", "action_executed", f"{step['id']} {step['name']} → {json.dumps(out)[:160]}",
                evidence=[f"approval:{approval_id}"] if approval_id else [], payload={"action": step["action"], "result": out})
    return out


_OPS = {">": lambda a, b: a > b, ">=": lambda a, b: a >= b, "<": lambda a, b: a < b, "<=": lambda a, b: a <= b,
        "==": lambda a, b: a == b}


@activity.defn(name="verify")
def verify(number: str, runbook_id: str) -> dict:
    from mi import knowledge
    doc = knowledge.get(runbook_id) or {}
    checks = []
    for v in doc.get("verify", []):
        out = registry.call("svc-executor", v["action"], v.get("params") or {}, incident=number)
        val = out.get(v["field"])
        ok = val is not None and _OPS[v["op"]](val, v["value"])
        checks.append({"name": v["name"], "value": val, "target": f"{v['op']} {v['value']}", "ok": ok})
    passed = bool(checks) and all(c["ok"] for c in checks)
    events.emit(number, "svc-executor", "verify", ("All checks passed: " if passed else "Waiting for recovery: ")
                + "; ".join(f"{c['name']} {c['value']} ({'ok' if c['ok'] else c['target']})" for c in checks),
                payload={"passed": passed, "checks": checks})
    return {"passed": passed, "checks": checks}


_CLOSE_CODE: dict = {}
CLOSE_CODE_PREFERENCE = ["Solution provided", "Solved (Permanently)", "Resolved by change", "Solved (Work Around)",
                         "Workaround provided", "Closed/Resolved by Caller"]


def close_code() -> str:
    """A resolution code this instance accepts. Newer ServiceNow releases use 'Solution provided', older ones
    'Solved (Permanently)'; a code the instance doesn't know leaves close_code empty and the 'close info mandatory'
    data policy then refuses the update. Set it in Admin → Integrations → ServiceNow, or it is read from sys_choice."""
    if settings.snow_close_code:
        return settings.snow_close_code
    if "v" in _CLOSE_CODE:
        return _CLOSE_CODE["v"]
    val = "Solution provided"
    try:
        rows = _sn().query("sys_choice", "name=incident^element=close_code^inactive=false^language=en", limit=50,
                           fields="label,value")
        labels = [r.get("label") for r in rows if r.get("label")]
        val = next((c for c in CLOSE_CODE_PREFERENCE if c in labels), labels[0] if labels else val)
    except Exception as exc:                       # no read access to sys_choice: use the current default
        log.info("close codes not readable (%s); using '%s'", exc, val)
    _CLOSE_CODE["v"] = val
    return val


@activity.defn(name="resolve")
def resolve(number: str, hypothesis: str) -> None:
    sn = _sn()
    inc = _inc(number)
    code = close_code()
    try:                                           # the service check after the fix, as evidence in the close notes
        from mi import remediation
        evidence = remediation.closing_evidence(number)
    except Exception as exc:
        log.info("no AWX evidence for %s: %s", number, exc)
        evidence = ""
    if str(inc.get("state", "")).lower() not in ("6", "7", "resolved", "closed"):
        notes = f"Resolved by MI platform. Cause: {hypothesis}" + (f"\n\n{evidence}" if evidence else "")
        sn.update("incident", inc["sys_id"], {"state": "6", "close_code": code,
                                              "close_notes": notes[:3900],
                                              "work_notes": "[MI-AI] Service restored and verified. Resolving incident and children."})
    failed = []
    for child in db.q("SELECT number, sys_id FROM mi_incident WHERE parent=%s", (number,)):
        try:
            sn.update("incident", child["sys_id"], {"state": "6", "close_code": code,
                                                    "close_notes": f"Resolved with parent Major Incident {number}."})
        except Exception as exc:                   # one child must not keep the MI open
            failed.append(f"{child['number']} ({exc})")
    db.q("UPDATE mi_incident SET stage='RESOLVED', resolved_at=now() WHERE number=%s OR parent=%s", (number, number))
    db.q("UPDATE mi_incident SET root_cause=%s WHERE number=%s", (hypothesis, number))
    events.emit(number, "mi-commander", "resolved", f"Incident resolved in ServiceNow; children closed. Cause: {hypothesis}"
                + "".join(f" · {ln}" for ln in evidence.splitlines() if ln.startswith("Service check:"))[:400],
                payload={"close_evidence": evidence} if evidence else None)
    if failed:
        events.emit(number, "mi-commander", "child_close_failed", "Could not close child incident(s): " + "; ".join(failed)[:400],
                    actor_type="system")
    _post_template(number, "resolved")


def _find_problem(sn, number: str, inc: dict | None) -> dict | None:
    """The problem the MIM process opened for this MI: incident.problem_id, else one first reported by the incident,
    else one this platform opened earlier (u_external_id)."""
    if inc and inc.get("problem_id"):
        p = sn.find_one("problem", f"number={inc['problem_id']}") or sn.find_one("problem", f"sys_id={inc['problem_id']}")
        if p:
            return p
    if inc and inc.get("sys_id"):
        p = sn.find_one("problem", f"first_reported_by_task={inc['sys_id']}^ORfirst_reported_by_task={number}^ORDERBYsys_created_on")
        if p:
            return p
    return sn.find_one("problem", f"u_external_id=rca-{number}")


def upload_rca(number: str, body: dict | None = None, by: str = "agent-rca") -> dict:
    """Put the RCA where Problem Management works: the MI's problem record (found or opened per Admin setting),
    with the report attached and the cause/fix fields written. Returns what was done; never raises for one step."""
    from mi.api.report_html import render
    mode = (runtime.get("rca_problem_mode") or "existing_or_create")
    body = body or (db.q1("SELECT body FROM mi_report WHERE incident=%s", (number,)) or {}).get("body")
    if not body:
        return {"ok": False, "error": "no RCA report yet"}
    out: dict = {"mode": mode, "problem": None, "created": False, "attached": None, "fields": False, "errors": []}
    if mode == "off":
        return {**out, "ok": True}
    sn, inc = _sn(), _inc(number)
    prb = None if mode == "create" else _find_problem(sn, number, inc)
    if not prb and mode in ("existing_or_create", "create"):
        prb = sn.create("problem", {
            "short_description": f"RCA for {number}: {(body['root_cause']['statement'] or '')[:120]}",
            "cmdb_ci": (inc or {}).get("cmdb_ci", ""), "state": "101", "first_reported_by_task": (inc or {}).get("sys_id", number),
            "description": runtime.brand(body.get("narrative", "")), "u_external_id": f"rca-{number}"})
        out["created"] = True
        if inc:
            try:
                sn.update("incident", inc["sys_id"], {"problem_id": prb.get("number")})
            except Exception as exc:
                out["errors"].append(f"link incident → problem: {exc}")
    if not prb:
        return {**out, "ok": False, "error": "no problem record linked to this MI (mode: existing_only)"}
    out["problem"], out["problem_sys_id"] = prb.get("number"), prb.get("sys_id")
    rc = body.get("root_cause") or {}
    if runtime.get("rca_problem_fields") is not False:
        try:
            whys = "\n".join(f"{i + 1}. {w}" for i, w in enumerate(body.get("five_whys", [])))
            acts = "\n".join(f"- {p['action']} ({p['owner']}, {p['due_days']} days)" for p in body.get("preventive_actions", []))
            jobs = "\n".join(f"- AWX job {j.get('job_id')} {j.get('template')} ({j.get('phase')}) on {', '.join(j.get('hosts') or [])}: {j.get('status')}"
                             for j in body.get("remediation_jobs", []) if j.get("phase") not in ("check", "diagnostic"))
            sn.update("problem", prb["sys_id"], {
                "cause_notes": runtime.brand(f"{rc.get('statement', '')}\n\nFive whys:\n{whys}"),
                "fix_notes": runtime.brand((db.q1("SELECT root_cause FROM mi_incident WHERE number=%s", (number,)) or {})
                                           .get("root_cause") or rc.get("statement", "")),
                "work_notes": runtime.brand(f"[MI-AI] RCA for major incident {number} attached "
                                            f"({len(body.get('five_whys', []))} whys, fishbone, timeline).\n"
                                            f"Preventive actions:\n{acts}" + (f"\n\nRemediation through AWX:\n{jobs}" if jobs else ""))})
            out["fields"] = True
        except Exception as exc:
            out["errors"].append(f"problem fields: {exc}")
    if runtime.get("rca_problem_attach") is not False:
        name = f"RCA-{number}.html"
        try:
            for old in sn.attachments("problem", prb["sys_id"], name):
                sn.delete_attachment(old["sys_id"])
            a = sn.attach("problem", prb["sys_id"], name, "text/html", runtime.brand(render(body)).encode())
            out["attached"] = {"file": name, "sys_id": a.get("sys_id"), "size": a.get("size_bytes")}
        except Exception as exc:
            out["errors"].append(f"attachment: {exc}")
    out["ok"] = not out["errors"]
    out["at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    body["problem"] = out["problem"]
    body["problem_upload"] = {k: out[k] for k in ("problem", "created", "attached", "fields", "errors", "at", "mode")}
    rca.save(number, body)
    what = (f"problem {out['problem']} {'opened' if out['created'] else 'linked'}"
            + (f", report attached ({out['attached']['file']})" if out["attached"] else "")
            + (", cause/fix written" if out["fields"] else "") + (f"; issues: {'; '.join(out['errors'])}" if out["errors"] else ""))
    events.emit(number, by, "rca_uploaded" if out["ok"] else "rca_upload_failed", f"RCA → ServiceNow: {what}"[:500],
                payload={"problem": out["problem"]}, actor_type="human" if by != "agent-rca" else "agent")
    return out


@activity.defn(name="rca_report")
def rca_report(number: str) -> dict:
    body = rca.save(number, rca.build(number))
    inc = _inc(number)
    try:
        up = upload_rca(number, body)
    except Exception as exc:                       # ServiceNow down: the RCA stays in the Cockpit; upload can be retried
        up = {"ok": False, "problem": None, "error": str(exc)}
        events.emit(number, "agent-rca", "rca_upload_failed", f"RCA → ServiceNow failed: {exc}"[:400], actor_type="system")
    prb = {"number": up.get("problem")}
    if inc and prb["number"]:
        _sn().work_note("incident", inc["sys_id"], f"[MI-AI] RCA draft ready and attached to problem {prb['number']}.")
    events.emit(number, "agent-rca", "rca_drafted",
                f"RCA draft ready ({len(body['five_whys'])} whys, {len(body['preventive_actions'])} preventive actions)"
                + (f"; problem {prb['number']}" if prb["number"] else ""), payload={"problem": prb["number"]})
    _post_template(number, "rca", channels=("exec",), actions=None,
                   extra={"problem": prb.get("number"), "preventive_actions": len(body.get("preventive_actions") or []),
                          "cause": ((body.get("root_cause") or {}).get("statement") or "").split(". ")[0].rstrip(".")})
    return {"problem": prb.get("number")}


@activity.defn(name="record_event")
def record_event(number: str, actor: str, kind: str, text: str, actor_type: str = "system") -> None:
    events.emit(number, actor, kind, text, actor_type=actor_type)


# ------------------------------------------------------------------ pollers (API pull, watermark kept in workflow)
async def _publish(subject: str, items: list[dict]) -> None:
    if not items:
        return
    nc = await nats.connect(settings.nats_url)
    try:
        js = nc.jetstream()
        for it in items:
            await js.publish(subject, json.dumps(it, default=str).encode())
    finally:
        await nc.close()


ITSM_STATUS = "itsm:intake"      # Redis hash: what the MI intake agent last did (Agents page, health check)


def _itsm_status(**kw: Any) -> None:
    try:
        import redis
        r = redis.Redis.from_url(settings.redis_url, decode_responses=True)
        r.hset(ITSM_STATUS, mapping={k: (json.dumps(v, default=str) if not isinstance(v, str) else v) for k, v in kw.items()})
        r.expire(ITSM_STATUS, 7 * 24 * 3600)
    except Exception:
        pass


def _sweep_due(seconds: int = 60) -> bool:
    try:
        import redis
        return bool(redis.Redis.from_url(settings.redis_url).set("itsm:sweep", "1", nx=True, ex=seconds))
    except Exception:
        return True


def sweep_major_incidents(sn: ServiceNow | None = None) -> list[dict]:
    """Every open major incident by the configured query: P1s and MIM Workbench proposed/accepted ones."""
    sn = sn or _sn()
    return sn.query("incident", f"{settings.snow_mi_query}^ORDERBYDESCsys_updated_on", limit=200, display="all")


@activity.defn(name="poll_itsm")
async def poll_itsm(watermark: str) -> str:
    """MI intake agent. Two reads, both routed by the intake router (events.itsm):
    1. every change since the watermark (raw UTC sys_updated_on with sysparm_display_value=all; 2 minutes of overlap,
       duplicates are dropped by the router), and
    2. once a minute and at start-up, a sweep of every open major incident (settings.snow_mi_query), so MIs that
       existed before the platform started, P2s promoted in the MIM Workbench, or changes missed because of a time-zone
       mismatch on the integration user are still picked up."""
    now = dt.datetime.now(dt.timezone.utc)
    try:
        sn = _sn()
        since = watermark
        try:
            since = (dt.datetime.strptime(watermark, "%Y-%m-%d %H:%M:%S") - dt.timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
        rows, offset = [], 0
        while True:
            page = sn.query("incident", f"sys_updated_on>={since}^ORDERBYsys_updated_on", limit=100, offset=offset,
                            display="all")
            rows += page
            if len(page) < 100 or offset >= 2000:
                break
            offset += 100
        swept: list[dict] = []
        if _sweep_due():
            swept = sweep_major_incidents(sn)
            _itsm_status(last_sweep=now.isoformat(), open_mis=len(swept),
                         open_mi_numbers=[r.get("number") for r in swept][:20])
        seen = {r.get("number") for r in rows}
        await _publish("events.itsm", rows + [r for r in swept if r.get("number") not in seen])
        raw = [str(r.get("_raw_sys_updated_on") or r.get("sys_updated_on") or "") for r in rows]
        new_wm = max([watermark] + [x for x in raw if len(x) == 19 and x[4] == "-"])
        _itsm_status(last_poll=now.isoformat(), changed=len(rows), watermark=new_wm, ok="1", error="")
        return new_wm
    except Exception as exc:
        _itsm_status(last_poll=now.isoformat(), ok="0", error=str(exc)[:300])
        raise


@activity.defn(name="poll_opsramp")
async def poll_opsramp(watermark: str) -> str:
    res = OpsRamp().search(f"startDate:{watermark}")["results"]
    await _publish("events.alerts", res)
    if not res:
        return watermark
    latest = max(r["updatedTime"] for r in res)
    return dt.datetime.fromisoformat(latest).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f 0000")


@activity.defn(name="load_workflow_def")
def load_workflow_def(number: str) -> dict:
    """The active workflow definition, recorded in this MI's history (a running MI keeps its version)."""
    from mi import workflowdef
    wf = workflowdef.active()
    wf.pop("created_at", None)
    events.emit(number, "mi-commander", "workflow_loaded", f"Workflow definition v{wf['version']} loaded",
                payload={"version": wf["version"]}, actor_type="system")
    return wf


@activity.defn(name="comms_tick")
def comms_tick() -> dict:
    from mi.agents import comms
    return comms.tick()


@activity.defn(name="teams_sync")
def teams_sync() -> dict:
    from mi import m365
    return m365.sync()


@activity.defn(name="awx_catalog_tick")
def awx_catalog_tick() -> int:
    """Keep the local AWX catalog current (change sync, full pass when due). Returns the next interval (s)."""
    from mi import awx_catalog
    from mi.clients.awx import mode
    if mode() != "off":
        try:
            awx_catalog.tick()
        except Exception as exc:                   # AWX down: shown on the catalog page, retried next time
            log.info("AWX catalog sync failed: %s", exc)
    return max(15, int(awx_catalog._setting("awx_catalog_delta_s", 60) or 60))


@activity.defn(name="health_checks")
def health_checks() -> int:
    """Run every connector's quick check, store results, alert on state changes. Returns the next interval (s)."""
    from mi import health
    health.record(health.run_all())
    return max(15, int(settings.health_interval_s))


@activity.defn(name="awx_plan")
def awx_plan(number: str, step: dict) -> dict:
    """Before approval: the four checks and the dry run (check mode) for a step mapped to an AWX job template.
    {"mapped": False} when the step runs through the built-in executor."""
    from mi import remediation
    try:
        return remediation.plan(number, step)
    except Exception as exc:                  # a broken AWX never stops the MI: the step is reported as blocked
        events.emit(number, remediation.AGENT, "awx_plan", f"AWX step {step.get('id')} blocked: {exc}"[:300])
        return {"mapped": True, "ok": False, "reason": str(exc)[:300], "checks": [], "targets": []}


@activity.defn(name="awx_execute")
def awx_execute(number: str, step: dict, approval_id: str | None) -> dict:
    """After approval: canary, batches, verification, rollback. Never retried automatically (not idempotent)."""
    from mi import remediation
    if step["tier"] >= 2:
        row = db.q1("SELECT status FROM mi_approval WHERE id=%s", (approval_id,)) if approval_id else None
        if not row or row["status"] != "approved":
            events.emit(number, "svc-executor", "policy_denied", f"Refused {step['action']}: no approved action record",
                        actor_type="system")
            return {"ok": False, "reason": "no approval"}

    def beat(job_id: int) -> None:
        try:
            activity.heartbeat({"job": job_id})
        except Exception:
            pass
    try:
        out = remediation.execute(number, step, approval_id, beat)
    except Exception as exc:
        out = {"ok": False, "reason": str(exc)[:300]}
    events.emit(number, "svc-executor", "action_executed" if out.get("ok") else "awx_failed",
                f"{step['id']} {step['name']} via AWX → " + (f"done on {', '.join(out.get('hosts_done', []))}" if out.get("ok")
                                                               else f"FAILED: {out.get('reason')}"),
                evidence=[f"approval:{approval_id}"] if approval_id else [], payload={"action": step["action"], "result": out})
    return out


ALL = [comms_tick, teams_sync, awx_catalog_tick, load_workflow_def, health_checks, set_stage, triage, propose_mi, declare_mi, reject_mi, summarize, investigate_lob, run_agent_step, run_runbook_agent,
       commander_merge, create_approval, escalate_approval, record_decision, execute_step,
       verify, resolve, record_event, poll_itsm, poll_opsramp, open_warroom, rca_report, awx_plan, awx_execute]
