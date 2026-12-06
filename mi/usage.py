"""AI usage metering: one row per model call (mi_llm_call), and the reports built on it.

Standard metrics, the same everywhere: requests (model calls), input tokens, output tokens, total tokens,
estimated cost, average latency and failed calls. People see their own MIs; administrators see everything,
by MI, by agent, by model and by day.
"""
from __future__ import annotations

import contextvars
import json
import logging
from contextlib import contextmanager
from typing import Iterator

from mi import db

log = logging.getLogger("mi.usage")

SQL = """
CREATE TABLE IF NOT EXISTS mi_llm_call (
  id BIGSERIAL PRIMARY KEY,
  ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  incident TEXT,
  agent TEXT NOT NULL DEFAULT '',
  alias TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL DEFAULT '',
  input_tokens INT NOT NULL DEFAULT 0,
  output_tokens INT NOT NULL DEFAULT 0,
  latency_ms INT NOT NULL DEFAULT 0,
  ok BOOLEAN NOT NULL DEFAULT true,
  mode TEXT NOT NULL DEFAULT 'live',
  cost_usd NUMERIC(12,6) NOT NULL DEFAULT 0,
  error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS mi_llm_call_incident ON mi_llm_call (incident, ts);
CREATE INDEX IF NOT EXISTS mi_llm_call_ts ON mi_llm_call (ts);
"""

_incident: contextvars.ContextVar[str | None] = contextvars.ContextVar("mi_usage_incident", default=None)


@contextmanager
def scope(incident: str | None) -> Iterator[None]:
    """Attribute model calls made inside this block to an MI, when the caller cannot pass it."""
    tok = _incident.set(incident)
    try:
        yield
    finally:
        _incident.reset(tok)


def _prices() -> dict:
    """USD per 1M tokens, per model name or alias: {"mi-fast": [0.25, 1.25], ...} (Admin → AI models)."""
    try:
        from mi import runtime
        raw = runtime.get("llm_prices") or "{}"
        return json.loads(raw) if isinstance(raw, str) else dict(raw)
    except Exception:
        return {}


def cost(model: str, alias: str, tin: int, tout: int) -> float:
    p = _prices()
    rate = p.get(model) or p.get(alias) or p.get("*")
    if not rate:
        return 0.0
    return round(tin / 1e6 * float(rate[0]) + tout / 1e6 * float(rate[1]), 6)


def record(*, agent: str, incident: str | None, alias: str, model: str, input_tokens: int, output_tokens: int,
           latency_ms: int = 0, ok: bool = True, mode: str = "live", error: str = "") -> None:
    incident = incident or _incident.get()
    try:
        from mi import telemetry
        telemetry.add("llm_requests", 1, agent=agent, model=model, ok=ok)
        telemetry.add("llm_tokens", int(input_tokens or 0), agent=agent, model=model, direction="input")
        telemetry.add("llm_tokens", int(output_tokens or 0), agent=agent, model=model, direction="output")
        telemetry.add("llm_latency", int(latency_ms or 0), agent=agent, model=model)
    except Exception:
        pass
    db.q1("INSERT INTO mi_llm_call (incident, agent, alias, model, input_tokens, output_tokens, latency_ms, ok, mode, "
          "cost_usd, error) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
          (incident, agent or "unknown", alias, model, int(input_tokens or 0), int(output_tokens or 0), int(latency_ms or 0),
           ok, mode, cost(model, alias, int(input_tokens or 0), int(output_tokens or 0)), error))


def record_remote(incident: str, agent: str, calls: list[dict] | None) -> None:
    """LOB agents (A2A) report their own model calls with the finding; they are metered here."""
    for c in calls or []:
        try:
            record(agent=agent, incident=incident, alias=c.get("alias", "fast"), model=c.get("model", ""),
                   input_tokens=c.get("input_tokens", 0), output_tokens=c.get("output_tokens", 0),
                   latency_ms=c.get("latency_ms", 0), ok=c.get("ok", True), mode=c.get("mode", "live"))
        except Exception as exc:
            log.info("remote usage not recorded: %s", exc)


METRICS = ("count(*) AS requests, coalesce(sum(input_tokens),0)::bigint AS input_tokens, "
           "coalesce(sum(output_tokens),0)::bigint AS output_tokens, "
           "coalesce(sum(input_tokens+output_tokens),0)::bigint AS total_tokens, "
           "coalesce(sum(cost_usd),0)::float AS cost_usd, coalesce(avg(latency_ms),0)::int AS avg_latency_ms, "
           "count(*) FILTER (WHERE NOT ok) AS failed, max(ts) AS last_call")


def _agg(where: str, params: dict, group: str | None = None, label: str = "key", limit: int = 100,
         order: str = "total_tokens DESC") -> list[dict] | dict:
    if not group:
        return db.q1(f"SELECT {METRICS} FROM mi_llm_call c WHERE {where}", params) or {}
    rows = db.q(f"SELECT {group} AS {label}, {METRICS} FROM mi_llm_call c WHERE {where} GROUP BY 1 "
                f"ORDER BY {order} LIMIT {int(limit)}", params)
    for r in rows:
        if r.get("last_call"):
            r["last_call"] = r["last_call"].isoformat()
        if label == "day" and r.get("day"):
            r["day"] = str(r["day"])
    return rows


def _fix(t: dict) -> dict:
    if t.get("last_call"):
        t["last_call"] = t["last_call"].isoformat()
    return t


def for_incident(number: str) -> dict:
    p = {"n": number}
    return {"incident": number, "totals": _fix(_agg("incident=%(n)s", p)),
            "by_agent": _agg("incident=%(n)s", p, "agent", "agent"),
            "by_model": _agg("incident=%(n)s", p, "model", "model")}


HANDLED = ("SELECT number FROM mi_incident i WHERE i.owner=%(me)s OR (i.owner IS NULL AND EXISTS (SELECT 1 FROM mi_event e "
           "WHERE e.incident=i.number AND e.actor_type='human' AND e.actor IN (%(me)s, %(disp)s)))")


def for_user(login: str, display: str, days: int = 90) -> dict:
    """Usage over the MIs this person handled (owns, or acted on while unowned) — nothing else."""
    p = {"me": login, "disp": display, "days": days}
    w = f"incident IN ({HANDLED}) AND ts > now() - make_interval(days => %(days)s)"
    return {"days": days, "totals": _fix(_agg(w, p)),
            "by_mi": _agg(w, p, "incident", "incident", 50, "last_call DESC"),
            "by_agent": _agg(w, p, "agent", "agent"), "by_model": _agg(w, p, "model", "model")}


def overall(days: int = 30, incident: str = "", agent: str = "", model: str = "") -> dict:
    """Administrator view: everything, with optional filters."""
    p = {"days": days, "inc": incident, "agent": agent, "model": model}
    w = ("ts > now() - make_interval(days => %(days)s) AND (%(inc)s='' OR incident=%(inc)s) "
         "AND (%(agent)s='' OR agent=%(agent)s) AND (%(model)s='' OR model=%(model)s)")
    return {"days": days, "filters": {"incident": incident, "agent": agent, "model": model},
            "totals": _fix(_agg(w, p)),
            "by_mi": _agg(w + " AND incident IS NOT NULL", p, "incident", "incident", 50),
            "by_agent": _agg(w, p, "agent", "agent"),
            "by_model": _agg(w, p, "model", "model"),
            "by_alias": _agg(w, p, "alias", "alias"),
            "by_day": _agg(w, p, "date_trunc('day', ts)::date", "day", 120, "day")}
