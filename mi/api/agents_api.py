"""Agent registry and workflow APIs.

Everyone signed in: see registered agents (what they do, health, whether they're in the workflow), the active
workflow and each MI's run trace. Admins: register / edit / test / disable agents. Workflow admins (capability
`workflow_admin`) and admins: change the workflow.
"""
from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, Body, HTTPException, Request

from mi import access, db, runtime, workflowdef
from mi.agents import registry as agent_registry
from mi.tools import registry as tool_registry

router = APIRouter()


def _user(request: Request) -> dict:
    from mi.api.app import need_user
    return need_user(request)


def _admin(request: Request) -> dict:
    from mi.api.admin import admin
    return admin(request)


def _actor(u: dict) -> str:
    return f"{u.get('display', u['name'])} ({u['auth']})"


def can_edit_workflow(u: dict) -> bool:
    return access.is_admin(u) or access.can(u["role"], "workflow_admin")


# ------------------------------------------------------------------ registry (read)
@router.get("/api/agents/registry")
def list_registry(request: Request) -> dict:
    _user(request)
    wf = workflowdef.active()
    return {"agents": [{**agent_registry.public(a), "in_workflow": a["enabled"] and workflowdef.agent_enabled(wf, a["id"])}
                       for a in agent_registry.agents()],
            "tools": [{"name": n, "tier": t, "description": d} for n, (t, _, d) in tool_registry.TOOLS.items() if t == 0]
            + [{"name": d["name"], "tier": 0, "description": d["description"] or d["title"], "kind": d["kind"]}
               for d in __import__("mi.tool_catalog", fromlist=["x"]).defs(True)]}


# ------------------------------------------------------------------ registry (admin)
@router.post("/api/admin/agents/discover")
async def discover(request: Request, body: dict = Body(...)) -> dict:
    _admin(request)
    url = (body.get("url") or "").strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "URL must start with http:// or https://")
    t = time.time()
    try:
        card = await asyncio.to_thread(agent_registry.fetch_card, url)
    except Exception as exc:
        raise HTTPException(400, f"No A2A agent card at {url}/.well-known/agent-card.json: {type(exc).__name__}: {exc}")
    skills = card.get("skills") or []
    tags = sorted({t for s in skills for t in (s.get("tags") or [])})
    return {"card": card, "latency_ms": int((time.time() - t) * 1000),
            "suggested": {"name": card.get("name"), "description": card.get("description", ""),
                          "functions": [s.get("description") or s.get("name") for s in skills],
                          "triggers": {"keywords": tags[:10], "on_every_p1": False}}}


def _clean(body: dict, partial: bool = False) -> dict:
    out = {}
    for f in ("name", "description", "owner", "url", "repo"):
        if f in body:
            out[f] = (body[f] or "").strip()
    if "url" in out and not out["url"].startswith(("http://", "https://")):
        raise HTTPException(400, "url must start with http:// or https://")
    if "functions" in body:
        out["functions"] = db.j([str(x).strip() for x in body["functions"] if str(x).strip()][:20])
    if "triggers" in body:
        tr = body["triggers"] or {}
        out["triggers"] = db.j({"keywords": [str(k).strip().lower() for k in tr.get("keywords", []) if str(k).strip()][:30],
                                "services": [str(k).strip() for k in tr.get("services", []) if str(k).strip()][:20],
                                "on_every_p1": bool(tr.get("on_every_p1")), "always": bool(tr.get("always"))})
    if "tools" in body:
        from mi import tool_catalog
        read = tool_catalog.read_names()
        bad = [x for x in body["tools"] if x not in read]
        if bad:
            raise HTTPException(400, f"not read-only tools (agents can't get write tools): {', '.join(bad)}")
        out["tools"] = db.j(list(body["tools"]))
    if "timeout_s" in body:
        ts = int(body["timeout_s"])
        if not 5 <= ts <= 600:
            raise HTTPException(400, "timeout_s must be 5–600")
        out["timeout_s"] = ts
    if "enabled" in body:
        out["enabled"] = bool(body["enabled"])
    if body.get("a2a_key"):
        out["a2a_key"] = runtime.encrypt(body["a2a_key"])
    if not partial:
        for f in ("name", "url"):
            if not out.get(f):
                raise HTTPException(400, f"{f} is required")
    return out


