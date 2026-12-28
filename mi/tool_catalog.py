"""Tool catalog: the built-in governed tools plus tools admins add without code.

* **HTTP tools**: method + URL template (`{{param}}`), query, headers, optional JSON body, a credential from the Vault
  (bearer, basic, custom header or query parameter) and the response fields to keep.
* **MCP tools**: imported from a registered MCP server (streamable HTTP). The server's `tools/list` gives each tool's
  input schema and annotations; the platform keeps the ones an admin imports and calls them with `tools/call`.

Every catalog tool is **read-only (tier 0)**: an HTTP tool is GET (or POST only when the admin confirms it is a
search/query); an MCP tool needs `readOnlyHint: true` (or the admin's confirmation) and is refused when it says
`destructiveHint`. Changes in other systems stay with AWX and the Executor, after approval.

Who may call a tool: an agent's allow-list (Admin → Agents), plus **grants**: tools attached to a workflow step, or
needed by a skill attached to that step, are granted to the agents running that step for that incident only
(`mi_tool_grant`, expires). Everything still goes through `mi.tools.registry.call` (policy check + audit ledger).
"""
from __future__ import annotations

import ipaddress
import json
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from mi import db

SQL = """
CREATE TABLE IF NOT EXISTS mi_mcp_server (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  url TEXT NOT NULL,
  auth TEXT NOT NULL DEFAULT 'bearer',          -- none | bearer | header
  header_name TEXT,
  credential TEXT,                              -- Vault secret name (field token, or value)
  enabled BOOLEAN NOT NULL DEFAULT true,
  server_info JSONB,
  tools JSONB NOT NULL DEFAULT '[]',            -- last tools/list
  synced_at TIMESTAMPTZ,
  last_error TEXT,
  created_by TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS mi_tool_def (
  name TEXT PRIMARY KEY,
  kind TEXT NOT NULL,                           -- http | mcp
  title TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  enabled BOOLEAN NOT NULL DEFAULT true,
  params JSONB NOT NULL DEFAULT '[]',           -- [{name, type, required, description, default}]
  http JSONB,                                   -- {method, url, query, headers, body, auth, header_name, credential, select, timeout_s}
  mcp JSONB,                                    -- {server, tool}
  read_only_ack BOOLEAN NOT NULL DEFAULT false, -- admin confirmed a POST / an MCP tool without readOnlyHint only reads
  tags JSONB NOT NULL DEFAULT '[]',
  created_by TEXT,
  updated_by TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS mi_tool_grant (
  id BIGSERIAL PRIMARY KEY,
  incident TEXT NOT NULL,
  agent TEXT NOT NULL,                          -- agent-<id>
  step TEXT NOT NULL,
  tools JSONB NOT NULL,
  expires_at TIMESTAMPTZ NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE mi_tool_call ADD COLUMN IF NOT EXISTS args JSONB;
ALTER TABLE mi_tool_call ADD COLUMN IF NOT EXISTS result_preview TEXT;
CREATE INDEX IF NOT EXISTS mi_tool_call_incident ON mi_tool_call (incident, id);
CREATE INDEX IF NOT EXISTS mi_tool_grant_lookup ON mi_tool_grant (incident, agent, expires_at);
"""

NAME_RE = r"^[a-z][a-z0-9_-]*(\.[a-z0-9_-]+){1,4}$"
SERVER_RE = r"^[a-z][a-z0-9-]{1,30}$"
TYPES = ("string", "integer", "number", "boolean", "array")
BLOCKED_HOSTS = {"169.254.169.254", "metadata.google.internal", "metadata.azure.com", "100.100.100.200"}
MAX_BYTES = 64_000
_cache: dict[str, Any] = {"t": 0.0, "v": []}


class ToolError(Exception):
    pass


def init() -> None:
    db.q(SQL)


def _actor_ok(by: str) -> str:
    return (by or "?")[:120]


# ------------------------------------------------------------------ read
def defs(enabled_only: bool = False) -> list[dict]:
    if time.time() - _cache["t"] > 5:
        try:
            _cache.update(t=time.time(), v=db.q("SELECT * FROM mi_tool_def ORDER BY name"))
        except Exception:
            _cache.update(t=time.time(), v=[])
    return [d for d in _cache["v"] if d["enabled"] or not enabled_only]


