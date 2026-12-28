"""A2A client: the MI Commander delegates investigation to LOB agents that live in their own repositories
(mi-agent-erp, -network, -security, -cloud). Subset of the A2A protocol: agent card + JSON-RPC message/send."""
from __future__ import annotations

import time
import uuid

import httpx

from mi.clients import record_call
from mi.config import settings


def _target(agent_id: str) -> tuple[str, str, float]:
    from mi.agents import registry as agent_registry
    a = agent_registry.get(agent_id)
    if a:
        if not a["enabled"]:
            raise RuntimeError(f"agent {agent_id} is disabled in the registry")
        return a["url"].rstrip("/"), agent_registry.a2a_key(a), float(a["timeout_s"])
    return settings.agent_urls[agent_id], settings.a2a_api_key, 90.0


def card(lob: str) -> dict:
    url, _, _ = _target(lob)
    r = httpx.get(f"{url}/.well-known/agent-card.json", timeout=5)
    r.raise_for_status()
    return r.json()


def investigate(lob: str, context: dict, timeout: float | None = None, skill: str = "investigate", text: str = "") -> dict:
    from mi import runtime
    url, key, t_out = _target(lob)
    timeout = timeout or t_out
    req = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "message/send",
           "params": {"message": {"role": "user", "messageId": uuid.uuid4().hex, "kind": "message",
                                  "parts": [{"kind": "text", "text": text or f"Investigate {context.get('number')}"},
                                            {"kind": "data", "data": {"skill": skill, **context}}]}}}
    started, status = time.time(), None
    try:
        r = httpx.post(f"{url}/", json=req, headers={"X-API-Key": key}, timeout=timeout, verify=runtime.verify())
        status = r.status_code
        r.raise_for_status()
        body = r.json()
    finally:
        record_call(f"a2a:{lob}", "POST", f"{url}/ message/send", status, started, emulated=False)
    if "error" in body:
        raise RuntimeError(body["error"])
    for part in body["result"].get("parts", []):
        if part.get("kind") == "data":
            return part["data"]
    raise RuntimeError("A2A response had no data part")
