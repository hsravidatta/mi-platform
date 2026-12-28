"""Skill catalog: reusable know-how that agents are given for a job.

Two kinds:

* **Instruction packs** (this table): a SKILL.md-style package of *instructions* (markdown: how to approach the job,
  what to look for, what to report), the *tools* it needs, optional deterministic *steps* (tool calls with arguments
  filled from the incident, e.g. ``{"host": "{{hosts.0}}"}``) and *when* it applies (keywords / services). Authored in
  the Cockpit, imported as SKILL.md, or bundled with the platform (``knowledge/skills/<id>/SKILL.md``). Versioned.
* **A2A skills**: what each registered agent advertises on its agent card. Read-only here; a workflow agent step picks
  which one to invoke.

Attached to an agent (always given to it) or to a workflow step (given to every agent running that step). At run
time the agent receives the packs in the A2A request (``skills``), and the platform grants the tools the packs need
for that incident only (``mi.tool_catalog.grant``). Agents in rules mode run the steps; with an LLM they also follow
the instructions.
"""
from __future__ import annotations

import pathlib
import re
from typing import Any

import yaml

from mi import db

SQL = """
CREATE TABLE IF NOT EXISTS mi_skill (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  version INT NOT NULL DEFAULT 1,
  instructions TEXT NOT NULL DEFAULT '',
  tools JSONB NOT NULL DEFAULT '[]',
  steps JSONB NOT NULL DEFAULT '[]',            -- [{tool, args:{k: "{{path|fallback}}"}, label}]
  "when" JSONB NOT NULL DEFAULT '{}',           -- {keywords:[], services:[]}; empty = always
  source TEXT NOT NULL DEFAULT 'authored',      -- authored | imported | bundled
  enabled BOOLEAN NOT NULL DEFAULT true,
  created_by TEXT,
  updated_by TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS mi_skill_version (
  id BIGSERIAL PRIMARY KEY,
  skill TEXT NOT NULL,
  version INT NOT NULL,
  body JSONB NOT NULL,
  by TEXT,
  at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE mi_agent ADD COLUMN IF NOT EXISTS skills JSONB NOT NULL DEFAULT '[]';
"""
ID_RE = r"^[a-z][a-z0-9-]{1,48}$"
BUNDLED = pathlib.Path(__file__).resolve().parent.parent / "knowledge" / "skills"
FIELDS = ("name", "description", "instructions", "tools", "steps", "when")


class SkillError(Exception):
    pass


def init() -> None:
    db.q(SQL)
    for f in sorted(BUNDLED.glob("*/SKILL.md")):
        try:
            sk = parse(f.read_text(encoding="utf-8"), f.parent.name)
        except SkillError:
            continue
        cur = get(sk["id"])
        if not cur:
            _write(sk, "bundled", "platform", new=True)


# ------------------------------------------------------------------ SKILL.md
def parse(text: str, default_id: str = "") -> dict:
    m = re.match(r"^\ufeff?---\s*\n(.*?)\n---\s*\n?(.*)$", text or "", re.S)
    if not m:
        raise SkillError("a SKILL.md starts with a front matter block between --- lines (name, description, tools …)")
    try:
        meta = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError as exc:
        raise SkillError(f"front matter is not valid YAML: {exc}".splitlines()[0])
    if not isinstance(meta, dict):
        raise SkillError("front matter must be key: value pairs")
    sid = str(meta.get("id") or default_id or re.sub(r"[^a-z0-9]+", "-", str(meta.get("name", "")).lower()).strip("-"))
    return {"id": sid, "name": str(meta.get("name") or sid), "description": str(meta.get("description") or ""),
            "instructions": m.group(2).strip(), "tools": list(meta.get("tools") or []),
            "steps": list(meta.get("steps") or []), "when": dict(meta.get("when") or {})}


def to_markdown(sk: dict) -> str:
    meta = {"id": sk["id"], "name": sk["name"], "description": sk["description"], "version": sk.get("version", 1)}
    if sk.get("tools"):
        meta["tools"] = sk["tools"]
    if sk.get("when"):
        meta["when"] = sk["when"]
    if sk.get("steps"):
        meta["steps"] = sk["steps"]
    return "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True).strip() + "\n---\n\n" + (sk.get("instructions") or "") + "\n"


