"""Search index of the runbooks (Postgres), so the Runbook agent stays fast with thousands of them.

Structured fields first (the incident's CIs, the service and the hosts named in it), then full-text rank on the
symptoms, title and body. Rebuilt in one transaction whenever the runbooks change (Git pull, Cockpit save, files):
the knowledge loader computes a fingerprint of the runbooks; a different fingerprint means rebuild.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading

from mi import db, knowledge

log = logging.getLogger("mi.runbook_index")

SQL = """
CREATE TABLE IF NOT EXISTS mi_runbook_index (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL DEFAULT '',
  cis TEXT[] NOT NULL DEFAULT '{}',
  services TEXT[] NOT NULL DEFAULT '{}',
  hosts TEXT[] NOT NULL DEFAULT '{}',
  actions TEXT[] NOT NULL DEFAULT '{}',
  symptoms TEXT NOT NULL DEFAULT '',
  search_text TEXT NOT NULL DEFAULT '',
  tsv tsvector GENERATED ALWAYS AS (
    setweight(to_tsvector('simple', symptoms), 'A') || setweight(to_tsvector('simple', search_text), 'B')) STORED
);
CREATE INDEX IF NOT EXISTS mi_runbook_index_tsv ON mi_runbook_index USING GIN (tsv);
CREATE INDEX IF NOT EXISTS mi_runbook_index_cis ON mi_runbook_index USING GIN (cis);
CREATE INDEX IF NOT EXISTS mi_runbook_index_services ON mi_runbook_index USING GIN (services);
CREATE TABLE IF NOT EXISTS mi_runbook_index_state (k TEXT PRIMARY KEY, v TEXT);
"""
_lock = threading.Lock()
_ready = {"schema": False, "fp": None}


def _fields(d: dict) -> dict:
    steps = [s for k in ("diagnostics", "remediation", "verify") for s in (d.get(k) or []) if isinstance(s, dict)]
    services, hosts = set(), set()
    for s in steps:
        p = s.get("params") or {}
        if p.get("service"):
            services.add(str(p["service"]).lower())
        for h in p.get("hosts") or []:
            hosts.add(str(h))
    return {"cis": [str(c) for c in d.get("cis") or []], "services": sorted(services | {str(x).lower() for x in d.get("services") or []
                                                                                       if isinstance(x, str) and len(x) < 60}),
            "hosts": sorted(hosts), "actions": sorted({s["action"] for s in d.get("remediation") or [] if isinstance(s, dict)
                                                       and s.get("action")})}


def fingerprint(runbooks: list[dict]) -> str:
    h = hashlib.sha256()
    for d in sorted(runbooks, key=lambda x: x["id"]):
        h.update(json.dumps({k: d.get(k) for k in ("id", "title", "symptoms", "cis", "diagnostics", "remediation",
                                                   "verify", "services")}, sort_keys=True, default=str).encode())
        h.update((d.get("body") or "")[:4000].encode())
    return h.hexdigest()


def ensure() -> dict:
    """Rebuild the index if the runbooks changed. Cheap when nothing changed (one comparison)."""
    all_docs = knowledge.docs()
    if _ready.get("docs_id") == id(all_docs):          # same loaded list as last time: nothing changed
        return {"rebuilt": False}
    rbs = [d for d in all_docs if d.get("type") == "runbook" and d.get("id")]
    fp = fingerprint(rbs)
    if fp == _ready["fp"]:
        _ready["docs_id"] = id(all_docs)
        return {"rebuilt": False, "runbooks": len(rbs)}
    with _lock:
        if not _ready["schema"]:
            db.q(SQL)
            _ready["schema"] = True
        stored = (db.q1("SELECT v FROM mi_runbook_index_state WHERE k='fp'") or {}).get("v")
        if stored == fp:
            _ready["fp"], _ready["docs_id"] = fp, id(all_docs)
            return {"rebuilt": False, "runbooks": len(rbs)}
        rows = []
        for d in rbs:
            f = _fields(d)
            sy = " ".join(str(x) for x in d.get("symptoms") or [])
            text = " ".join([d.get("title", ""), " ".join(f["cis"]), " ".join(f["services"]), " ".join(f["hosts"]),
                             " ".join(a.replace(".", " ") for a in f["actions"]), (d.get("body") or "")[:3000]])
            rows.append((d["id"], d.get("title", ""), f["cis"], f["services"], f["hosts"], f["actions"], sy.lower(), text.lower()))
        with db.conn() as c:
            with c.transaction():
                c.execute("DELETE FROM mi_runbook_index")
                with c.cursor() as cur:
                    cur.executemany("INSERT INTO mi_runbook_index (id, title, cis, services, hosts, actions, symptoms, search_text) "
                                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO NOTHING", rows)
                c.execute("INSERT INTO mi_runbook_index_state (k, v) VALUES ('fp', %s) ON CONFLICT (k) DO UPDATE SET v=EXCLUDED.v", (fp,))
        _ready["fp"], _ready["docs_id"] = fp, id(all_docs)
        log.info("runbook index rebuilt: %d runbook(s)", len(rows))
        return {"rebuilt": True, "runbooks": len(rows)}


def _tsquery(text: str) -> str:
    words = [re.sub(r"[^a-z0-9_]", "", w) for w in re.findall(r"[a-z0-9_.@-]+", (text or "").lower())]
    words = [w for w in dict.fromkeys(words) if len(w) > 2][:16]
    return " | ".join(words)


def search(text: str, scope_cis: list[str] | None = None, service: str | None = None, hosts: list[str] | None = None,
           limit: int = 5) -> list[dict]:
    """Runbooks for this incident: never one bound to other CIs; a runbook for the named service / hosts ranks first."""
    ensure()
    q = _tsquery(text)
    if not q and not service:
        return []
    scope = [c for c in scope_cis or [] if c]
    hs = [h for h in hosts or [] if h]
    svc = (service or "").lower()
    rank = "ts_rank(tsv, to_tsquery('simple', %s))" if q else "0::real"
    where = ["(cardinality(cis)=0 OR cis && %s::text[])" if scope else "true"]
    match = []
    if q:
        match.append("tsv @@ to_tsquery('simple', %s)")
    if svc:
        match.append("%s = ANY(services)")
    sql = (f"SELECT id, title, cis, services, hosts, actions, {rank} AS rank, "
           f"(%s <> '' AND %s = ANY(services)) AS svc_hit, (hosts && %s::text[]) AS host_hit "
           f"FROM mi_runbook_index WHERE {where[0]} AND ({' OR '.join(match)}) "
           f"ORDER BY svc_hit DESC, host_hit DESC, rank DESC, id LIMIT %s")
    params: list = ([q] if q else []) + [svc, svc, hs] + ([scope] if scope else []) + ([q] if q else []) + ([svc] if svc else []) + [limit]
    return [dict(r) for r in db.q(sql, tuple(params))]


def known_services() -> set[str]:
    ensure()
    out = {r["s"] for r in db.q("SELECT DISTINCT unnest(services) AS s FROM mi_runbook_index")}
    try:
        out |= {r["s"] for r in db.q("SELECT DISTINCT unnest(services) AS s FROM mi_awx_catalog")}
    except Exception:
        pass
    return {s for s in out if s}
