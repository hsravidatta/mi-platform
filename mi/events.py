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
    try:
        from mi import telemetry
        telemetry.add("events", 1, kind=kind, actor_type=actor_type)
    except Exception:
        pass
    try:
        from mi import runtime
        summary = runtime.brand(summary)
    except Exception:
        pass
    imp = None
    if actor_type == "human":                   # who really acted, when someone is acting as this person
        try:
            from mi import impersonation
            imp = impersonation.current.get()
        except Exception:
            imp = None
        if imp:
            summary = f"{summary} [{actor} — impersonated by {imp}]"
    row = db.q1(
        "INSERT INTO mi_event (incident, actor_type, actor, kind, summary, evidence, payload, impersonator) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id, ts",
        (incident, actor_type, actor, kind, summary, db.j(evidence or []), db.j(payload or {}), imp),
    )
    event = {"id": row["id"], "ts": row["ts"].isoformat(), "incident": incident, "actor_type": actor_type,
             "actor": actor, "kind": kind, "summary": summary, "evidence": evidence or [], "payload": payload or {},
             "impersonator": imp}
    try:
        _r().publish(CHANNEL, json.dumps(event, default=str))
    except redis.RedisError as exc:  # live view degrades, the log is still written
        log.warning("redis publish failed: %s", exc)
    log.info("[%s] %s %s: %s", incident, actor, kind, summary)
    if incident and kind in MIRROR:
        _mirror(incident, actor, kind, summary)
    return event


# Key agent events are mirrored into the MI's war room, so SMEs see what the agents are doing without switching views.
MIRROR = {"finding", "hypothesis", "approval_requested", "approval_decided", "action_executed", "verify",
          "state_change", "change_created", "resolved", "rca_drafted", "step_skipped", "investigation_open",
          "awaiting_manual", "manual_resolution"}
ACTOR_NAME = {"mi-intake": "MI intake agent", "mi-commander": "MI Commander", "svc-executor": "Executor", "agent-runbook": "Runbook agent",
              "agent-erp": "ERP agent", "agent-network": "Network agent", "agent-security": "Security agent",
              "agent-cloud": "Cloud agent", "agent-summary": "Summary agent", "agent-rca": "RCA agent"}


def _mirror(incident: str, actor: str, kind: str, summary: str) -> None:
    try:
        if not db.q1("SELECT 1 AS x FROM mi_warroom_member WHERE incident=%s LIMIT 1", (incident,)):
            return
        human = kind == "approval_decided"
        row = db.q1("INSERT INTO mi_warroom_msg (incident, author, team, source, text, tags) VALUES (%s,%s,%s,'agent',%s,%s) "
                    "RETURNING *", (incident, ACTOR_NAME.get(actor, actor) if not human else "MI Commander",
                                    "AI agent", summary, db.j([kind])))
        _r().publish(CHANNEL, json.dumps({"type": "warroom", "incident": incident, "event": "message", "message": row},
                                         default=str))
        from mi import m365
        if kind in m365.TEAMS_MIRROR:
            m365.mirror_text(incident, row["author"], summary)
    except Exception as exc:  # the war room mirror must never break the incident
        log.warning("war room mirror failed: %s", exc)


def timeline(incident: str, after_id: int = 0) -> list[dict]:
    return db.q("SELECT * FROM mi_event WHERE incident=%s AND id>%s ORDER BY id", (incident, after_id))


def recent(limit: int = 200) -> list[dict]:
    return list(reversed(db.q("SELECT * FROM mi_event ORDER BY id DESC LIMIT %s", (limit,))))