@router.post("/api/admin/agents")
def register(request: Request, body: dict = Body(...)) -> dict:
    u = _admin(request)
    aid = (body.get("id") or "").strip().lower()
    if not agent_registry.valid_id(aid):
        raise HTTPException(400, "id: lowercase letters, digits, - or _ (2–31 characters), e.g. messaging")
    if agent_registry.get(aid) or aid in ("commander", "runbook", "summary", "scribe", "rca", "executor"):
        raise HTTPException(409, "an agent with this id exists")
    vals = _clean(body)
    tool_key = agent_registry.new_key()
    vals.update(id=aid, hosting="external", tool_key=runtime.encrypt(tool_key), created_by=_actor(u))
    if "a2a_key" not in vals:
        vals["a2a_key"] = runtime.encrypt(agent_registry.new_key())
    cols = ", ".join(vals)
    db.q(f"INSERT INTO mi_agent ({cols}) VALUES ({', '.join(['%s'] * len(vals))})", tuple(vals.values()))
    agent_registry.invalidate()
    runtime.audit(_actor(u), "agent", aid, f"registered {vals.get('url')}")
    a = agent_registry.get(aid)
    return {"ok": True, "agent": agent_registry.public(a), "tool_key": tool_key, "a2a_key": agent_registry.a2a_key(a),
            "note": "Give these two keys to the agent's owner now; they are not shown again. The agent sends "
                    "X-Agent-Key: <tool_key> to /tools/<name>, and must accept X-API-Key: <a2a_key> from the platform."}


@router.patch("/api/admin/agents/{aid}")
def update(aid: str, request: Request, body: dict = Body(...)) -> dict:
    u = _admin(request)
    if not agent_registry.get(aid):
        raise HTTPException(404, "agent not found")
    vals = _clean(body, partial=True)
    if vals:
        sets = ", ".join(f"{k}=%s" for k in vals)
        db.q(f"UPDATE mi_agent SET {sets}, updated_at=now() WHERE id=%s", (*vals.values(), aid))
        agent_registry.invalidate()
        runtime.audit(_actor(u), "agent", aid, "updated " + ", ".join(k for k in vals if k != "a2a_key")
                      + (" (A2A key changed)" if "a2a_key" in vals else ""))
    return {"ok": True, "changed": [k for k in vals]}


@router.post("/api/admin/agents/{aid}/rotate-keys")
def rotate(aid: str, request: Request) -> dict:
    u = _admin(request)
    if not agent_registry.get(aid):
        raise HTTPException(404, "agent not found")
    tool_key, a2a_key = agent_registry.new_key(), agent_registry.new_key()
    db.q("UPDATE mi_agent SET tool_key=%s, a2a_key=%s, updated_at=now() WHERE id=%s",
         (runtime.encrypt(tool_key), runtime.encrypt(a2a_key), aid))
    agent_registry.invalidate()
    runtime.audit(_actor(u), "agent", aid, "keys rotated")
    return {"tool_key": tool_key, "a2a_key": a2a_key}


@router.post("/api/admin/agents/{aid}/test")
async def test_agent(aid: str, request: Request) -> dict:
    u = _admin(request)
    a = agent_registry.get(aid)
    if not a:
        raise HTTPException(404, "agent not found")
    steps = []
    t = time.time()
    try:
        card = await asyncio.to_thread(agent_registry.fetch_card, a["url"])
        db.q("UPDATE mi_agent SET card=%s, card_at=now() WHERE id=%s", (db.j(card), aid))
        steps.append({"name": "Agent card", "status": "ok", "detail": f"{card.get('name')} v{card.get('version', '?')}, "
                      f"{len(card.get('skills', []))} skill(s)", "ms": int((time.time() - t) * 1000)})
    except Exception as exc:
        steps.append({"name": "Agent card", "status": "fail", "detail": f"{type(exc).__name__}: {exc}",
                      "hint": "Is the agent running and reachable from this host? Firewall / proxy?"})
        return {"status": "fail", "steps": steps}
    t = time.time()
    try:
        from mi.agents import a2a_client
        f = await asyncio.to_thread(a2a_client.investigate, aid, agent_registry.sample_context(), 30)
        steps.append({"name": "A2A message/send (sample incident)", "status": "ok",
                      "detail": f"returned status '{f.get('status')}': {str(f.get('hypothesis', ''))[:160]}",
                      "ms": int((time.time() - t) * 1000)})
    except Exception as exc:
        steps.append({"name": "A2A message/send (sample incident)", "status": "fail", "detail": str(exc)[:300],
                      "hint": "401: the agent doesn't accept the platform's A2A key; 5xx: agent error (see its logs)"})
    agent_registry.invalidate()
    status = "fail" if any(s["status"] == "fail" for s in steps) else "ok"
    runtime.audit(_actor(u), "test", f"agent:{aid}", status)
    return {"status": status, "steps": steps}


