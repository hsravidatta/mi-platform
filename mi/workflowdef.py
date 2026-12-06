"""The editable Major Incident workflow definition (versioned).

The Temporal workflow code is fixed and durable; what it does at each step comes from the ACTIVE definition, loaded
once when an MI starts (so a running MI keeps the version it started with). Workflow admins edit it in the Cockpit
(Workflow page); everyone else sees it read-only, with the agents that are active in it.
"""
from __future__ import annotations

import copy
from typing import Any

from mi import db

SQL = """
CREATE TABLE IF NOT EXISTS mi_workflow_def (
  version SERIAL PRIMARY KEY,
  body JSONB NOT NULL,
  note TEXT,
  created_by TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

DEFAULT: dict[str, Any] = {
    "name": "Major Incident lifecycle",
    "steps": [
        {"id": "intake", "stage": "DETECTED", "title": "Intake", "kind": "system", "locked": True,
         "desc": "MI intake agent: a P1 or MIM Workbench proposed/accepted incident in ServiceNow, or correlated "
                 "OpsRamp alerts, starts one durable workflow per MI."},
        {"id": "context", "stage": "QUALIFYING", "title": "Context agent", "kind": "agent", "agent": "agent-context",
         "locked": True, "desc": "CMDB impact, changes in the 72 h before, open problems, ITOM / OpsRamp / Dynatrace / "
                                 "AppDynamics alerts and Splunk errors: one context pack, refreshed every 10 minutes."},
        {"id": "triage", "stage": "QUALIFYING", "title": "Triage", "kind": "agent", "agent": "mi-commander", "locked": True,
         "desc": "MI Commander: reads the Context agent's pack, recommends declaring or not, and picks the "
                 "investigating agents by their triggers."},
        {"id": "declare", "stage": "QUALIFYING", "title": "Declaration approval", "kind": "approval",
         "desc": "A human declares or rejects (Cockpit, Teams or ServiceNow). Never automatic; escalates if unanswered.",
         "config": {"tier": 2, "escalation_minutes": [15, 30, 60]}},
        {"id": "warroom", "stage": "DECLARED", "title": "War room + Teams channels", "kind": "system", "enabled": True,
         "desc": "Opens the war room, invites on-call SMEs, binds the MI's Teams war-room and exec channels."},
        {"id": "summary", "stage": "DECLARED", "title": "Summary agent", "kind": "agent", "agent": "agent-summary",
         "enabled": True, "desc": "Versioned Major Incident Summary at declaration and every stage change "
                                  "(ServiceNow work note); the Comms agent writes from it."},
        {"id": "comms", "stage": "DECLARED", "title": "Comms agent", "kind": "agent", "agent": "agent-comms",
         "enabled": True, "desc": "Drafts the war-room and executive updates: the initial notification, then every "
                                  "N minutes or at each milestone, whichever comes first. The MI owner approves "
                                  "(and may edit) each one; MIM managers can push an update at any time.",
         "config": {"initial_minutes": 15, "every_minutes": 30, "auto_post_minutes": 0}},
        {"id": "investigate", "stage": "INVESTIGATING", "title": "Parallel investigation (A2A)", "kind": "parallel",
         "desc": "Registered agents whose triggers match the incident, plus the Runbook agent, all at the same time.",
         "config": {"agents": {}, "runbook": True, "default_new_agents": True}},
        {"id": "merge", "stage": "INVESTIGATING", "title": "Merge findings", "kind": "agent", "agent": "mi-commander",
         "locked": True, "desc": "Picks the best-supported cause and the remediation plan."},
        {"id": "remediate", "stage": "MITIGATING", "title": "Remediation", "kind": "approval",
         "desc": "Each step: Tier 2/3 approval by a role allowed for its domain; Tier 3 raises an emergency change; "
                 "only the Executor runs it.", "config": {"tier3_emergency_change": True}},
        {"id": "monitor", "stage": "MONITORING", "title": "Verify and monitor", "kind": "system",
         "desc": "Runbook verification checks, then a quiet period before resolving.", "config": {"monitor_minutes": 10}},
        {"id": "rca", "stage": "RESOLVED", "title": "RCA agent", "kind": "agent", "agent": "agent-rca", "enabled": True,
         "desc": "Drafts the post-incident report and raises the ServiceNow problem."},
    ],
}


def init() -> None:
    db.q(SQL)
    if not db.q1("SELECT 1 AS x FROM mi_workflow_def LIMIT 1"):
        db.q("INSERT INTO mi_workflow_def (body, note, created_by) VALUES (%s, 'initial version', 'seed')",
             (db.j(DEFAULT),))
        return
    # platform upgrade: steps added in a new release are inserted at their default position, as a new version
    cur = active()
    have = {x["id"] for x in cur["steps"]}
    missing = [x for x in DEFAULT["steps"] if x["id"] not in have]
    if missing:
        body = {k: v for k, v in cur.items() if k not in ("version", "note", "created_by", "created_at")}
        steps = []
        for d in DEFAULT["steps"]:
            mine = next((x for x in body["steps"] if x["id"] == d["id"]), None)
            if mine and d["id"] in ("intake", "summary"):
                mine = {**mine, "desc": d["desc"]}
            steps.append(mine or copy.deepcopy(d))
        steps += [x for x in body["steps"] if x["id"] not in {d["id"] for d in DEFAULT["steps"]}]
        body["steps"] = steps
        db.q("INSERT INTO mi_workflow_def (body, note, created_by) VALUES (%s,%s,'upgrade')",
             (db.j(body), "platform upgrade: added " + ", ".join(x["title"] for x in missing)))


def active() -> dict:
    row = db.q1("SELECT version, body, note, created_by, created_at FROM mi_workflow_def ORDER BY version DESC LIMIT 1")
    if not row:
        return {"version": 0, **copy.deepcopy(DEFAULT)}
    body = copy.deepcopy(row["body"])
    texts = {d["id"]: d["desc"] for d in DEFAULT["steps"]}
    for st in body.get("steps", []):          # descriptions are platform text, not settings: always the current ones
        st["desc"] = texts.get(st["id"], st.get("desc", ""))
    return {"version": row["version"], "note": row["note"], "created_by": row["created_by"],
            "created_at": row["created_at"], **body}


def history() -> list[dict]:
    return db.q("SELECT version, note, created_by, created_at FROM mi_workflow_def ORDER BY version DESC LIMIT 50")


def step(defn: dict, sid: str) -> dict:
    return next((s for s in defn["steps"] if s["id"] == sid), {})


def cfg(defn: dict, sid: str, key: str, default: Any = None) -> Any:
    return (step(defn, sid).get("config") or {}).get(key, default)


def enabled(defn: dict, sid: str) -> bool:
    s = step(defn, sid)
    return bool(s) and s.get("enabled", True)


def agent_enabled(defn: dict, aid: str) -> bool:
    m = cfg(defn, "investigate", "agents", {}) or {}
    return bool(m.get(aid, cfg(defn, "investigate", "default_new_agents", True)))


def save(changes: dict, actor: str, note: str = "") -> dict:
    """Apply the editable parts only (locked steps, ids and order can't change) and store a new version."""
    cur = active()
    body = {k: v for k, v in cur.items() if k not in ("version", "note", "created_by", "created_at")}
    new = copy.deepcopy(body)
    for s in new["steps"]:
        ch = (changes.get("steps") or {}).get(s["id"])
        if not ch or s.get("locked"):
            continue
        if "enabled" in ch and "enabled" in s:
            s["enabled"] = bool(ch["enabled"])
        c = s.setdefault("config", {})
        cc = ch.get("config") or {}
        if s["id"] == "declare":
            if cc.get("tier") in (2, 3):
                c["tier"] = cc["tier"]
            esc = cc.get("escalation_minutes")
            if isinstance(esc, list) and 1 <= len(esc) <= 5 and all(isinstance(x, (int, float)) and 1 <= x <= 1440 for x in esc):
                c["escalation_minutes"] = [int(x) for x in esc]
        if s["id"] == "investigate":
            if isinstance(cc.get("agents"), dict):
                c["agents"] = {str(k): bool(v) for k, v in cc["agents"].items()}
            for k in ("runbook", "default_new_agents"):
                if k in cc:
                    c[k] = bool(cc[k])
        if s["id"] == "remediate" and "tier3_emergency_change" in cc:
            c["tier3_emergency_change"] = bool(cc["tier3_emergency_change"])
        if s["id"] == "comms":
            for k, lo, hi in (("initial_minutes", 1, 120), ("every_minutes", 5, 240), ("auto_post_minutes", 0, 120)):
                if isinstance(cc.get(k), (int, float)) and lo <= cc[k] <= hi:
                    c[k] = int(cc[k])
        if s["id"] == "monitor" and isinstance(cc.get("monitor_minutes"), (int, float)) and 0 <= cc["monitor_minutes"] <= 240:
            c["monitor_minutes"] = int(cc["monitor_minutes"])
    if new == body:
        return cur
    db.q("INSERT INTO mi_workflow_def (body, note, created_by) VALUES (%s,%s,%s)", (db.j(new), note or None, actor))
    from mi import runtime
    runtime.audit(actor, "workflow", f"v{active()['version']}", note or "updated")
    return active()