# ------------------------------------------------------------------ validation and storage
def _validate(sk: dict) -> dict:
    from mi import tool_catalog
    sid = str(sk.get("id") or "").strip().lower()
    if not re.match(ID_RE, sid):
        raise SkillError("id: lower-case letters, digits and dashes, e.g. edge-outage-check")
    name = str(sk.get("name") or "").strip()
    if not name:
        raise SkillError("a name is required")
    read = tool_catalog.read_names()
    tools = [str(t).strip() for t in sk.get("tools") or [] if str(t).strip()]
    steps = []
    for i, st in enumerate(sk.get("steps") or [], 1):
        if not isinstance(st, dict) or not st.get("tool"):
            raise SkillError(f"step {i}: needs a tool")
        args = st.get("args") or {}
        if not isinstance(args, dict):
            raise SkillError(f"step {i}: args must be key: value pairs")
        steps.append({"tool": str(st["tool"]), "args": args, "label": str(st.get("label") or "")[:120]})
    need = list(dict.fromkeys(tools + [s["tool"] for s in steps]))
    bad = [t for t in need if t not in read]
    if bad:
        raise SkillError(f"not available to agents (unknown, disabled or a write tool): {', '.join(bad)}")
    when = sk.get("when") or {}
    when = {"keywords": [str(k).strip().lower() for k in when.get("keywords") or [] if str(k).strip()][:30],
            "services": [str(k).strip() for k in when.get("services") or [] if str(k).strip()][:20]}
    instr = str(sk.get("instructions") or "")
    if len(instr) > 20000:
        raise SkillError("instructions: at most 20,000 characters")
    return {"id": sid, "name": name[:120], "description": str(sk.get("description") or "")[:500], "instructions": instr,
            "tools": need, "steps": steps, "when": {k: v for k, v in when.items() if v}}


def _write(sk: dict, source: str, by: str, new: bool) -> dict:
    sk = _validate(sk)
    cur = get(sk["id"])
    if new and cur:
        raise SkillError(f"a skill with id {sk['id']} exists")
    if not new and not cur:
        raise SkillError(f"no skill {sk['id']}")
    if cur and all(cur[k] == sk[k] for k in FIELDS):
        return cur
    version = (cur["version"] + 1) if cur else 1
    db.q("""INSERT INTO mi_skill (id, name, description, version, instructions, tools, steps, "when", source, created_by, updated_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name, description=EXCLUDED.description, version=EXCLUDED.version,
              instructions=EXCLUDED.instructions, tools=EXCLUDED.tools, steps=EXCLUDED.steps, "when"=EXCLUDED."when",
              updated_by=EXCLUDED.updated_by, updated_at=now()""",
         (sk["id"], sk["name"], sk["description"], version, sk["instructions"], db.j(sk["tools"]), db.j(sk["steps"]),
          db.j(sk["when"]), source, by, by))
    db.q("INSERT INTO mi_skill_version (skill, version, body, by) VALUES (%s,%s,%s,%s)",
         (sk["id"], version, db.j(sk), by))
    if source != "bundled":
        from mi import runtime
        runtime.audit(by, "skills", sk["id"], f"v{version}" + (" created" if not cur else " saved"))
    return get(sk["id"])


def create(sk: dict, by: str, source: str = "authored") -> dict:
    return _write(sk, source, by, new=True)


def update(sid: str, sk: dict, by: str) -> dict:
    return _write({**sk, "id": sid}, "authored", by, new=False)


def import_markdown(text: str, by: str, replace: bool = False) -> dict:
    sk = parse(text)
    if get(sk["id"]):
        if not replace:
            raise SkillError(f"a skill with id {sk['id']} exists: choose Replace to make this its next version")
        return _write(sk, "imported", by, new=False)
    return _write(sk, "imported", by, new=True)


def set_enabled(sid: str, on: bool, by: str) -> None:
    if not get(sid):
        raise SkillError(f"no skill {sid}")
    db.q("UPDATE mi_skill SET enabled=%s, updated_by=%s, updated_at=now() WHERE id=%s", (on, by, sid))
    from mi import runtime
    runtime.audit(by, "skills", sid, "enabled" if on else "disabled")


def delete(sid: str, by: str) -> None:
    if not get(sid):
        raise SkillError(f"no skill {sid}")
    db.q("DELETE FROM mi_skill WHERE id=%s", (sid,))
    db.q("UPDATE mi_agent SET skills = skills - %s WHERE skills ? %s", (sid, sid))
    from mi import runtime
    runtime.audit(by, "skills", sid, "removed (agents and workflow steps no longer get it)")


def get(sid: str) -> dict | None:
    return db.q1("SELECT * FROM mi_skill WHERE id=%s", (sid,))


