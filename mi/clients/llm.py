"""LLM access through YOUR LiteLLM server (OpenAI-compatible).

Modes (LLM_MODE):
  rules   - no LLM calls; agents use deterministic templates (default, runs anywhere)
  live    - call LiteLLM
  record  - call LiteLLM and save responses to cassettes
  replay  - return saved responses; fall back to rules output when no cassette matches

Every model call (and every replayed one) is metered in mi_llm_call: incident, agent, model alias and name,
input/output tokens, latency, outcome and estimated cost. See mi.usage for the reports.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path

from mi.config import settings

log = logging.getLogger("mi.llm")


def _key(alias: str, system: str, user: str) -> str:
    return hashlib.sha256(f"{alias}\n{system}\n{user}".encode()).hexdigest()[:32]


def _estimate(text: str) -> int:
    """~4 characters per token: only used when the server sends no usage block."""
    return max(1, len(text or "") // 4)


def complete(alias: str, system: str, user: str, max_tokens: int = 600, *, agent: str = "",
             incident: str | None = None) -> str | None:
    """Return model text, or None when running in rules mode (caller then uses its template).

    `agent` names the calling agent and `incident` the MI the call is for, so usage can be shown per MI and per
    agent; the incident falls back to the one set with usage.scope() for the current activity."""
    mode = settings.llm_mode
    if mode == "rules":
        return None
    model = settings.model_fast if alias == "fast" else settings.model_reasoning
    path = Path(settings.cassette_dir) / f"{_key(alias, system, user)}.json"
    if mode == "replay":
        if path.exists():
            saved = json.loads(path.read_text())
            u = saved.get("usage") or {}
            _meter(agent, incident, alias, saved.get("model") or model, u.get("input_tokens") or _estimate(system + user),
                   u.get("output_tokens") or _estimate(saved["text"]), 0, True, "replay")
            return saved["text"]
        log.warning("no cassette for %s; using rules output", path.name)
        return None
    if not settings.litellm_url:
        log.warning("LLM_MODE=%s but LITELLM_BASE_URL is empty; using rules output", mode)
        return None
    t0 = time.monotonic()
    try:
        from langchain_openai import ChatOpenAI
        import httpx

        from mi import runtime
        llm = ChatOpenAI(base_url=settings.litellm_url.rstrip("/") + "/v1", api_key=settings.litellm_key or "none",
                         model=model, max_tokens=max_tokens, temperature=0.2, timeout=60,
                         http_client=httpx.Client(verify=runtime.verify(), timeout=60))
        msg = llm.invoke([("system", system), ("user", user)])
        text = msg.content
    except Exception as exc:  # degrade, never fail the incident
        _meter(agent, incident, alias, model, _estimate(system + user), 0, int((time.monotonic() - t0) * 1000), False, mode,
               error=str(exc)[:300])
        log.warning("LLM call failed (%s); using rules output", exc)
        return None
    um = getattr(msg, "usage_metadata", None) or {}
    meta = getattr(msg, "response_metadata", None) or {}
    tin = um.get("input_tokens") or _estimate(system + user)
    tout = um.get("output_tokens") or _estimate(str(text))
    _meter(agent, incident, alias, meta.get("model_name") or model, tin, tout, int((time.monotonic() - t0) * 1000), True, mode)
    if mode == "record":
        os.makedirs(settings.cassette_dir, exist_ok=True)
        path.write_text(json.dumps({"alias": alias, "model": model, "text": text,
                                    "usage": {"input_tokens": tin, "output_tokens": tout}}))
    return str(text)


def _meter(agent: str, incident: str | None, alias: str, model: str, tin: int, tout: int, ms: int, ok: bool, mode: str,
           error: str = "") -> None:
    try:
        from mi import usage
        usage.record(agent=agent, incident=incident, alias=alias, model=model, input_tokens=tin, output_tokens=tout,
                     latency_ms=ms, ok=ok, mode=mode, error=error)
    except Exception as exc:  # metering never breaks an agent
        log.info("usage not recorded: %s", exc)
