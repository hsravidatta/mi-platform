"""Microsoft Teams posting.

post(card, channel, incident): for an MI, the card goes to the outbox and is sent to that MI's Teams channel with the
connected MIM manager's token (mi.m365), falling back to the Workflows webhook. Without an incident (platform alerts)
it goes straight to the Workflows webhook.
"""
from __future__ import annotations

import logging

import json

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


class WebhookError(RuntimeError):
    pass


def post_webhook(url: str, payload: dict) -> None:
    """POST to a Workflows webhook. 302/401 means the flow only accepts signed-in callers."""
    import time

    from mi import runtime
    started, status = time.time(), None
    try:
        payload = json.loads(runtime.brand(json.dumps(payload)))
        r = httpx.post(url, json=payload, timeout=10, verify=runtime.verify(), follow_redirects=False)
        status = r.status_code
        if r.status_code in (301, 302, 303, 307, 401, 403):
            raise WebhookError(f"Workflows webhook answered {r.status_code}: the flow's 'Who can trigger' is not "
                               "'Anyone', so it requires a Microsoft sign-in. Use Microsoft 365 (channel per MI) or "
                               "set the trigger to 'Anyone'")
        if r.status_code >= 300:
            raise WebhookError(f"Workflows webhook HTTP {r.status_code}: {r.text[:160]}")
    finally:
        record_call("teams", "POST", "Workflows webhook", status, started, emulated=False)


def post(payload: dict, channel: str = "warroom", incident: str | None = None) -> bool:
    """Queue (MI) or send (no MI). Returns True if queued/posted; the MI Cockpit mirrors everything anyway."""
    from mi import m365
    if incident and m365.mode() != "off":
        try:
            m365.enqueue(incident, channel, card=payload)
            return True
        except Exception as exc:
            log.warning("teams outbox failed: %s", exc)
    url = settings.teams_url_exec if channel == "exec" else settings.teams_url_warroom
    if not url:
        return False
    try:
        post_webhook(url, payload)
        return True
    except (httpx.HTTPError, WebhookError) as exc:
        log.warning("teams post failed: %s", exc)
        return False