def invalidate() -> None:
    _cache["t"] = 0


def all_names() -> set[str] | None:
    """Every known tool name (built-in and catalog, enabled or not); None if the catalog can't be read right now."""
    try:
        rows = db.q("SELECT name FROM mi_tool_def")
    except Exception:
        return None
    return set(builtin()) | {r["name"] for r in rows}


def get(name: str) -> dict | None:
    return next((d for d in defs() if d["name"] == name), None)


def builtin() -> dict:
    from mi.tools.registry import TOOLS
    return TOOLS


def read_names() -> set[str]:
    """Every tool an agent may be given: built-in read tools and enabled catalog tools."""
    return {n for n, (t, _, _) in builtin().items() if t == 0} | {d["name"] for d in defs(True)}


def known(name: str) -> bool:
    return name in builtin() or get(name) is not None


def _domain(name: str) -> str:
    return name.split(".")[0]


def listing() -> list[dict]:
    """All tools for the catalog page, with where they are used (agents, workflow steps, skills)."""
    from mi import skills, workflowdef
    from mi.agents import registry as agent_registry
    wf = workflowdef.active()
    by_agent: dict[str, list[str]] = {}
    for a in agent_registry.agents():
        for t in a["tools"] or []:
            by_agent.setdefault(t, []).append(a["id"])
    by_step: dict[str, list[str]] = {}
    for s in wf["steps"]:
        for t in (s.get("config") or {}).get("tools") or []:
            by_step.setdefault(t, []).append(s["id"])
    by_skill: dict[str, list[str]] = {}
    for sk in skills.listing(include_agent_cards=False):
        for t in sk.get("tools") or []:
            by_skill.setdefault(t, []).append(sk["id"])
    used = lambda n: {"agents": by_agent.get(n, []), "steps": by_step.get(n, []), "skills": by_skill.get(n, [])}  # noqa: E731
    out = [{"name": n, "kind": "built-in", "tier": t, "title": n, "description": d, "enabled": True, "domain": _domain(n),
            "read_only": t == 0, "params": [], "used": used(n)} for n, (t, _, d) in builtin().items()]
    for d in defs():
        out.append({**public(d), "tier": 0, "read_only": True, "domain": _domain(d["name"]), "used": used(d["name"])})
    return out


def public(d: dict) -> dict:
    return {k: v for k, v in d.items()}


# ------------------------------------------------------------------ validation and save
def _params(raw: Any) -> list[dict]:
    out = []
    for p in raw or []:
        n = str(p.get("name") or "").strip()
        if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]{0,40}$", n):
            raise ToolError(f"parameter name '{n}': letters, digits and _ only")
        t = p.get("type") or "string"
        if t not in TYPES:
            raise ToolError(f"parameter {n}: type must be one of {', '.join(TYPES)}")
        out.append({"name": n, "type": t, "required": bool(p.get("required")),
                    "description": str(p.get("description") or "")[:200], "default": p.get("default")})
    if len({p["name"] for p in out}) != len(out):
        raise ToolError("parameter names must be unique")
    return out


