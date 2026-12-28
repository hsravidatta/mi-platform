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
         "desc": "Each step: Tier 2/3 approval by a role allowed for its domain; only the Executor (or AWX) runs it. "
                 "Change records are your process's: the platform links the ones it finds, read only.", "config": {}},
        {"id": "monitor", "stage": "MONITORING", "title": "Verify and monitor", "kind": "system",
         "desc": "Runbook verification checks, then a quiet period before resolving.", "config": {"monitor_minutes": 10}},
        {"id": "rca", "stage": "RESOLVED", "title": "RCA agent", "kind": "agent", "agent": "agent-rca", "enabled": True,
         "desc": "Drafts the post-incident report and raises the ServiceNow problem."},
    ],
}


# ------------------------------------------------------------------ agent steps (added / removed by workflow admins)
# Where an agent step can run: (stage shown in, step it follows in the diagram, label, what it can do there)
HOOKS: dict[str, tuple[str, str, str, str]] = {
    "after_triage": ("QUALIFYING", "triage", "After triage, before the declaration decision",
                     "enrich the decision: business impact, a compliance or customer check"),
    "after_declare": ("DECLARED", "comms", "Right after declaration",
                      "notify or prepare: a vendor bridge, a regulator check, a customer-impact count"),
    "investigate": ("INVESTIGATING", "investigate", "In the parallel investigation",
                    "investigate alongside the LOB agents: its finding goes into Merge findings"),
    "before_remediate": ("MITIGATING", "merge", "After the findings are merged, before remediation",
                         "review the plan: risk, change freeze, blast radius (advice to the approver)"),
    "before_resolve": ("MONITORING", "monitor", "Before the MI is resolved",
                       "confirm recovery from another angle: synthetic checks, customer signals"),
    "after_resolve": ("RESOLVED", "rca", "After the MI is resolved",
                      "follow up: problem record review, lessons learned, a compliance record"),
}
TASK_AGENT = "task"            # the platform's own Task agent: runs the step's skills with the granted tools


def _clean_list(v, n: int = 30) -> list[str]:
    return [str(x).strip() for x in (v or []) if str(x).strip()][:n]


def validate_agent_step(st: dict, existing_ids: set[str]) -> dict:
    """An agent step as the editor sent it → the stored step (raises ValueError with a plain reason)."""
    import re
    from mi import skills as _skills, tool_catalog
    from mi.agents import registry as agent_registry
    hook = st.get("hook")
    if hook not in HOOKS:
        raise ValueError(f"where it runs: one of {', '.join(HOOKS)}")
    aid = str(st.get("agent") or "").strip()
    if aid != TASK_AGENT and not agent_registry.get(aid):
        raise ValueError(f"no registered agent '{aid}' (Admin → Agents), or use the platform's Task agent")
    sid = str(st.get("id") or "").strip()
    if not sid:
        base = re.sub(r"[^a-z0-9]+", "-", (st.get("title") or aid).lower()).strip("-")[:30] or "agent"
        sid, n = f"as-{base}", 2
        while sid in existing_ids:
            sid, n = f"as-{base}-{n}", n + 1
    if not re.match(r"^as-[a-z0-9-]{1,40}$", sid):
        raise ValueError("step id: as-<words>")
    c = st.get("config") or {}
    sk = _clean_list(c.get("skills"))
    unknown = [x for x in sk if not _skills.get(x)]
    if unknown:
        raise ValueError(f"unknown skill(s): {', '.join(unknown)}")
    tools = _clean_list(c.get("tools"))
    read = tool_catalog.read_names()
    bad = [t for t in tools if t not in read]
    if bad:
        raise ValueError(f"not available to agents (unknown, disabled or a write tool): {', '.join(bad)}")
    if aid == TASK_AGENT and not sk:
        raise ValueError("the Task agent works from skills: attach at least one")
    w = c.get("when") or {}
    when = {"keywords": [k.lower() for k in _clean_list(w.get("keywords"))],
            "services": _clean_list(w.get("services"), 20),
            "priorities": [int(p) for p in (w.get("priorities") or []) if str(p).isdigit() and 1 <= int(p) <= 5]}
    timeout = int(c.get("timeout_s") or 120)
    if not 10 <= timeout <= 900:
        raise ValueError("time limit: 10–900 seconds")
    a2a_skill = str(c.get("a2a_skill") or "investigate").strip()[:60]
    stage = HOOKS[hook][0]
    title = str(st.get("title") or "").strip()[:80] or ("Task agent" if aid == TASK_AGENT else agent_registry.get(aid)["name"])
    return {"id": sid, "stage": stage, "hook": hook, "title": title, "kind": "agent_step", "agent": aid,
            "enabled": st.get("enabled", True) is not False, "removable": True,
            "desc": str(st.get("desc") or "").strip()[:300],
            "config": {"a2a_skill": a2a_skill, "skills": sk, "tools": tools,
                       "instructions": str(c.get("instructions") or "").strip()[:4000],
                       "when": {k: v for k, v in when.items() if v}, "timeout_s": timeout,
                       "post_to_warroom": bool(c.get("post_to_warroom", True))}}


