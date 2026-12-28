"""Emulator for tool-catalog tests: a REST "edge platform" API and an MCP server, synthetic data only.

REST (for HTTP tools):   GET /api/v1/edge/status?region=   GET /api/v1/certs?host=   (Bearer token required)
MCP  (streamable HTTP):  POST /mcp   tools: edge_status, cert_expiry, dns_lookup (read-only), cache_purge (write)

Run: uvicorn mi.mocks.tools_app:app --port 8970     Token: TOOLS_EMU_TOKEN (default emu-tools-token)
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

app = FastAPI(title="Tools emulator (REST + MCP)")
TOKEN = os.environ.get("TOOLS_EMU_TOKEN", "emu-tools-token")
STATE = {"degraded": {"eu-west": "elevated 5xx at the edge (12 %) since 09:40 UTC"}}

REGIONS = ["eu-west", "eu-central", "us-east", "ap-south"]
CERTS = {"orders.northwind.example": 6, "portal.northwind.example": 54, "sap-gw.northwind.example": 180}


def _auth(authorization: str) -> None:
    if authorization != f"Bearer {TOKEN}":
        raise HTTPException(401, "bearer token required")


def edge_status(region: str | None = None) -> dict:
    regs = [region] if region else REGIONS
    return {"checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "regions": [{"region": r, "status": "degraded" if r in STATE["degraded"] else "operational",
                         "detail": STATE["degraded"].get(r, "")} for r in regs if r in REGIONS]}


def cert_expiry(host: str) -> dict:
    days = CERTS.get(host)
    if days is None:
        return {"host": host, "found": False}
    exp = datetime.now(timezone.utc) + timedelta(days=days)
    return {"host": host, "found": True, "expires": exp.date().isoformat(), "days_left": days,
            "warning": days < 14}


def dns_lookup(name: str) -> dict:
    return {"name": name, "answers": [f"10.20.{len(name) % 50}.{len(name) % 200 + 10}"], "ttl": 300}


@app.get("/api/v1/edge/status")
def rest_edge(region: str | None = None, authorization: str = Header("")) -> dict:
    _auth(authorization)
    return edge_status(region)


@app.get("/api/v1/certs")
def rest_certs(host: str, authorization: str = Header("")) -> dict:
    _auth(authorization)
    return cert_expiry(host)


@app.post("/_lab/degrade")
def lab_degrade(body: dict) -> dict:
    """Lab: mark a region degraded ({"region": "...", "detail": "..."}) or clear it ({"region": "...", "clear": true})."""
    if body.get("clear"):
        STATE["degraded"].pop(body.get("region"), None)
    else:
        STATE["degraded"][body["region"]] = body.get("detail") or "degraded"
    return STATE


MCP_TOOLS = [
    {"name": "edge_status", "title": "Edge platform status", "description": "Status of the CDN / edge platform per region.",
     "inputSchema": {"type": "object", "properties": {"region": {"type": "string", "description": "e.g. eu-west; empty = all"}}},
     "annotations": {"readOnlyHint": True}},
    {"name": "cert_expiry", "title": "TLS certificate expiry", "description": "When the TLS certificate of a host name expires.",
     "inputSchema": {"type": "object", "properties": {"host": {"type": "string"}}, "required": ["host"]},
     "annotations": {"readOnlyHint": True}},
    {"name": "dns_lookup", "title": "DNS lookup", "description": "A records for a name (internal resolver).",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
     "annotations": {"readOnlyHint": True}},
    {"name": "cache_purge", "title": "Purge edge cache", "description": "Purges the edge cache for a path (changes production).",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
     "annotations": {"readOnlyHint": False, "destructiveHint": True}},
]
SESSIONS: set[str] = set()


def _rpc(rid, result=None, error=None) -> dict:
    return {"jsonrpc": "2.0", "id": rid, **({"error": error} if error else {"result": result})}


@app.post("/mcp")
async def mcp(request: Request, authorization: str = Header(""), mcp_session_id: str = Header("")):
    if authorization != f"Bearer {TOKEN}":
        return JSONResponse({"error": "unauthorized"}, 401)
    msg = await request.json()
    method, rid, p = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if rid is None:                                           # notification
        return JSONResponse(None, 202)
    if method == "initialize":
        sid = uuid.uuid4().hex
        SESSIONS.add(sid)
        return JSONResponse(_rpc(rid, {"protocolVersion": p.get("protocolVersion", "2025-06-18"),
                                       "capabilities": {"tools": {"listChanged": False}},
                                       "serverInfo": {"name": "edge-platform-mcp (emulator)", "version": "0.2.0"}}),
                            headers={"Mcp-Session-Id": sid})
    if mcp_session_id not in SESSIONS:
        return JSONResponse(_rpc(rid, error={"code": -32001, "message": "unknown session: initialize first"}), 400)
    if method == "tools/list":
        return JSONResponse(_rpc(rid, {"tools": MCP_TOOLS}))
    if method == "tools/call":
        name, a = p.get("name"), p.get("arguments") or {}
        try:
            out = {"edge_status": lambda: edge_status(a.get("region")), "cert_expiry": lambda: cert_expiry(a["host"]),
                   "dns_lookup": lambda: dns_lookup(a["name"]),
                   "cache_purge": lambda: {"purged": a["path"]}}[name]()
        except KeyError as exc:
            return JSONResponse(_rpc(rid, {"isError": True, "content": [{"type": "text", "text": f"missing or unknown: {exc}"}]}))
        import json
        return JSONResponse(_rpc(rid, {"content": [{"type": "text", "text": json.dumps(out)}], "structuredContent": out}))
    return JSONResponse(_rpc(rid, error={"code": -32601, "message": f"method {method} not supported"}))


@app.get("/healthz")
def health() -> dict:
    return {"ok": True}
