"""Microsoft Teams without admin: post Adaptive Cards to a Workflows webhook URL."""
from __future__ import annotations

import logging

import httpx

from mi.clients import record_call
from mi.config import settings

log = logging.getLogger("mi.teams")


def card(title: str, facts: list[tuple[str, str]] | None = None, text: str = "",
         actions: list[tuple[str, str]] | None = None) -> dict:
    body: list[dict] = [{"type": "TextBlock", "size": "Medium", "weight": "Bolder", "text": title, "wrap": True}]
    if text:
        body.append({"type": "TextBlock", "text": text, "wrap": True})
    if facts:
        body.append({"type": "FactSet", "facts": [{"title": k, "value": v} for k, v in facts]})
    content = {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard",
               "version": "1.4", "body": body,
               "actions": [{"type": "Action.OpenUrl", "title": t, "url": u} for t, u in (actions or [])]}
    return {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive",
                                                "content": content}]}


def post(payload: dict, channel: str = "warroom") -> bool:
    """Returns True if posted. With no URL configured the post is skipped (MI Cockpit mirrors everything)."""
    url = settings.teams_url_exec if channel == "exec" else settings.teams_url_warroom
    if not url:
        return False
    import time
    started = time.time()
    status = None
    try:
        from mi import runtime
        r = httpx.post(url, json=payload, timeout=10, verify=runtime.verify())
        status = r.status_code
        return r.status_code < 300
    except httpx.HTTPError as exc:
        log.warning("teams post failed: %s", exc)
        return False
    finally:
        record_call("teams", "POST", "Workflows webhook", status, started, emulated=False)