@router.delete("/api/admin/agents/{aid}")
def delete(aid: str, request: Request) -> dict:
    u = _admin(request)
    a = agent_registry.get(aid)
    if not a:
        raise HTTPException(404, "agent not found")
    if a["hosting"] == "platform-repo":
        raise HTTPException(400, "agents shipped with the platform can be disabled, not deleted")
    db.q("DELETE FROM mi_agent WHERE id=%s", (aid,))
    agent_registry.invalidate()
    runtime.audit(_actor(u), "agent", aid, "deleted")
    return {"ok": True}


# ------------------------------------------------------------------ workflow
@router.get("/api/workflow")
def get_workflow(request: Request) -> dict:
    u = _user(request)
    wf = workflowdef.active()
    agents = [{"id": a["id"], "name": a["name"], "enabled": a["enabled"], "owner": a["owner"],
               "in_workflow": a["enabled"] and workflowdef.agent_enabled(wf, a["id"]), "triggers": a["triggers"],
               "functions": a["functions"], "hosting": a["hosting"]} for a in agent_registry.agents()]
    return {"workflow": wf, "agents": agents, "history": workflowdef.history(), "can_edit": can_edit_workflow(u)}


@router.put("/api/workflow")
def put_workflow(request: Request, body: dict = Body(...)) -> dict:
    u = _user(request)
    if not can_edit_workflow(u):
        raise HTTPException(403, "Only workflow admins (capability workflow_admin) or admins can change the workflow")
    try:
        wf = workflowdef.save(body.get("changes") or {}, _actor(u), (body.get("note") or "")[:200])
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, "version": wf["version"]}


@router.get("/api/mi/{number}/trace")
def trace(number: str, request: Request) -> dict:
    """What the workflow did for this MI: version, each step's status and the agents it called."""
    _user(request)
    ev = db.q("SELECT id, ts, actor, kind, summary, payload FROM mi_event WHERE incident=%s ORDER BY id", (number,))
    ver = next(((e["payload"] or {}).get("version") for e in ev if e["kind"] == "workflow_loaded"), None)
    tri = next((e for e in ev if e["kind"] == "triage"), None)
    reasons = ((tri or {}).get("payload") or {}).get("agent_reasons", {})

    def first(*kinds, contains=None):
        for e in ev:
            if e["kind"] in kinds and (contains is None or contains in e["summary"]):
                return e
        return None

    def ts(e):
        return e["ts"] if e else None

    calls = [{"agent": e["actor"], "ts": e["ts"], "status": e["summary"].split("]")[0].strip("[") if e["summary"].startswith("[") else "",
              "summary": e["summary"], "why": reasons.get(e["actor"].removeprefix("agent-"))}
             for e in ev if e["kind"] == "finding"]
    runbook = first("runbook_match")
    steps = {
        "intake": ts(ev[0]) if ev else None, "triage": ts(tri), "declare": ts(first("mi_declared")),
        "warroom": ts(first("warroom_opened")), "summary": ts(first("summary_updated")),
        "investigate": ts(calls[0]) if calls else None, "merge": ts(first("hypothesis", "investigation_open")),
        "remediate": ts(first("action_executed", "awaiting_manual")), "monitor": ts(first("verify", "manual_resolution")),
        "rca": ts(first("rca_drafted")),
    }
    for e in ev:                                   # agent steps added to the workflow: run (or skipped) and why
        if e["kind"] in ("agent_step", "agent_step_skipped"):
            pl = e["payload"] or {}
            steps.setdefault(pl.get("step"), e["ts"])
            calls.append({"agent": e["actor"], "ts": e["ts"], "status": pl.get("status") or "skipped",
                          "summary": e["summary"], "why": f"agent step '{pl.get('title')}' ({pl.get('hook')}): {pl.get('why', '')}"})
    return {"number": number, "workflow_version": ver, "steps": steps, "agent_calls": calls,
            "selected": reasons, "runbook": runbook["summary"] if runbook else None,
            "approvals": db.q("SELECT id, tier, status, decided_by, created_at, decided_at FROM mi_approval "
                              "WHERE incident=%s ORDER BY created_at", (number,))}
