"""LLM access through YOUR LiteLLM server (OpenAI-compatible).

Modes (LLM_MODE):
  rules   - no LLM calls; agents use deterministic templates (default, runs anywhere)
  live    - call LiteLLM
  record  - call LiteLLM and save responses to cassettes
  replay  - return saved responses; fall back to rules output when no cassette matches
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path

from mi.config import settings

log = logging.getLogger("mi.llm")


def _key(alias: str, system: str, user: str) -> str:
    return hashlib.sha256(f"{alias}\n{system}\n{user}".encode()).hexdigest()[:32]


def complete(alias: str, system: str, user: str, max_tokens: int = 600) -> str | None:
    """Return model text, or None when running in rules mode (caller then uses its template)."""
    mode = settings.llm_mode
    if mode == "rules":
        return None
    path = Path(settings.cassette_dir) / f"{_key(alias, system, user)}.json"
    if mode == "replay":
        if path.exists():
            return json.loads(path.read_text())["text"]
        log.warning("no cassette for %s; using rules output", path.name)
        return None
    if not settings.litellm_url:
        log.warning("LLM_MODE=%s but LITELLM_BASE_URL is empty; using rules output", mode)
        return None
    try:
        from langchain_openai import ChatOpenAI
        model = settings.model_fast if alias == "fast" else settings.model_reasoning
        import httpx

        from mi import runtime
        llm = ChatOpenAI(base_url=settings.litellm_url.rstrip("/") + "/v1", api_key=settings.litellm_key or "none",
                         model=model, max_tokens=max_tokens, temperature=0.2, timeout=60,
                         http_client=httpx.Client(verify=runtime.verify(), timeout=60))
        text = llm.invoke([("system", system), ("user", user)]).content
    except Exception as exc:  # degrade, never fail the incident
        log.warning("LLM call failed (%s); using rules output", exc)
        return None
    if mode == "record":
        os.makedirs(settings.cassette_dir, exist_ok=True)
        path.write_text(json.dumps({"alias": alias, "text": text}))
    return str(text)
