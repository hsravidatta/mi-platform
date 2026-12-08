"""External knowledge for the agents: your RAG agent. The platform indexes nothing itself.

    rag   your RAG agent (A2A message/send skill "retrieve", or REST POST /v1/retrieve). It owns ingestion of every
          documentation source (Confluence, SharePoint, wikis…) and document permissions, and returns cited passages.

off / emulator / live (Admin → Knowledge). Every hit keeps its origin (the system the RAG agent indexed it from),
title, link and excerpt, so agents cite them. Used by: the Context agent (knowledge for the MI), the @mi agent in
the war room (questions it can't answer from the MI itself), the RCA (references).
"""
from __future__ import annotations

import time
import uuid
from typing import Any

import httpx

SOURCES = ("rag",)


def _get(key: str, default: Any = None) -> Any:
    from mi import runtime
    v = runtime.get(key)
    return default if v in (None, "") else v


def mode(src: str) -> str:
    return str(_get(f"{src}_mode", "emulator"))


def _verify() -> bool:
    from mi import runtime
    return runtime.get("tls_verify") is not False


# ------------------------------------------------------------------ RAG agent
def rag(query: str, top_k: int) -> dict:
    url = str(_get("rag_url", "http://localhost:8960")).rstrip("/")
    h = {"X-API-Key": str(_get("rag_api_key", ""))} if _get("rag_api_key") else {}
    if _get("rag_protocol", "a2a") == "rest":
        r = httpx.post(f"{url}/v1/retrieve", json={"query": query, "top_k": top_k}, headers=h, timeout=20, verify=_verify())
        r.raise_for_status()
        body = r.json()
    else:
        req = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "message/send",
               "params": {"message": {"role": "user", "messageId": uuid.uuid4().hex, "kind": "message",
                                      "parts": [{"kind": "text", "text": query},
                                                {"kind": "data", "data": {"skill": "retrieve", "query": query, "top_k": top_k}}]}}}
        r = httpx.post(f"{url}/", json=req, headers=h, timeout=30, verify=_verify())
        r.raise_for_status()
        j = r.json()
        if "error" in j:
            raise RuntimeError(f"RAG agent: {j['error']}")
        body = next((p["data"] for p in j["result"].get("parts", []) if p.get("kind") == "data"), {})
    hits = [{"source": "rag", "origin": p.get("source", ""), "title": p.get("title", ""), "url": p.get("url", ""),
             "excerpt": p.get("text", "")[:600], "score": p.get("score"), "id": p.get("doc_id")} for p in body.get("passages", [])]
    return {"answer": body.get("answer", ""), "hits": hits, "index": body.get("index")}


def search(query: str, top_k: int | None = None, sources: list[str] | None = None) -> dict:
    """Ask the RAG agent. Never raises: a failure is reported under sources["rag"]."""
    top_k = int(top_k or _get("rag_top_k", 5))
    report: dict = {}
    out: dict = {"hits": []}
    if mode("rag") != "off" and (sources is None or "rag" in sources):
        t0 = time.time()
        try:
            out = rag(query, top_k)
            report["rag"] = {"ok": True, "ms": int((time.time() - t0) * 1000), "count": len(out["hits"]), "mode": mode("rag")}
        except Exception as exc:
            report["rag"] = {"ok": False, "ms": int((time.time() - t0) * 1000), "error": str(exc)[:300], "mode": mode("rag")}
            out = {"hits": []}
    seen, hits = set(), []
    for h in out["hits"]:                              # the agent may return several passages of one document
        if h["url"] not in seen:
            seen.add(h["url"])
            hits.append(h)
    return {"query": query, "answer": out.get("answer", ""), "results": hits[:top_k], "sources": report}


def test(src: str = "rag") -> dict:
    out = search("major incident restart service", 3)
    r = out["sources"].get("rag") or {"ok": False, "error": "off"}
    return {"ok": r.get("ok", False), "message": (f"RAG agent ({mode('rag')}): {r.get('count', 0)} result(s) in {r.get('ms')} ms"
                                                   if r.get("ok") else f"RAG agent ({mode('rag')}): {r.get('error')}"),
            "sample": [h["title"] for h in out["results"]][:3]}
