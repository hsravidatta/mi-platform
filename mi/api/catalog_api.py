"""Catalog API: agents, tools and skills, and where each is used in the MI workflow.

Everyone signed in reads the catalog. Admins register tools (HTTP, MCP servers), author/import skills, attach skills
to agents and refresh agent cards. Workflow admins add agents, skills and tools to workflow steps (/api/workflow).
"""
from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import PlainTextResponse

from mi import db, skills, tool_catalog, workflowdef
from mi.agents import registry as agent_registry

router = APIRouter()


def _user(request: Request) -> dict:
    from mi.api.app import need_user
    return need_user(request)


def _admin(request: Request) -> dict:
    from mi.api.admin import admin
    return admin(request)


def _actor(u: dict) -> str:
    return f"{u.get('display', u['name'])} ({u['auth']})"


def _bad(exc: Exception) -> HTTPException:
    return HTTPException(400, str(exc))


# ------------------------------------------------------------------ agents
@router.get("/api/catalog/agents")
async def catalog_agents(request: Request) -> dict:
    from mi.api import cockpit as ck
    _user(request)
    fleet = await ck.agents()
    wf = await asyncio.to_thread(workflowdef.active)
    steps_by_agent: dict[str, list[dict]] = {}
    for st in wf["steps"]:
        if st.get("kind") == "agent_step":
            steps_by_agent.setdefault(st["agent"], []).append({"id": st["id"], "title": st["title"], "hook": st["hook"],
                                                               "enabled": st.get("enabled", True)})
    regs = {a["id"]: a for a in agent_registry.agents()}
    out = []
    for a in fleet["agents"]:
        rid = a["id"].removeprefix("agent-") if a.get("kind") != "platform" else None
        reg = regs.get(rid) if rid else None
        key = rid if reg else ("task" if a["id"] == "agent-task" else None)
        uses = steps_by_agent.get(key, []) if key else []
        if reg and a.get("in_workflow"):
            uses = [{"id": "investigate", "title": "Parallel investigation", "hook": "investigate", "enabled": True}] + uses
        out.append({**a, "registry_id": rid if reg else None, "can_add_to_workflow": bool(reg) or a["id"] == "agent-task",
                    "step_agent": key, "card_skills": ((reg or {}).get("card") or {}).get("skills") or [],
                    "card_at": (reg or {}).get("card_at"), "skill_packs": list((reg or {}).get("skills") or []),
                    "used_in": uses})
    return {"agents": out, "hooks": {k: {"stage": v[0], "label": v[2], "help": v[3]} for k, v in workflowdef.HOOKS.items()}}


@router.post("/api/admin/catalog/refresh-cards")
async def refresh_cards(request: Request) -> dict:
    _admin(request)
    done, failed = [], []
    for a in agent_registry.agents():
        try:
            card = await asyncio.to_thread(agent_registry.fetch_card, a["url"])
            db.q("UPDATE mi_agent SET card=%s, card_at=now() WHERE id=%s", (db.j(card), a["id"]))
            done.append(a["id"])
        except Exception as exc:
            failed.append({"id": a["id"], "error": f"{type(exc).__name__}: {exc}"[:200]})
    agent_registry.invalidate()
    return {"refreshed": done, "failed": failed}


@router.put("/api/admin/agents/{aid}/skills")
def agent_skills(aid: str, request: Request, body: dict = Body(...)) -> dict:
    u = _admin(request)
    if not agent_registry.get(aid):
        raise HTTPException(404, f"no registered agent {aid}")
    ids = [str(x) for x in body.get("skills") or []]
    unknown = [x for x in ids if not skills.get(x)]
    if unknown:
        raise HTTPException(400, f"unknown skill(s): {', '.join(unknown)}")
    db.q("UPDATE mi_agent SET skills=%s, updated_at=now() WHERE id=%s", (db.j(ids), aid))
    agent_registry.invalidate()
    from mi import runtime
    runtime.audit(_actor(u), "agents", aid, "skills: " + (", ".join(ids) or "none"))
    return {"ok": True, "skills": ids}