def _placeholders(*texts: str) -> set[str]:
    return {m for t in texts for m in re.findall(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}", t or "")}


def save_http(body: dict, by: str) -> dict:
    name = str(body.get("name") or "").strip().lower()
    if not re.match(NAME_RE, name):
        raise ToolError("name: dotted lower-case words, e.g. edge.status or jira.issue.get")
    if name in builtin():
        raise ToolError(f"{name} is a built-in tool")
    cur = get(name)
    if cur and cur["kind"] != "http":
        raise ToolError(f"{name} is an MCP tool: re-import it from its server instead")
    h = body.get("http") or {}
    method = str(h.get("method") or "GET").upper()
    if method not in ("GET", "POST"):
        raise ToolError("agents only read: method GET, or POST for a search/query API")
    ack = bool(body.get("read_only_ack"))
    if method == "POST" and not ack:
        raise ToolError("a POST tool needs your confirmation that it only reads (a search or query API)")
    url = str(h.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        raise ToolError("URL must start with http:// or https://")
    auth = h.get("auth") or "none"
    if auth not in ("none", "bearer", "basic", "header", "query"):
        raise ToolError("auth: none, bearer, basic, header or query")
    if auth != "none" and not h.get("credential"):
        raise ToolError("choose the Vault secret that holds the credential")
    if auth in ("header", "query") and not re.match(r"^[A-Za-z0-9_-]{1,60}$", str(h.get("header_name") or "")):
        raise ToolError("the header or query parameter name the credential goes in")
    params = _params(body.get("params"))
    query = {str(k): str(v) for k, v in (h.get("query") or {}).items() if str(k).strip()}
    headers = {str(k): str(v) for k, v in (h.get("headers") or {}).items() if str(k).strip()}
    if any(k.lower() in ("authorization", "cookie") for k in headers):
        raise ToolError("put credentials in the Vault and pick an auth type, not in a header")
    tpl = str(h.get("body") or "") if method == "POST" else ""
    unknown = _placeholders(url, tpl, *query.values(), *headers.values()) - {p["name"] for p in params}
    if unknown:
        raise ToolError(f"placeholder(s) with no parameter: {', '.join(sorted(unknown))}")
    sel = [s.strip() for s in (h.get("select") or []) if str(s).strip()][:20]
    timeout = int(h.get("timeout_s") or 15)
    row = {"method": method, "url": url, "query": query, "headers": headers, "body": tpl, "auth": auth,
           "header_name": h.get("header_name") or None, "credential": h.get("credential") or None, "select": sel,
           "timeout_s": max(1, min(timeout, 60))}
    db.q("""INSERT INTO mi_tool_def (name, kind, title, description, enabled, params, http, read_only_ack, tags, created_by, updated_by)
            VALUES (%s,'http',%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (name) DO UPDATE SET title=EXCLUDED.title, description=EXCLUDED.description, enabled=EXCLUDED.enabled,
              params=EXCLUDED.params, http=EXCLUDED.http, read_only_ack=EXCLUDED.read_only_ack, tags=EXCLUDED.tags,
              updated_by=EXCLUDED.updated_by, updated_at=now()""",
         (name, str(body.get("title") or name)[:120], str(body.get("description") or "")[:500], body.get("enabled", True) is not False,
          db.j(params), db.j(row), ack, db.j([str(t)[:30] for t in body.get("tags") or []][:10]), _actor_ok(by), _actor_ok(by)))
    invalidate()
    from mi import runtime
    runtime.audit(by, "tools", name, ("updated" if cur else "added") + f" HTTP tool {method} {url}")
    return get(name)


def set_enabled(name: str, on: bool, by: str) -> None:
    if not get(name):
        raise ToolError(f"no catalog tool {name}")
    db.q("UPDATE mi_tool_def SET enabled=%s, updated_by=%s, updated_at=now() WHERE name=%s", (on, _actor_ok(by), name))
    invalidate()
    from mi import runtime
    runtime.audit(by, "tools", name, "enabled" if on else "disabled")


def delete(name: str, by: str) -> None:
    if not get(name):
        raise ToolError(f"no catalog tool {name}")
    db.q("DELETE FROM mi_tool_def WHERE name=%s", (name,))
    invalidate()
    from mi import runtime
    runtime.audit(by, "tools", name, "removed (agents, steps and skills that list it no longer get it)")


# ------------------------------------------------------------------ MCP servers
def servers() -> list[dict]:
    return db.q("SELECT * FROM mi_mcp_server ORDER BY id")


def server(sid: str) -> dict | None:
    return db.q1("SELECT * FROM mi_mcp_server WHERE id=%s", (sid,))


def save_server(body: dict, by: str) -> dict:
    sid = str(body.get("id") or "").strip().lower()
    if not re.match(SERVER_RE, sid):
        raise ToolError("server id: lower-case letters, digits and dashes, e.g. edge-platform")
    url = str(body.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        raise ToolError("URL must start with http:// or https://")
    auth = body.get("auth") or "bearer"
    if auth not in ("none", "bearer", "header"):
        raise ToolError("auth: none, bearer or header")
    if auth != "none" and not body.get("credential"):
        raise ToolError("choose the Vault secret that holds the token")
    if auth == "header" and not re.match(r"^[A-Za-z0-9_-]{1,60}$", str(body.get("header_name") or "")):
        raise ToolError("header name required")
    db.q("""INSERT INTO mi_mcp_server (id, name, url, auth, header_name, credential, enabled, created_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name, url=EXCLUDED.url, auth=EXCLUDED.auth, header_name=EXCLUDED.header_name,
              credential=EXCLUDED.credential, enabled=EXCLUDED.enabled""",
         (sid, str(body.get("name") or sid)[:80], url, auth, body.get("header_name") or None, body.get("credential") or None,
          body.get("enabled", True) is not False, _actor_ok(by)))
    from mi import runtime
    runtime.audit(by, "tools", f"mcp:{sid}", f"MCP server {url}")
    return sync_server(sid)


def delete_server(sid: str, by: str) -> int:
    n = db.q1("SELECT count(*) AS n FROM mi_tool_def WHERE kind='mcp' AND mcp->>'server'=%s", (sid,))["n"]
    db.q("DELETE FROM mi_tool_def WHERE kind='mcp' AND mcp->>'server'=%s", (sid,))
    db.q("DELETE FROM mi_mcp_server WHERE id=%s", (sid,))
    invalidate()
    from mi import runtime
    runtime.audit(by, "tools", f"mcp:{sid}", f"MCP server removed with its {n} tool(s)")
    return n


def _secret(name: str | None) -> dict:
    if not name:
        return {}
    from mi import vault
    return vault.read(name)


def _token(sec: dict, name: str = "") -> str:
    tok = str(sec.get("token") or sec.get("value") or sec.get("password") or sec.get("api_key") or "")
    if not tok:
        raise ToolError(f"the Vault secret {name or '(none)'} has no token (Admin → Remediation → Vault: set its token field)")
    return tok


def _mcp_client(srv: dict):
    from mi import runtime
    from mi.clients.mcp import MCP
    h = {}
    if srv["auth"] != "none":
        tok = _token(_secret(srv["credential"]), srv["credential"])
        h = {"Authorization": f"Bearer {tok}"} if srv["auth"] == "bearer" else {srv["header_name"]: tok}
    return MCP(srv["url"], h, timeout=20, verify=runtime.verify())


def sync_server(sid: str) -> dict:
    srv = server(sid)
    if not srv:
        raise ToolError(f"no MCP server {sid}")
    started = time.time()
    try:
        c = _mcp_client(srv).open()
        tools = c.tools()
        db.q("UPDATE mi_mcp_server SET server_info=%s, tools=%s, synced_at=now(), last_error=NULL WHERE id=%s",
             (db.j(c.server), db.j(tools), sid))
    except Exception as exc:
        db.q("UPDATE mi_mcp_server SET last_error=%s, synced_at=now() WHERE id=%s", (f"{type(exc).__name__}: {exc}"[:300], sid))
    finally:
        _record("mcp:" + sid, "POST", srv["url"] + " tools/list", started)
    return server_view(sid)


def mcp_tool_name(sid: str, tool: str) -> str:
    return f"mcp.{sid}.{re.sub(r'[^a-z0-9_-]+', '_', tool.lower()).strip('_')}"


def server_view(sid: str) -> dict:
    srv = server(sid)
    imported = {d["mcp"]["tool"]: d for d in defs() if d["kind"] == "mcp" and d["mcp"]["server"] == sid}
    tools = []
    for t in srv["tools"] or []:
        ann = t.get("annotations") or {}
        tools.append({"name": t["name"], "title": t.get("title") or ann.get("title") or t["name"],
                      "description": t.get("description", ""), "read_only": ann.get("readOnlyHint") is True,
                      "destructive": ann.get("destructiveHint") is True, "imported": t["name"] in imported,
                      "catalog_name": imported[t["name"]]["name"] if t["name"] in imported else mcp_tool_name(sid, t["name"]),
                      "params": _schema_params(t.get("inputSchema") or {})})
    return {**{k: v for k, v in srv.items() if k != "tools"}, "tools": tools}


def _schema_params(schema: dict) -> list[dict]:
    req = set(schema.get("required") or [])
    out = []
    for n, p in (schema.get("properties") or {}).items():
        t = p.get("type") if p.get("type") in TYPES else "string"
        out.append({"name": n, "type": t, "required": n in req, "description": str(p.get("description") or "")[:200],
                    "default": p.get("default")})
    return out


def import_mcp(sid: str, names: list[str], by: str, ack: list[str] | None = None) -> list[str]:
    """Add MCP tools to the catalog. Read-only ones directly; one without readOnlyHint only if the admin confirmed it
    reads (`ack`); a destructive one never."""
    view = server_view(sid)
    by_name = {t["name"]: t for t in view["tools"]}
    raw = {t["name"]: t for t in (server(sid)["tools"] or [])}
    done = []
    for n in names:
        t = by_name.get(n)
        if not t:
            raise ToolError(f"{sid} has no tool {n} (sync the server first)")
        if t["destructive"]:
            raise ToolError(f"{n} says it changes things (destructiveHint): agents only read, so it can't be added")
        if not t["read_only"] and n not in (ack or []):
            raise ToolError(f"{n} does not say it is read-only: confirm that it only reads to add it")
        cname = t["catalog_name"]
        if cname in builtin():
            raise ToolError(f"{cname} clashes with a built-in tool")
        db.q("""INSERT INTO mi_tool_def (name, kind, title, description, params, mcp, read_only_ack, created_by, updated_by)
                VALUES (%s,'mcp',%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (name) DO UPDATE SET title=EXCLUDED.title, description=EXCLUDED.description, params=EXCLUDED.params,
                  mcp=EXCLUDED.mcp, read_only_ack=EXCLUDED.read_only_ack, updated_by=EXCLUDED.updated_by, updated_at=now()""",
             (cname, t["title"][:120], (t["description"] or "")[:500], db.j(t["params"]),
              db.j({"server": sid, "tool": n, "schema": raw[n].get("inputSchema") or {}}), not t["read_only"],
              _actor_ok(by), _actor_ok(by)))
        done.append(cname)
    invalidate()
    if done:
        from mi import runtime
        runtime.audit(by, "tools", f"mcp:{sid}", "imported " + ", ".join(done))
    return done


# ------------------------------------------------------------------ execution
def _coerce(params: list[dict], args: dict) -> dict:
    out = {}
    for p in params:
        v = args.get(p["name"], p.get("default"))
        if v in (None, ""):
            if p["required"]:
                raise ToolError(f"parameter '{p['name']}' is required")
            continue
        try:
            if p["type"] == "integer":
                v = int(v)
            elif p["type"] == "number":
                v = float(v)
            elif p["type"] == "boolean":
                v = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")
            elif p["type"] == "array":
                v = v if isinstance(v, list) else [x.strip() for x in str(v).split(",") if x.strip()]
            else:
                v = v if isinstance(v, str) else json.dumps(v) if isinstance(v, (dict, list)) else str(v)
        except (TypeError, ValueError):
            raise ToolError(f"parameter '{p['name']}' must be a {p['type']}")
        out[p["name"]] = v
    return out


def _fill(tpl: str, args: dict, quote: bool = False) -> str:
    def rep(m):
        v = args.get(m.group(1), "")
        v = ",".join(map(str, v)) if isinstance(v, list) else ("" if v is None else str(v))
        return urllib.parse.quote(v, safe="") if quote else v
    return re.sub(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}", rep, tpl or "")


def _check_target(url: str) -> None:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host in BLOCKED_HOSTS:
        raise ToolError(f"{host} is a cloud metadata endpoint: blocked")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_link_local:
            raise ToolError(f"{host} is link-local: blocked")
    except ValueError:
        pass


def _pick(data: Any, path: str) -> Any:
    cur = [data]
    for part in path.split("."):
        nxt = []
        for c in cur:
            if part == "*" and isinstance(c, list):
                nxt += c
            elif isinstance(c, dict) and part in c:
                nxt.append(c[part])
            elif isinstance(c, list) and part.isdigit() and int(part) < len(c):
                nxt.append(c[int(part)])
        cur = nxt
    return cur[0] if len(cur) == 1 and "*" not in path else cur


def _trim(v: Any) -> Any:
    s = json.dumps(v, default=str)
    if len(s) <= MAX_BYTES:
        return v
    return {"truncated": True, "bytes": len(s), "preview": s[:MAX_BYTES]}


def _record(connector: str, method: str, path: str, started: float, status: int | None = None) -> None:
    try:
        from mi.clients import record_call
        record_call(connector, method, path, status, started, emulated=False)
    except Exception:
        pass


def execute(name: str, args: dict) -> Any:
    d = get(name)
    if not d or not d["enabled"]:
        raise ToolError(f"no enabled catalog tool {name}")
    a = _coerce(d["params"], args or {})
    if d["kind"] == "mcp":
        srv = server(d["mcp"]["server"])
        if not srv or not srv["enabled"]:
            raise ToolError(f"MCP server {d['mcp']['server']} is not available")
        started = time.time()
        try:
            return _trim(_mcp_client(srv).open().call(d["mcp"]["tool"], a))
        finally:
            _record("mcp:" + srv["id"], "POST", f"{srv['url']} tools/call {d['mcp']['tool']}", started)
    h = d["http"]
    from mi import runtime
    url = _fill(h["url"], a, quote=True)
    _check_target(url)
    query = {k: _fill(v, a) for k, v in (h.get("query") or {}).items()}
    query = {k: v for k, v in query.items() if v != ""}
    headers = {k: _fill(v, a) for k, v in (h.get("headers") or {}).items()}
    sec = _secret(h.get("credential")) if h.get("auth") != "none" else {}
    auth = None
    if h.get("auth") == "bearer":
        headers["Authorization"] = f"Bearer {_token(sec, h.get('credential'))}"
    elif h.get("auth") == "basic":
        auth = (str(sec.get("username") or ""), str(sec.get("password") or ""))
    elif h.get("auth") == "header":
        headers[h["header_name"]] = _token(sec, h.get("credential"))
    elif h.get("auth") == "query":
        query[h["header_name"]] = _token(sec, h.get("credential"))
    content = None
    if h["method"] == "POST":
        content = _fill(h.get("body") or "{}", {k: json.dumps(v)[1:-1] if isinstance(v, str) else json.dumps(v) for k, v in a.items()})
        headers.setdefault("Content-Type", "application/json")
    started, status = time.time(), None
    try:
        r = httpx.request(h["method"], url, params=query, headers=headers, auth=auth, content=content,
                          timeout=h.get("timeout_s") or 15, verify=runtime.verify(), follow_redirects=False)
        status = r.status_code
        if r.status_code >= 400:
            raise ToolError(f"HTTP {r.status_code}: {r.text[:200]}")
        try:
            data = r.json()
        except ValueError:
            data = {"text": r.text[:4000]}
    finally:
        _record("http-tool:" + name, h["method"], urllib.parse.urlparse(url).path, started, status)
    if h.get("select"):
        data = {p: _pick(data, p) for p in h["select"]}
    return _trim(data)


# ------------------------------------------------------------------ grants (step tools for the agents running it)
def grant(incident: str, agent: str, step: str, tools: list[str], minutes: int = 180) -> list[str]:
    ok = sorted({t for t in tools if t in read_names()})
    if ok and incident:
        db.q("INSERT INTO mi_tool_grant (incident, agent, step, tools, expires_at) VALUES (%s,%s,%s,%s,%s)",
             (incident, agent, step, db.j(ok), datetime.now(timezone.utc) + timedelta(minutes=minutes)))
    return ok


def granted(incident: str | None, agent: str) -> dict[str, str]:
    """tool -> step that granted it (for the audit reason)."""
    if not incident:
        return {}
    out: dict[str, str] = {}
    for r in db.q("SELECT step, tools FROM mi_tool_grant WHERE incident=%s AND agent=%s AND expires_at > now()",
                  (incident, agent)):
        for t in r["tools"]:
            out.setdefault(t, r["step"])
    return out