def place(steps: list[dict]) -> list[dict]:
    """Built-in steps in their order; each agent step right after the step its hook follows (in the order added)."""
    base = [x for x in steps if x.get("kind") != "agent_step"]
    custom = [x for x in steps if x.get("kind") == "agent_step"]
    out = []
    for b in base:
        out.append(b)
        out += [c for c in custom if HOOKS.get(c.get("hook"), ("", "", ""))[1] == b["id"]]
    out += [c for c in custom if c not in out]
    return out


def agent_steps(defn: dict, hook: str | None = None) -> list[dict]:
    return [x for x in defn.get("steps", []) if x.get("kind") == "agent_step" and (hook is None or x.get("hook") == hook)]


def for_incident(number: str) -> dict:
    """The definition this MI started with (its workflow_loaded event), else the active one."""
    ev = db.q1("SELECT payload FROM mi_event WHERE incident=%s AND kind='workflow_loaded' ORDER BY id DESC LIMIT 1", (number,))
    ver = ((ev or {}).get("payload") or {}).get("version")
    row = db.q1("SELECT version, body FROM mi_workflow_def WHERE version=%s", (ver,)) if ver else None
    return {"version": row["version"], **row["body"]} if row else active()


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
        body["steps"] = place(steps)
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
        if st.get("kind") == "agent_step" and not st.get("desc"):
            st["desc"] = HOOKS.get(st.get("hook"), ("", "", "", ""))[3].capitalize()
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
    remove = set(changes.get("remove_steps") or [])
    for sid in remove:
        st = step(new, sid)
        if not st:
            raise ValueError(f"no step {sid}")
        if st.get("kind") != "agent_step":
            raise ValueError(f"{st.get('title', sid)} is a built-in step: switch it off instead of removing it")
    new["steps"] = [x for x in new["steps"] if x["id"] not in remove]
    for raw in changes.get("add_steps") or []:
        ids = {x["id"] for x in new["steps"]}
        st = validate_agent_step({k: v for k, v in raw.items() if k != "id"}, ids)
        new["steps"].append(st)
    for s in new["steps"]:
        ch = (changes.get("steps") or {}).get(s["id"])
        if not ch or s.get("locked"):
            continue
        if s.get("kind") == "agent_step":
            merged = {**s, **{k: v for k, v in ch.items() if k in ("title", "desc", "enabled", "hook", "agent")},
                      "config": {**s.get("config", {}), **(ch.get("config") or {})}}
            s.clear()
            s.update(validate_agent_step(merged, set()))
            continue
        cc0 = ch.get("config") or {}
        if s["id"] == "investigate" and ("skills" in cc0 or "tools" in cc0):
            from mi import skills as _skills, tool_catalog
            sk, tl = _clean_list(cc0.get("skills", (s.get("config") or {}).get("skills"))), _clean_list(cc0.get("tools", (s.get("config") or {}).get("tools")))
            if [x for x in sk if not _skills.get(x)]:
                raise ValueError("unknown skill(s): " + ", ".join(x for x in sk if not _skills.get(x)))
            if [t for t in tl if t not in tool_catalog.read_names()]:
                raise ValueError("not available to agents: " + ", ".join(t for t in tl if t not in tool_catalog.read_names()))
            s.setdefault("config", {}).update(skills=sk, tools=tl)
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
        if s["id"] == "comms":
            for k, lo, hi in (("initial_minutes", 1, 120), ("every_minutes", 5, 240), ("auto_post_minutes", 0, 120)):
                if isinstance(cc.get(k), (int, float)) and lo <= cc[k] <= hi:
                    c[k] = int(cc[k])
        if s["id"] == "monitor" and isinstance(cc.get("monitor_minutes"), (int, float)) and 0 <= cc["monitor_minutes"] <= 240:
            c["monitor_minutes"] = int(cc["monitor_minutes"])
    new["steps"] = place(new["steps"])
    if new == body:
        return cur
    db.q("INSERT INTO mi_workflow_def (body, note, created_by) VALUES (%s,%s,%s)", (db.j(new), note or None, actor))
    from mi import runtime
    runtime.audit(actor, "workflow", f"v{active()['version']}", note or "updated")
    return active()
