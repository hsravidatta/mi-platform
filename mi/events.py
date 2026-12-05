"""Append-only event log (Postgres) + live fan-out to the MI Cockpit (Redis pub/sub)."""
from __future__ import annotations

import json
import logging
from typing import Any

import redis

from mi import db
from mi.config import settings

log = logging.getLogger("mi.events")
CHANNEL = "mi:events"
_redis: redis.Redis | None = None


def _r() -> redis.Redis:
    global _redis
    if _redis is None:
        _redis = redis.Redis.from_url(settings.redis_url, decode_responses=True)
    return _redis


def emit(incident: str | None, actor: str, kind: str, summary: str,
         evidence: list[Any] | None = None, payload: dict | None = None,
         actor_type: str = "agent") -> dict:
    row = db.q1(
        "INSERT INTO mi_event (incident, actor_type, actor, kind, summary, evidence, payload) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id, ts",
        (incident, actor_type, actor, kind, summary, db.j(evidence or []), db.j(payload or {})),
    )
    event = {"id": row["id"], "ts": row["ts"].isoformat(), "incident": incident, "actor_type": actor_type,
             "actor": actor, "kind": kind, "summary": summary, "evidence": evidence or [], "payload": payload or {}}
    try:
        _r().publish(CHANNEL, json.dumps(event, default=str))
    except redis.RedisError as exc:  # live view degrades, the log is still written
        log.warning("redis publish failed: %s", exc)
    log.info("[%s] %s %s: %s", incident, actor, kind, summary)
    return event


def timeline(incident: str, after_id: int = 0) -> list[dict]:
    return db.q("SELECT * FROM mi_event WHERE incident=%s AND id>%s ORDER BY id", (incident, after_id))


def recent(limit: int = 200) -> list[dict]:
    return list(reversed(db.q("SELECT * FROM mi_event ORDER BY id DESC LIMIT %s", (limit,))))