# ------------------------------------------------------------------ tools
@router.get("/api/catalog/tools")
def catalog_tools(request: Request) -> dict:
    u = _user(request)
    from mi import access
    is_admin = access.is_admin(u)
    srv = [tool_catalog.server_view(s["id"]) for s in tool_catalog.servers()] if is_admin else []
    return {"tools": tool_catalog.listing(), "servers": srv, "admin": is_admin}


@router.post("/api/admin/tools")
def save_tool(request: Request, body: dict = Body(...)) -> dict:
    u = _admin(request)
    try:
        return tool_catalog.save_http(body, _actor(u))
    except tool_catalog.ToolError as exc:
        raise _bad(exc)


@router.patch("/api/admin/tools/{name}")
def toggle_tool(name: str, request: Request, body: dict = Body(...)) -> dict:
    u = _admin(request)
    try:
        tool_catalog.set_enabled(name, bool(body.get("enabled")), _actor(u))
    except tool_catalog.ToolError as exc:
        raise _bad(exc)
    return {"ok": True}


@router.delete("/api/admin/tools/{name}")
def delete_tool(name: str, request: Request) -> dict:
    u = _admin(request)
    try:
        tool_catalog.delete(name, _actor(u))
    except tool_catalog.ToolError as exc:
        raise _bad(exc)
    return {"ok": True}


@router.post("/api/admin/tools/{name}/test")
async def test_tool(name: str, request: Request, body: dict = Body(default={})) -> dict:
    """Run a tool once with sample arguments (as the admin, through the same code path agents use, audited)."""
    u = _admin(request)
    from mi.tools import registry
    t = time.time()
    try:
        if name in registry.TOOLS:
            if registry.TOOLS[name][0] != 0:
                raise HTTPException(400, "write tools are run by the Executor only, after approval")
            res = await asyncio.to_thread(registry.TOOLS[name][1], body.get("args") or {})
        else:
            res = await asyncio.to_thread(tool_catalog.execute, name, body.get("args") or {})
        ok, err = True, None
    except HTTPException:
        raise
    except Exception as exc:
        res, ok, err = None, False, f"{type(exc).__name__}: {exc}"[:400]
    from mi import runtime
    runtime.audit(_actor(u), "tools", name, "test run: " + ("ok" if ok else (err or "failed")))
    return {"ok": ok, "error": err, "result": res, "ms": int((time.time() - t) * 1000)}


@router.post("/api/admin/mcp-servers")
async def save_server(request: Request, body: dict = Body(...)) -> dict:
    u = _admin(request)
    try:
        return await asyncio.to_thread(tool_catalog.save_server, body, _actor(u))
    except tool_catalog.ToolError as exc:
        raise _bad(exc)


@router.post("/api/admin/mcp-servers/{sid}/sync")
async def sync_server(sid: str, request: Request) -> dict:
    _admin(request)
    try:
        return await asyncio.to_thread(tool_catalog.sync_server, sid)
    except tool_catalog.ToolError as exc:
        raise _bad(exc)


@router.post("/api/admin/mcp-servers/{sid}/import")
def import_tools(sid: str, request: Request, body: dict = Body(...)) -> dict:
    u = _admin(request)
    try:
        return {"imported": tool_catalog.import_mcp(sid, list(body.get("tools") or []), _actor(u), list(body.get("ack") or []))}
    except tool_catalog.ToolError as exc:
        raise _bad(exc)


@router.delete("/api/admin/mcp-servers/{sid}")
def delete_server(sid: str, request: Request) -> dict:
    u = _admin(request)
    return {"removed_tools": tool_catalog.delete_server(sid, _actor(u))}


# ------------------------------------------------------------------ skills
@router.get("/api/catalog/skills")
def catalog_skills(request: Request) -> dict:
    _user(request)
    return {"skills": skills.listing(), "context_keys": ["number", "title", "priority", "stage", "symptoms", "impacted_cis",
                                                          "impacted_services", "hosts", "service"]}


