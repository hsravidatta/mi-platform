"""Knowledge repository: Markdown docs with YAML front-matter (runbooks, known errors, PIRs, services).

Milestone 1 uses keyword scoring; milestone 2 adds Qwen3 embeddings + reranker in pgvector (docs/10).
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import yaml

KNOWLEDGE_DIR = Path(os.environ.get("KNOWLEDGE_DIR", Path(__file__).resolve().parent.parent / "knowledge"))


SQL = """
CREATE TABLE IF NOT EXISTS mi_runbook (
  id TEXT PRIMARY KEY,
  markdown TEXT NOT NULL,
  enabled BOOLEAN NOT NULL DEFAULT true,
  created_by TEXT, updated_by TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""
VER_KEY = "mi:knowledge:ver"
_CACHE: dict = {"ver": None, "docs": None, "checked": 0.0, "problems": []}
_STEP_KEYS = ("diagnostics", "remediation", "verify")


def normalize(meta: dict) -> dict:
    """Accept the short forms people write: `symptoms: nginx down` (a string) and steps given as plain action names
    (`diagnostics: [host.service.status]`, `remediation: linux.service.restart`)."""
    if meta.get("type") != "runbook":
        return meta
    sy = meta.get("symptoms")
    meta["symptoms"] = [sy] if isinstance(sy, str) else [str(x) for x in sy or [] if x is not None]
    for k in _STEP_KEYS:
        v = meta.get(k)
        items = [v] if isinstance(v, (str, dict)) else list(v or [])
        out = []
        for n, x in enumerate(items, 1):
            if isinstance(x, str):
                x = {"action": x}
            if isinstance(x, dict) and x.get("action"):
                if k == "remediation":
                    x.setdefault("id", f"R{n}")
                    x.setdefault("tier", 2)
                out.append(x)
        meta[k] = out
    return meta


def problems() -> list[dict]:
    """Files that could not be read the last time the knowledge was loaded: {path, error}."""
    docs()
    return list(_CACHE.get("problems") or [])


def _read(text: str, where: str, bad: list) -> dict | None:
    try:
        meta = parse(text)
        return normalize(meta) if meta else None
    except Exception as exc:                          # one bad file must not hide every other runbook
        line, msg = None, " ".join(str(exc).split())
        mark = getattr(exc, "problem_mark", None)
        if isinstance(exc, yaml.YAMLError) and mark is not None:
            line = mark.line + 2                       # YAML counts from 0, inside the front matter after the first ---
            msg = f"line {line}, column {mark.column + 1}: {getattr(exc, 'problem', '') or msg}"
            if getattr(exc, "context", None):
                msg += f" ({exc.context})"
            text_lines = text.replace("\r\n", "\n").split("\n")
            if 0 < line <= len(text_lines):
                msg += f" — the line reads: {text_lines[line - 1].strip()[:160]}"
        bad.append({"path": where, "line": line, "error": msg[:400]})
        return None


def parse(text: str) -> dict | None:
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", text.replace("\r\n", "\n"), re.S)
    if not m:
        return None
    meta = yaml.safe_load(m.group(1)) or {}
    if not isinstance(meta, dict):
        return None
    meta["body"] = m.group(2)
    return meta


def _version() -> str:
    """Runbooks saved in the Cockpit bump a counter in Redis: every process reloads within ~2 s, without a restart."""
    import time
    now = time.time()
    if _CACHE["docs"] is not None and now - _CACHE["checked"] < 2:
        return _CACHE["ver"]
    _CACHE["checked"] = now
    try:
        import redis

        from mi.config import settings
        return (redis.Redis.from_url(settings.redis_url, socket_timeout=1).get(VER_KEY) or b"0").decode()
    except Exception:
        return _CACHE["ver"] or "0"


def bump() -> None:
    try:
        import redis

        from mi.config import settings
        redis.Redis.from_url(settings.redis_url).incr(VER_KEY)
    except Exception:
        pass
    _CACHE["docs"] = None


def docs() -> list[dict]:
    """Markdown files under knowledge/ plus runbooks written in the Cockpit (Admin → Remediation → Runbooks)."""
    ver = _version()
    if _CACHE["docs"] is not None and _CACHE["ver"] == ver:
        return _CACHE["docs"]
    out: list[dict] = []
    bad: list[dict] = []
    git_on = False
    try:
        from mi import rbgit
        git_on = rbgit.mode() != "off" and rbgit.runbook_dir().is_dir()
    except Exception:
        pass
    for p in sorted(KNOWLEDGE_DIR.rglob("*.md")):
        meta = _read(p.read_text(encoding="utf-8", errors="replace"), str(p.relative_to(KNOWLEDGE_DIR)), bad)
        if meta:
            if git_on and meta.get("type") == "runbook":
                continue                               # runbooks come from the Git repository instead
            meta["path"] = str(p.relative_to(KNOWLEDGE_DIR))
            out.append(meta)
    if git_on:
        from mi import rbgit
        out += rbgit.load_runbooks(bad)
    try:
        from mi import db
        for r in db.q("SELECT id, markdown FROM mi_runbook WHERE enabled ORDER BY id"):
            meta = _read(r["markdown"], f"cockpit:{r['id']}", bad)
            if meta:
                meta.update(path=f"cockpit:{r['id']}", source="cockpit")
                out = [d for d in out if d.get("id") != meta.get("id")] + [meta]
    except Exception:
        pass
    _CACHE.update(ver=ver, docs=out, problems=bad)
    return out


def get(doc_id: str) -> dict | None:
    all_docs = docs()
    idx = _CACHE.get("by_id")
    if idx is None or _CACHE.get("by_id_of") is not all_docs:
        idx = {d.get("id"): d for d in all_docs if d.get("id")}
        _CACHE.update(by_id=idx, by_id_of=all_docs)
    d = idx.get(doc_id)
    if d is None and doc_id and doc_id.startswith("AWX-"):
        from mi import catalog_runbook                 # proposed by the Runbook agent from the AWX catalog
        d = catalog_runbook.get(doc_id)
    return d


def _tokens(s: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9_/]+", s.lower()) if len(t) > 2}


def search(query: str, doc_type: str | None = None, limit: int = 3) -> list[dict]:
    q = _tokens(query)
    scored = []
    for d in docs():
        if doc_type and d.get("type") != doc_type:
            continue
        hay = " ".join([d.get("title", ""), " ".join(d.get("symptoms", [])), " ".join(d.get("cis", [])), d["body"][:1500]])
        score = len(q & _tokens(hay)) + 2 * len(q & _tokens(" ".join(d.get("symptoms", []))))
        if score:
            scored.append((score, d))
    scored.sort(key=lambda x: -x[0])
    return [{"id": d["id"], "type": d.get("type"), "title": d.get("title"), "score": s, "path": d["path"]}
            for s, d in scored[:limit]]
