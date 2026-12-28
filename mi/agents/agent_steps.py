"""Running the agents a workflow admin added to the MI workflow (agent steps), and the skills/tools of the built-in
investigation step.

For each step: check its conditions (keywords, services, priority), collect its skills (the step's plus the agent's
own), grant the tools the step and those skills need to that agent for this incident only, then call the agent:
a registered A2A agent (``message/send`` with the step's A2A skill, the packs, the granted tools and the task) or the
platform's Task agent. The result is an event on the MI, optionally a war-room post, and, in the investigation, a
finding for Merge findings.
"""
from __future__ import annotations

from typing import Any

from mi import db, events, skills, tool_catalog, workflowdef
from mi.config import settings


def facts(number: str, base: dict | None = None) -> dict:
    """What skill steps can use in their arguments: {{number}}, {{title}}, {{priority}}, {{symptoms}},
    {{impacted_cis}}, {{impacted_services}}, {{hosts}}, {{service}}, {{stage}}."""
    inc = db.q1("SELECT number, title, priority, stage, service, ci, impacted_cis, impacted_services FROM mi_incident "
                "WHERE number=%s", (number,)) or {"number": number}
    out: dict[str, Any] = {"number": number, "title": inc.get("title") or "", "priority": inc.get("priority"),
                           "stage": inc.get("stage"), "impacted_cis": list(inc.get("impacted_cis") or ([inc["ci"]] if inc.get("ci") else [])),
                           "impacted_services": list(inc.get("impacted_services") or ([inc["service"]] if inc.get("service") else []))}
    out["symptoms"] = (base or {}).get("symptoms") or out["title"]
    for k in ("impacted_cis", "impacted_services"):
        if (base or {}).get(k):
            out[k] = list(base[k])
    try:
        from mi.agents import runbook
        sl = runbook.slots(number, f"{out['title']} {out['symptoms']}")
        out["hosts"], out["service"] = sl["hosts"], sl["service"] or ""
    except Exception:
        out["hosts"], out["service"] = [], ""
    return out


def matches(when: dict, f: dict) -> tuple[bool, str]:
    if not when:
        return True, "always"
    text = f"{f.get('title', '')} {f.get('symptoms', '')}".lower()
    why = []
    if when.get("keywords"):
        hit = [k for k in when["keywords"] if k in text]
        if not hit:
            return False, "none of its keywords in the incident (" + ", ".join(when["keywords"][:5]) + ")"
        why.append("matched " + ", ".join(hit[:3]))
    if when.get("services"):
        hit = [s for s in when["services"] if s in (f.get("impacted_services") or [])]
        if not hit:
            return False, "not one of its services (" + ", ".join(when["services"][:5]) + ")"
        why.append("service " + ", ".join(hit[:2]))
    if when.get("priorities"):
        if f.get("priority") not in when["priorities"]:
            return False, f"priority P{f.get('priority')} not in " + ", ".join(f"P{p}" for p in when["priorities"])
        why.append(f"P{f.get('priority')}")
    return True, "; ".join(why)


def _agent_skills(aid: str) -> list[str]:
    if aid == workflowdef.TASK_AGENT:
        return []
    from mi.agents import registry as agent_registry
    a = agent_registry.get(aid) or {}
    return list(a.get("skills") or [])


def prepare(number: str, agent_key: str, step_id: str, skill_ids: list[str], tool_names: list[str], f: dict) -> dict:
    """Packs to send and tools granted (step tools + tools the packs need), recorded for this incident."""
    packs, skipped = skills.for_run(skill_ids, f"{f.get('title', '')} {f.get('symptoms', '')}", f.get("impacted_services"))
    granted = tool_catalog.grant(number, agent_key, step_id, list(dict.fromkeys(tool_names + skills.tools_needed(packs))))
    return {"packs": packs, "skipped": skipped, "granted": granted}


