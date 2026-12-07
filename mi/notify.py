"""Personal notifications, pushed (not polled) over the Cockpit's live stream (SSE, /stream).

push(to=login | [logins], kind, data)  or  push(cap="resolve", …) for everyone whose role has a capability.
The stream delivers a notification only to the people it is for (the server filters; others never receive it), and
never to an impersonated session. Kinds: mention, proposal, ownership, impersonation, impersonation_answer.
"""
from __future__ import annotations

import json
import logging

log = logging.getLogger("mi.notify")


def push(to: str | list[str] | None = None, kind: str = "", data: dict | None = None, cap: str | None = None) -> None:
    to_list = [to] if isinstance(to, str) else [t for t in (to or []) if t]
    if not to_list and not cap:
        return
    msg = {**(data or {}), "type": "notify", "kind": kind, "to": to_list, "cap": cap}
    try:
        import redis

        from mi.config import settings
        from mi.events import CHANNEL
        redis.Redis.from_url(settings.redis_url).publish(CHANNEL, json.dumps(msg, default=str))
    except Exception as exc:                       # a lost notification is caught up on the next page load
        log.info("notify %s failed: %s", kind, exc)


def wanted(msg: dict, user: dict) -> bool:
    """Is this stream message for this user? (non-notify messages: everyone)"""
    if msg.get("type") != "notify":
        return True
    if user.get("impersonator"):
        return False
    if user["name"] in (msg.get("to") or []):
        return True
    cap = msg.get("cap")
    if cap:
        from mi import access
        return access.can(user["role"], cap) or (cap == "admin" and access.is_admin(user))
    return False
