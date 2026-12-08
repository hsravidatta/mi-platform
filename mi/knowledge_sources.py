"""External knowledge for the agents: a RAG agent, Confluence, SharePoint. The platform indexes nothing itself.

    rag         your RAG agent (A2A message/send skill "retrieve", or REST POST /v1/retrieve) — it owns ingestion
                (Confluence, SharePoint, wikis…) and returns cited passages
    confluence  direct CQL search of the spaces you list (Confluence Cloud REST, e-mail + API token)
    sharepoint  direct Microsoft Search over SharePoint (Graph, app registration with Sites.Read.All)

Each is off / emulator / live (Admin → Knowledge sources). search() asks every source that is on, in parallel,
and merges the results by rank; every hit keeps its source, title, link and excerpt, so agents cite them.
Used by: the Context agent (knowledge for the MI), the @mi agent in the war room (questions it can't answer from
the MI itself), the RCA (references).
"""
from __future__ import annotations

import base64
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx

SOURCES = ("rag", "confluence", "sharepoint")
_tok: dict = {"sp": None, "exp": 0.0}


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


# ------------------------------------------------------------------ Confluence
def confluence(query: str, top_k: int) -> dict:
    url = str(_get("confluence_url", "http://localhost:8970")).rstrip("/")
    email = str(_get("confluence_email", "mi-platform@northwind.example"))
    tok = str(_get("confluence_token", "") or ("emulator" if mode("confluence") == "emulator" else ""))
    if not tok:
        raise RuntimeError("Confluence API token is not set")
    q = query.replace('"', " ")[:200]
    spaces = [s.strip() for s in str(_get("confluence_spaces", "ITOPS")).split(",") if s.strip()]
    cql = f'type=page AND text ~ "{q}"' + (f' AND space in ({",".join(chr(34) + s + chr(34) for s in spaces)})' if spaces else "")
    auth = base64.b64encode(f"{email}:{tok}".encode()).decode()
    r = httpx.get(f"{url}/wiki/rest/api/search", params={"cql": cql, "limit": top_k},
                  headers={"Authorization": f"Basic {auth}", "Accept": "application/json"}, timeout=15, verify=_verify())
    if r.status_code == 401:
        raise RuntimeError("Confluence refused the e-mail / API token (HTTP 401)")
    r.raise_for_status()
    base = (r.json().get("_links") or {}).get("base") or f"{url}/wiki"
    import html
    import re
    hits = [{"source": "confluence", "origin": "confluence", "title": x.get("title") or (x.get("content") or {}).get("title", ""),
             "url": base + (x.get("url") or ((x.get("content") or {}).get("_links") or {}).get("webui", "")),
             "excerpt": html.unescape(re.sub(r"<[^>]+>|@@@(end)?hl@@@", "", x.get("excerpt") or ""))[:600],
             "updated": x.get("lastModified"), "id": (x.get("content") or {}).get("id")} for x in r.json().get("results", [])]
    return {"hits": hits}


# ------------------------------------------------------------------ SharePoint (Microsoft Search through Graph)
def _sp_token() -> tuple[str, str]:
    from mi import runtime
    if mode("sharepoint") == "emulator":
        base = str(runtime.get("graph_url") or "http://localhost:8600/v1.0").rstrip("/")
        root = base.removesuffix("/v1.0")
        if not _tok["sp"] or time.time() > _tok["exp"] - 60:
            r = httpx.post(f"{root}/oauth2/v2.0/token", data={"grant_type": "client_credentials", "scope": "https://graph.microsoft.com/.default"}, timeout=10)
            r.raise_for_status()
            _tok.update(sp=r.json()["access_token"], exp=time.time() + 3600)
        return _tok["sp"], f"{root}/v1.0"
    tenant, cid, sec = (runtime.get("entra_tenant_id"), runtime.get("entra_client_id"), runtime.get("entra_client_secret"))
    if not (tenant and cid and sec):
        raise RuntimeError("SharePoint uses the Entra app registration (Admin → Sign-in): tenant, client ID and secret, "
                           "with the application permission Sites.Read.All (admin consent)")
    if not _tok["sp"] or time.time() > _tok["exp"] - 60:
        r = httpx.post(f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token", timeout=15, data={
            "grant_type": "client_credentials", "client_id": cid, "client_secret": sec, "scope": "https://graph.microsoft.com/.default"})
        if r.status_code >= 400:
            raise RuntimeError(f"Entra token: HTTP {r.status_code} {r.text[:160]}")
        _tok.update(sp=r.json()["access_token"], exp=time.time() + int(r.json().get("expires_in", 3600)))
    return _tok["sp"], "https://graph.microsoft.com/v1.0"