def run(number: str, st: dict, extra: dict | None = None) -> dict:
    """One agent step. Never raises: an unreachable agent gives an 'inconclusive' result."""
    cfg = st.get("config") or {}
    aid = st["agent"]
    agent_key = "agent-task" if aid == workflowdef.TASK_AGENT else f"agent-{aid}"
    f = facts(number, extra)
    ok, why = matches(cfg.get("when") or {}, f)
    base = {"step": st["id"], "hook": st.get("hook"), "lob": st["id"], "agent": aid, "title": st.get("title")}
    if not ok:
        events.emit(number, agent_key, "agent_step_skipped", f"[{st.get('title')}] not run: {why}",
                    payload={**base, "why": why}, actor_type="system")
        return {**base, "status": "skipped", "hypothesis": why, "confidence": 0.0, "evidence": []}
    prep = prepare(number, agent_key, st["id"], list(cfg.get("skills") or []) + _agent_skills(aid), list(cfg.get("tools") or []), f)
    task = cfg.get("instructions") or ""
    try:
        if aid == workflowdef.TASK_AGENT:
            from mi.agents import task as task_agent
            res = task_agent.run(number, st, prep["packs"], f, task)
        else:
            from mi.agents import a2a_client
            try:
                from mi.agents import context as ctx
                pack = ctx.for_agents(number)
            except Exception:
                pack = {}
            data = {**f, "context": pack, "skills": prep["packs"], "granted_tools": prep["granted"], "task": task,
                    "step": st["id"], "hook": st.get("hook"),
                    "llm": {"mode": settings.llm_mode, "base_url": settings.litellm_url or "", "model": settings.model_fast}}
            res = a2a_client.investigate(aid, data, timeout=float(cfg.get("timeout_s") or 120),
                                         skill=cfg.get("a2a_skill") or "investigate",
                                         text=f"{st.get('title')} for {number}" + (f": {task[:200]}" if task else ""))
            try:
                from mi import usage
                usage.record_remote(number, agent_key, res.pop("llm_usage", None))
            except Exception:
                pass
    except Exception as exc:
        res = {"status": "inconclusive", "hypothesis": f"{st.get('title')}: agent unavailable ({type(exc).__name__}: {exc})"[:400],
               "confidence": 0.0, "evidence": []}
    out = {**res, **base, "skills": [p["id"] for p in prep["packs"]], "skills_skipped": prep["skipped"],
           "granted_tools": prep["granted"], "why": why}
    out.setdefault("status", "informational")
    out.setdefault("confidence", 0.0)
    out.setdefault("evidence", [])
    label = out["status"].replace("_", " ")
    events.emit(number, agent_key, "agent_step", f"[{st.get('title')}] [{label}] {out.get('hypothesis', '')}"[:900],
                evidence=out.get("evidence") or [],
                payload={**base, "status": out["status"], "confidence": out.get("confidence"), "skills": out["skills"],
                         "granted_tools": out["granted_tools"], "why": why, "via": "Task agent" if aid == "task" else "A2A"})
    if cfg.get("post_to_warroom", True) and out["status"] != "skipped":
        try:
            from mi import warroom
            body = out.get("report") or out.get("hypothesis") or ""
            warroom.post(number, st.get("title") or aid, "agent", f"{st.get('title')}: {body}"[:3000], classify_it=False)
        except Exception:
            pass
    return out


def investigate_extras(number: str, lob: str, base_ctx: dict) -> dict:
    """Skills and tools of the built-in investigation step (plus the agent's own skills) for one LOB agent."""
    wf = workflowdef.for_incident(number)
    cfg = workflowdef.step(wf, "investigate").get("config") or {}
    sk = list(cfg.get("skills") or []) + _agent_skills(lob)
    if not sk and not cfg.get("tools"):
        return {}
    f = facts(number, base_ctx)
    prep = prepare(number, f"agent-{lob}", "investigate", sk, list(cfg.get("tools") or []), f)
    return {**{k: v for k, v in f.items() if k not in base_ctx}, "skills": prep["packs"], "granted_tools": prep["granted"]}
