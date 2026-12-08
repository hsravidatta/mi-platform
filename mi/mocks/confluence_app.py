"""Confluence Cloud emulator: the REST subset the MI platform uses (space ITOPS, synthetic pages).

    GET /wiki/rest/api/space                         spaces
    GET /wiki/rest/api/search?cql=...&limit=N        CQL search: text ~ "…" [AND space in ("ITOPS")]
    GET /wiki/api/v2/pages/{id}?body-format=storage  one page with its body
Auth: Basic (e-mail + API token); any non-empty credentials are accepted unless CONFLUENCE_EMU_TOKEN is set.
Run: uvicorn mi.mocks.confluence_app:app --port 8970
"""
from __future__ import annotations

import base64
import html
import os
import re

from fastapi import FastAPI, HTTPException, Request

from mi.mocks import corpus

app = FastAPI(title="Confluence emulator")
TOKEN = os.environ.get("CONFLUENCE_EMU_TOKEN", "")
BASE = os.environ.get("CONFLUENCE_EMU_PUBLIC_URL", "http://localhost:8970")


def _auth(request: Request) -> None:
    h = request.headers.get("authorization", "")
    if not h.startswith("Basic "):
        raise HTTPException(401, {"message": "Basic authentication with e-mail and API token required"})
    try:
        user, _, tok = base64.b64decode(h[6:]).decode().partition(":")
    except Exception:
        raise HTTPException(401, {"message": "bad credentials"}) from None
    if not user or not tok or (TOKEN and tok != TOKEN):
        raise HTTPException(401, {"message": "bad credentials"})


@app.get("/wiki/rest/api/space")
def spaces(request: Request) -> dict:
    _auth(request)
    return {"results": [{"id": 98305, "key": "ITOPS", "name": "IT Operations", "type": "global",
                         "_links": {"webui": "/spaces/ITOPS"}}], "size": 1}


@app.get("/wiki/rest/api/search")
def search(request: Request, cql: str = "", limit: int = 10) -> dict:
    _auth(request)
    m = re.search(r'text\s*~\s*"([^"]*)"', cql)
    q = corpus.tokens(m.group(1) if m else cql)
    sp = re.search(r'space\s+in\s*\(([^)]*)\)|space\s*=\s*"?([A-Z0-9]+)', cql)
    if sp:
        keys = re.findall(r"[A-Z0-9]+", (sp.group(1) or sp.group(2) or ""))
        if keys and "ITOPS" not in keys:
            return {"results": [], "size": 0, "totalSize": 0}
    res = []
    for d in corpus.CONFLUENCE:
        toks = corpus.tokens(f"{d['title']} {d['title']} {d['text']}")
        score = sum(toks.count(t) for t in set(q))
        if score:
            sent = max(re.split(r"(?<=[.!?])\s+", d["text"]), key=lambda s: len(set(q) & set(corpus.tokens(s))))
            res.append((score, {"content": {"id": d["id"], "type": "page", "status": "current", "title": d["title"],
                                            "_links": {"webui": f"/spaces/ITOPS/pages/{d['id']}"}},
                                "title": d["title"], "excerpt": html.escape(sent[:300]), "url": f"/spaces/ITOPS/pages/{d['id']}",
                                "lastModified": d["updated"] + "T09:00:00.000Z", "resultGlobalContainer": {"title": "IT Operations"}}))
    res.sort(key=lambda x: -x[0])
    out = [r for _, r in res[:limit]]
    return {"results": out, "size": len(out), "totalSize": len(res), "_links": {"base": f"{BASE}/wiki"}}


@app.get("/wiki/api/v2/pages/{pid}")
def page(pid: str, request: Request) -> dict:
    _auth(request)
    d = next((x for x in corpus.CONFLUENCE if x["id"] == pid), None)
    if not d:
        raise HTTPException(404, {"message": "page not found"})
    body = "".join(f"<p>{html.escape(p)}</p>" for p in d["text"].split("\n") if p.strip())
    return {"id": d["id"], "title": d["title"], "spaceId": "98305", "status": "current",
            "version": {"number": 3, "createdAt": d["updated"] + "T09:00:00.000Z"},
            "body": {"storage": {"value": body, "representation": "storage"}}, "_links": {"webui": f"/spaces/ITOPS/pages/{d['id']}", "base": f"{BASE}/wiki"}}


@app.get("/healthz")
def health() -> dict:
    return {"ok": True, "emulates": "Confluence Cloud REST", "pages": len(corpus.CONFLUENCE)}
