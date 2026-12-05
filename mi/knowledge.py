"""Knowledge repository: Markdown docs with YAML front-matter (runbooks, known errors, PIRs, services).

Milestone 1 uses keyword scoring; milestone 2 adds Qwen3 embeddings + reranker in pgvector (docs/10).
"""
from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path

import yaml

KNOWLEDGE_DIR = Path(os.environ.get("KNOWLEDGE_DIR", Path(__file__).resolve().parent.parent / "knowledge"))


@lru_cache(maxsize=1)
def docs() -> list[dict]:
    out = []
    for p in sorted(KNOWLEDGE_DIR.rglob("*.md")):
        text = p.read_text(encoding="utf-8")
        m = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.S)
        if not m:
            continue
        meta = yaml.safe_load(m.group(1)) or {}
        meta["body"] = m.group(2)
        meta["path"] = str(p.relative_to(KNOWLEDGE_DIR))
        out.append(meta)
    return out


def get(doc_id: str) -> dict | None:
    return next((d for d in docs() if d.get("id") == doc_id), None)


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