@router.get("/api/catalog/skills/{sid}")
def skill_detail(sid: str, request: Request) -> dict:
    _user(request)
    sk = skills.get(sid)
    if not sk:
        raise HTTPException(404, f"no skill {sid}")
    return {**sk, "markdown": skills.to_markdown(sk), "versions": skills.versions(sid)}


@router.get("/api/catalog/skills/{sid}/SKILL.md")
def skill_md(sid: str, request: Request) -> PlainTextResponse:
    _user(request)
    sk = skills.get(sid)
    if not sk:
        raise HTTPException(404, f"no skill {sid}")
    return PlainTextResponse(skills.to_markdown(sk), media_type="text/markdown",
                             headers={"Content-Disposition": f'attachment; filename="{sid}-SKILL.md"'})


@router.post("/api/admin/skills")
def create_skill(request: Request, body: dict = Body(...)) -> dict:
    u = _admin(request)
    try:
        return skills.create(body, _actor(u))
    except skills.SkillError as exc:
        raise _bad(exc)


@router.post("/api/admin/skills/import")
def import_skill(request: Request, body: dict = Body(...)) -> dict:
    u = _admin(request)
    try:
        if body.get("id"):
            parsed = skills.parse(str(body.get("markdown") or ""))
            if parsed["id"] != body["id"]:
                raise skills.SkillError(f"the id in the front matter ({parsed['id']}) must stay {body['id']}: "
                                        "to make a copy, use New skill")
        return skills.import_markdown(str(body.get("markdown") or ""), _actor(u), bool(body.get("replace")))
    except skills.SkillError as exc:
        raise _bad(exc)


@router.put("/api/admin/skills/{sid}")
def update_skill(sid: str, request: Request, body: dict = Body(...)) -> dict:
    u = _admin(request)
    try:
        return skills.update(sid, body, _actor(u))
    except skills.SkillError as exc:
        raise _bad(exc)


@router.patch("/api/admin/skills/{sid}")
def toggle_skill(sid: str, request: Request, body: dict = Body(...)) -> dict:
    u = _admin(request)
    try:
        skills.set_enabled(sid, bool(body.get("enabled")), _actor(u))
    except skills.SkillError as exc:
        raise _bad(exc)
    return {"ok": True}


@router.delete("/api/admin/skills/{sid}")
def delete_skill(sid: str, request: Request) -> dict:
    u = _admin(request)
    try:
        skills.delete(sid, _actor(u))
    except skills.SkillError as exc:
        raise _bad(exc)
    return {"ok": True}


@router.post("/api/admin/skills/{sid}/try")
async def try_skill(sid: str, request: Request, body: dict = Body(...)) -> dict:
    """Run a skill's steps once for an MI with the Task agent (its tools granted for 'skill-try', 10 minutes)."""
    u = _admin(request)
    number = str(body.get("number") or "").strip()
    if not number or not db.q1("SELECT 1 AS x FROM mi_incident WHERE number=%s", (number,)):
        raise HTTPException(400, "choose an MI to try it on")
    sk = skills.get(sid)
    if not sk:
        raise HTTPException(404, f"no skill {sid}")
    from mi.agents import agent_steps, task
    f = await asyncio.to_thread(agent_steps.facts, number)
    packs = [{k: sk[k] for k in ("id", "name", "version", "description", "instructions", "tools", "steps")}]
    await asyncio.to_thread(tool_catalog.grant, number, task.AGENT, "skill-try", skills.tools_needed(packs), 10)
    res = await asyncio.to_thread(task.run, number, {"id": "skill-try", "title": f"Try {sk['name']}"}, packs, f)
    from mi import runtime
    runtime.audit(_actor(u), "skills", sid, f"tried on {number}")
    return {"facts": f, "applies": skills.applies(sk, f"{f.get('title', '')} {f.get('symptoms', '')}", f.get("impacted_services")),
            **{k: res[k] for k in ("status", "hypothesis", "report", "results")}}
