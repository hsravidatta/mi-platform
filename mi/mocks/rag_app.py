"""RAG agent emulator: a retrieval agent the MI platform asks for knowledge. The platform does no indexing itself.

Two ways to call it (pick one in Admin → Knowledge sources → RAG agent):
  A2A    GET /.well-known/agent-card.json · POST / JSON-RPC message/send, data part {"skill": "retrieve", "query", "top_k", "sources"}
  REST   POST /v1/retrieve {"query", "top_k", "sources"}
Both return {"answer", "passages": [{"doc_id", "title", "source", "url", "text", "score"}], "index": {...}}.

Index: the platform's knowledge docs plus the emulated Confluence space and SharePoint site (mi/mocks/corpus.py), split
into passages, scored with BM25. The answer is extractive (the best sentences, with citations): a real RAG agent
would generate it with an LLM.
Run: uvicorn mi.mocks.rag_app:app --port 8960
"""
from __future__ import annotations

import math
import os
import re
import time
from collections import Counter

from fastapi import FastAPI, HTTPException, Request

from mi.mocks import corpus

app = FastAPI(title="RAG agent emulator")
KEY = os.environ.get("RAG_EMU_KEY", "")
CONF = os.environ.get("CONFLUENCE_EMU_PUBLIC_URL", "http://localhost:8970")
IDX: dict = {}


def _build() -> None:
    passages = []
    for d in corpus.all_docs(CONF):
        parts = [p.strip() for p in re.split(r"\n\s*\n|\n(?=#)|\n(?=[A-Z][A-Za-z /-]{2,40}:)", d["text"]) if len(p.strip()) > 40]
        for k, p in enumerate(parts or [d["text"]]):
            passages.append({"doc_id": d["id"], "title": d["title"], "source": d["source"], "url": d["url"], "text": p,
                             "toks": Counter(corpus.tokens(f"{d['title']} {p}")), "n": k})
    df = Counter(t for p in passages for t in p["toks"])
    avg = sum(sum(p["toks"].values()) for p in passages) / max(1, len(passages))
    IDX.update(passages=passages, df=df, avg=avg, n=len(passages), docs=len({p["doc_id"] for p in passages}), built=time.time())


def retrieve(query: str, top_k: int = 5, sources: list[str] | None = None) -> dict:
    if not IDX:
        _build()
    q = corpus.tokens(query)
    k1, b = 1.4, 0.75
    scored = []
    for p in IDX["passages"]:
        if sources and p["source"] not in sources:
            continue
        ln = sum(p["toks"].values())
        s = 0.0
        for t in set(q):
            f = p["toks"].get(t, 0)
            if f:
                idf = math.log(1 + (IDX["n"] - IDX["df"][t] + 0.5) / (IDX["df"][t] + 0.5))
                s += idf * f * (k1 + 1) / (f + k1 * (1 - b + b * ln / IDX["avg"]))
        if s > 0:
            scored.append((s, p))
    scored.sort(key=lambda x: -x[0])
    seen, out = set(), []
    for s, p in scored:
        key = (p["doc_id"], p["n"])
        if key in seen:
            continue
        seen.add(key)
        out.append({"doc_id": p["doc_id"], "title": p["title"], "source": p["source"], "url": p["url"],
                    "text": p["text"][:900], "score": round(s, 3)})
        if len(out) >= top_k:
            break
    answer = ""
    if out:
        qs = set(q)
        sents = [x for x in re.split(r"(?<=[.!?])\s+", out[0]["text"]) if x.strip()]
        best = sorted(sents, key=lambda x: -len(qs & set(corpus.tokens(x))))[:2]
        answer = " ".join(x for x in sents if x in best) + f" [1: {out[0]['title']}]"
    return {"answer": answer, "passages": out,
            "index": {"documents": IDX["docs"], "passages": IDX["n"], "sources": sorted({p["source"] for p in IDX["passages"]})}}


def _auth(request: Request) -> None:
    if KEY and request.headers.get("x-api-key") != KEY:
        raise HTTPException(401, "bad API key")


@app.get("/.well-known/agent-card.json")
def agent_card() -> dict:
    return {"name": "Northwind Knowledge RAG agent (emulator)", "version": "1.0.0", "protocolVersion": "0.2.6",
            "description": "Answers questions from Northwind's knowledge sources (Confluence ITOPS, SharePoint IT Operations, "
                           "the MI knowledge repository) with cited passages.",
            "url": "http://localhost:8960/", "capabilities": {"streaming": False},
            "defaultInputModes": ["text", "data"], "defaultOutputModes": ["data"],
            "skills": [{"id": "retrieve", "name": "Retrieve knowledge", "description": "Top passages and a cited answer for a query",
                        "tags": ["rag", "knowledge"], "examples": ["How do we restart nginx during an incident?"]}]}


@app.post("/")
async def a2a(request: Request) -> dict:
    _auth(request)
    body = await request.json()
    rid = body.get("id")
    if body.get("method") != "message/send":
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}}
    parts = (((body.get("params") or {}).get("message") or {}).get("parts")) or []
    data = next((p.get("data") for p in parts if p.get("kind") == "data"), {}) or {}
    text = next((p.get("text") for p in parts if p.get("kind") == "text"), "")
    res = retrieve(data.get("query") or text, int(data.get("top_k") or 5), data.get("sources"))
    return {"jsonrpc": "2.0", "id": rid, "result": {"kind": "message", "role": "agent", "messageId": f"rag-{int(time.time() * 1000)}",
                                                    "parts": [{"kind": "text", "text": res["answer"]}, {"kind": "data", "data": res}]}}


@app.post("/v1/retrieve")
async def rest(request: Request) -> dict:
    _auth(request)
    b = await request.json()
    return retrieve(str(b.get("query") or ""), int(b.get("top_k") or 5), b.get("sources"))


@app.get("/healthz")
def health() -> dict:
    if not IDX:
        _build()
    return {"ok": True, "emulates": "RAG agent (A2A + REST)", "documents": IDX["docs"], "passages": IDX["n"]}
