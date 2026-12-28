"""Minimal Model Context Protocol client (streamable HTTP transport, JSON-RPC 2.0).

Enough for the tool catalog: `initialize` → `notifications/initialized` → `tools/list` / `tools/call`. Answers may come
back as plain JSON or as a one-shot `text/event-stream`; both are handled. The session id (`Mcp-Session-Id`) the
server returns is sent on later requests of the same client. Auth: a bearer token or a custom header from the Vault.
"""
from __future__ import annotations

import itertools
import json
from typing import Any

import httpx

PROTOCOL = "2025-06-18"


class MCPError(RuntimeError):
    pass


class MCP:
    def __init__(self, url: str, headers: dict | None = None, timeout: float = 20, verify: Any = True):
        self.url = url.rstrip("/")
        self.headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
                        **(headers or {})}
        self.timeout, self.verify = timeout, verify
        self.session: str | None = None
        self.server: dict = {}
        self._ids = itertools.count(1)

    def _post(self, msg: dict) -> dict | None:
        h = dict(self.headers)
        if self.session:
            h["Mcp-Session-Id"] = self.session
            h["MCP-Protocol-Version"] = PROTOCOL
        r = httpx.post(self.url, json=msg, headers=h, timeout=self.timeout, verify=self.verify)
        if r.status_code in (401, 403):
            raise MCPError(f"the MCP server refused the credentials (HTTP {r.status_code})")
        if r.status_code == 202 or "id" not in msg:
            return None
        if r.status_code >= 400:
            raise MCPError(f"HTTP {r.status_code}: {r.text[:200]}")
        self.session = r.headers.get("mcp-session-id") or self.session
        ctype = r.headers.get("content-type", "")
        if ctype.startswith("text/event-stream"):
            body = None
            for line in r.text.splitlines():
                if line.startswith("data:"):
                    try:
                        m = json.loads(line[5:].strip())
                    except ValueError:
                        continue
                    if m.get("id") == msg["id"]:
                        body = m
            if body is None:
                raise MCPError("no answer in the event stream")
        else:
            body = r.json()
        if "error" in body:
            e = body["error"]
            raise MCPError(f"{e.get('message', e)} (code {e.get('code')})")
        return body.get("result") or {}

    def request(self, method: str, params: dict | None = None) -> dict:
        return self._post({"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params or {}}) or {}

    def open(self) -> "MCP":
        res = self.request("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                          "clientInfo": {"name": "mi-platform", "version": "1.0"}})
        self.server = res.get("serverInfo") or {}
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self

    def tools(self) -> list[dict]:
        out, cursor = [], None
        for _ in range(20):                                    # paged with nextCursor
            res = self.request("tools/list", {"cursor": cursor} if cursor else {})
            out += res.get("tools") or []
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return out

    def call(self, name: str, arguments: dict) -> dict:
        res = self.request("tools/call", {"name": name, "arguments": arguments})
        if res.get("isError"):
            raise MCPError("; ".join(c.get("text", "") for c in res.get("content") or [] if c.get("type") == "text")[:300]
                           or "the tool reported an error")
        if res.get("structuredContent") is not None:
            return res["structuredContent"]
        texts = [c.get("text", "") for c in res.get("content") or [] if c.get("type") == "text"]
        if len(texts) == 1:
            try:
                return json.loads(texts[0])
            except ValueError:
                return {"text": texts[0]}
        return {"content": res.get("content") or []}
