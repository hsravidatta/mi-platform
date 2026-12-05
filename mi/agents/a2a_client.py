"""A2A client: the MI Commander delegates investigation to LOB agents that live in their own repositories
(mi-agent-erp, -network, -security, -cloud). Subset of the A2A protocol: agent card + JSON-RPC message/send."""
from __future__ import annotations

import time
import uuid

import httpx

from mi.clients import record_call
from mi.config import settings


def card(lob: str) -> dict:
    r = httpx.get(f"{settings.agent_urls[lob]}/.well-known/agent-card.json", timeout=5)
    r.raise_for_status()
    return r.json()


def investigate(lob: str, context: dict, timeout: float = 90) -> dict:
    url = settings.agent_urls[lob]
    req = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "message/send",
           "params": {"message": {"role": "user", "messageId": uuid.uuid4().hex, "kind": "message",
                                  "parts": [{"kind": "text", "text": f"Investigate {context.get('number')}"},
                                            {"kind": "data", "data": {"skill": "investigate", **context}}]}}}
    started, status = time.time(), None
    try:
        r = httpx.post(f"{url}/", json=req, headers={"X-API-Key": settings.a2a_api_key}, timeout=timeout)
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