def versions(sid: str) -> list[dict]:
    return db.q("SELECT version, by, at FROM mi_skill_version WHERE skill=%s ORDER BY version DESC LIMIT 30", (sid,))


def card_skills() -> list[dict]:
    from mi.agents import registry as agent_registry
    out = []
    for a in agent_registry.agents():
        for s in ((a.get("card") or {}).get("skills") or []):
            out.append({"id": f"{a['id']}:{s.get('id')}", "skill_id": s.get("id"), "agent": a["id"], "agent_name": a["name"],
                        "name": s.get("name") or s.get("id"), "description": s.get("description") or "",
                        "tags": s.get("tags") or [], "source": "agent-card", "enabled": a["enabled"]})
    return out


def listing(include_agent_cards: bool = True) -> list[dict]:
    rows = db.q('SELECT * FROM mi_skill ORDER BY name')
    if not include_agent_cards:
        return rows
    from mi import workflowdef
    from mi.agents import registry as agent_registry
    wf = workflowdef.active()
    on_agents: dict[str, list[str]] = {}
    for a in agent_registry.agents():
        for s in a.get("skills") or []:
            on_agents.setdefault(s, []).append(a["id"])
    on_steps: dict[str, list[str]] = {}
    for st in wf["steps"]:
        for s in (st.get("config") or {}).get("skills") or []:
            on_steps.setdefault(s, []).append(st["id"])
    return ([{**r, "used": {"agents": on_agents.get(r["id"], []), "steps": on_steps.get(r["id"], [])}} for r in rows]
            + card_skills())


# ------------------------------------------------------------------ at run time
def applies(sk: dict, text: str, services: list[str]) -> bool:
    w = sk.get("when") or {}
    if not w.get("keywords") and not w.get("services"):
        return True
    t = (text or "").lower()
    return any(k in t for k in w.get("keywords") or []) or any(s in (services or []) for s in w.get("services") or [])


def for_run(skill_ids: list[str], text: str = "", services: list[str] | None = None) -> tuple[list[dict], list[str]]:
    """The enabled packs to deliver (in order, no duplicates) and the ids skipped because they don't apply."""
    out, skipped = [], []
    for sid in dict.fromkeys(skill_ids or []):
        sk = get(sid)
        if not sk or not sk["enabled"]:
            continue
        if not applies(sk, text, services or []):
            skipped.append(sid)
            continue
        out.append({k: sk[k] for k in ("id", "name", "version", "description", "instructions", "tools", "steps")})
    return out, skipped


def tools_needed(packs: list[dict]) -> list[str]:
    return list(dict.fromkeys(t for p in packs for t in p.get("tools") or []))


_PH = re.compile(r"\{\{\s*([a-zA-Z0-9_.]+)\s*(?:\|([^}]*))?\}\}")


def _lookup(ctx: dict, path: str) -> Any:
    cur: Any = ctx
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            cur = cur[int(part)] if int(part) < len(cur) else None
        else:
            return None
    return cur


def render_args(args: dict, ctx: dict) -> dict:
    """Fill {{path|fallback}} from the incident context. A value that is only one placeholder keeps its type."""
    def one(v: Any) -> Any:
        if isinstance(v, str):
            m = _PH.fullmatch(v.strip())
            if m:
                got = _lookup(ctx, m.group(1))
                return got if got not in (None, "", []) else (m.group(2) if m.group(2) is not None else None)
            return _PH.sub(lambda mm: str(_lookup(ctx, mm.group(1)) if _lookup(ctx, mm.group(1)) not in (None, "") else (mm.group(2) or "")), v)
        if isinstance(v, dict):
            return {k: one(x) for k, x in v.items()}
        if isinstance(v, list):
            return [one(x) for x in v]
        return v
    return {k: x for k, x in ((k, one(v)) for k, v in (args or {}).items()) if x is not None}


def run_steps(agent: str, packs: list[dict], ctx: dict, incident: str) -> list[dict]:
    """Run every pack's steps through the governed tool plane (used by the platform's Task agent)."""
    from mi.tools import registry
    results = []
    for p in packs:
        for st in p.get("steps") or []:
            args = render_args(st.get("args") or {}, ctx)
            r = {"skill": p["id"], "tool": st["tool"], "label": st.get("label") or st["tool"], "args": args}
            try:
                r["result"] = registry.call(agent, st["tool"], args, incident)
                r["ok"] = True
            except Exception as exc:
                r["ok"], r["error"] = False, f"{type(exc).__name__}: {exc}"[:300]
            results.append(r)
    return results