def sharepoint(query: str, top_k: int) -> dict:
    tok, base = _sp_token()
    site = str(_get("sharepoint_site", ""))
    qs = query[:200] + (f' path:"{site}"' if site and mode("sharepoint") == "live" else "")
    body = {"requests": [{"entityTypes": ["driveItem", "listItem"], "query": {"queryString": qs}, "from": 0, "size": top_k,
                          "region": str(_get("sharepoint_region", "IND"))}]}
    r = httpx.post(f"{base}/search/query", json=body, headers={"Authorization": f"Bearer {tok}"}, timeout=20, verify=_verify())
    if r.status_code >= 400:
        raise RuntimeError(f"Graph search: HTTP {r.status_code} {r.text[:200]}")
    hits = []
    for v in r.json().get("value", []):
        for c in v.get("hitsContainers", []):
            for h in c.get("hits") or []:
                res = h.get("resource") or {}
                hits.append({"source": "sharepoint", "origin": "sharepoint", "title": res.get("name", ""), "url": res.get("webUrl", ""),
                             "excerpt": (h.get("summary") or "")[:600], "updated": res.get("lastModifiedDateTime"), "id": res.get("id")})
    return {"hits": hits}


FN = {"rag": rag, "confluence": confluence, "sharepoint": sharepoint}


def search(query: str, top_k: int | None = None, sources: list[str] | None = None) -> dict:
    """Ask every source that is on (in parallel) and merge by rank. Never raises: a failing source is reported."""
    top_k = int(top_k or _get("rag_top_k", 5))
    on = [s for s in (sources or SOURCES) if mode(s) != "off"]
    report: dict = {}
    results: dict = {}

    def one(src: str):
        t0 = time.time()
        try:
            out = FN[src](query, top_k)
            report[src] = {"ok": True, "ms": int((time.time() - t0) * 1000), "count": len(out["hits"]), "mode": mode(src)}
            return src, out
        except Exception as exc:
            report[src] = {"ok": False, "ms": int((time.time() - t0) * 1000), "error": str(exc)[:300], "mode": mode(src)}
            return src, {"hits": []}
    if on:
        with ThreadPoolExecutor(max_workers=len(on)) as ex:
            for src, out in ex.map(one, on):
                results[src] = out
    merged, seen = [], set()
    for i in range(top_k):                             # interleave by rank, RAG first; drop duplicates by URL
        for src in on:
            hs = results.get(src, {}).get("hits", [])
            if i < len(hs) and hs[i]["url"] not in seen:
                seen.add(hs[i]["url"])
                merged.append(hs[i])
    return {"query": query, "answer": (results.get("rag") or {}).get("answer", ""), "results": merged[: top_k * 2],
            "sources": report}


def test(src: str) -> dict:
    out = search("major incident restart service", 3, [src])
    r = out["sources"].get(src) or {"ok": False, "error": "off"}
    return {"ok": r.get("ok", False), "message": (f"{src} ({mode(src)}): {r.get('count', 0)} result(s) in {r.get('ms')} ms"
                                                   if r.get("ok") else f"{src} ({mode(src)}): {r.get('error')}"),
            "sample": [h["title"] for h in out["results"]][:3]}
