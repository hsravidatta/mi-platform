"""Postgres access (psycopg 3) through a small per-process connection pool."""
from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg
from psycopg.rows import dict_row

from mi.config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS mi_event (
  id BIGSERIAL PRIMARY KEY,
  incident TEXT,
  ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  actor_type TEXT NOT NULL,          -- agent | human | system
  actor TEXT NOT NULL,
  kind TEXT NOT NULL,
  summary TEXT NOT NULL,
  evidence JSONB NOT NULL DEFAULT '[]',
  payload JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS mi_event_incident ON mi_event (incident, id);

CREATE TABLE IF NOT EXISTS mi_incident (
  number TEXT PRIMARY KEY,
  sys_id TEXT,
  title TEXT,
  priority INT,
  mode TEXT NOT NULL DEFAULT 'mi',    -- mi | watch | child
  parent TEXT,
  stage TEXT NOT NULL DEFAULT 'DETECTED',
  service TEXT,
  ci TEXT,
  impacted_cis JSONB NOT NULL DEFAULT '[]',
  impacted_services JSONB NOT NULL DEFAULT '[]',
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS mi_approval (
  id TEXT PRIMARY KEY,
  incident TEXT NOT NULL,
  workflow_id TEXT NOT NULL,
  tier INT NOT NULL,
  title TEXT NOT NULL,
  why TEXT,
  blast_radius TEXT,
  rollback TEXT,
  change_number TEXT,
  step JSONB NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'pending',   -- pending | approved | rejected
  decided_by TEXT,
  reason TEXT,
  escalation_level INT NOT NULL DEFAULT 0,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  decided_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS mi_summary (
  incident TEXT NOT NULL,
  version INT NOT NULL,
  body JSONB NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (incident, version)
);

CREATE TABLE IF NOT EXISTS mi_tool_call (
  id BIGSERIAL PRIMARY KEY,
  ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  agent TEXT NOT NULL,
  tool TEXT NOT NULL,
  tier INT NOT NULL,
  allowed BOOLEAN NOT NULL,
  reason TEXT,
  latency_ms INT,
  incident TEXT
);

CREATE TABLE IF NOT EXISTS mi_api_call (
  id BIGSERIAL PRIMARY KEY,
  ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  connector TEXT NOT NULL,
  method TEXT NOT NULL,
  path TEXT NOT NULL,
  status INT,
  latency_ms INT,
  emulated BOOLEAN NOT NULL DEFAULT true
);

-- emulator storage (kept in the same database for the prototype)
CREATE TABLE IF NOT EXISTS snow_attachment (
  sys_id TEXT PRIMARY KEY, table_name TEXT NOT NULL, table_sys_id TEXT NOT NULL, file_name TEXT NOT NULL,
  content_type TEXT NOT NULL, size_bytes INT NOT NULL, data BYTEA NOT NULL, sys_created_on TIMESTAMPTZ NOT NULL DEFAULT now(),
  sys_created_by TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS snow_record (
  tbl TEXT NOT NULL,
  sys_id TEXT NOT NULL,
  data JSONB NOT NULL,
  PRIMARY KEY (tbl, sys_id)
);
CREATE TABLE IF NOT EXISTS snow_counter (tbl TEXT PRIMARY KEY, n INT NOT NULL);
CREATE TABLE IF NOT EXISTS opsramp_alert (
  id TEXT PRIMARY KEY,
  tenant TEXT NOT NULL,
  data JSONB NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- war room (one per Major Incident): SMEs and agents talk; the Scribe agent tags what matters for RCA + comms
CREATE TABLE IF NOT EXISTS mi_warroom_member (
  incident TEXT NOT NULL,
  name TEXT NOT NULL,
  team TEXT,
  role TEXT,
  status TEXT NOT NULL DEFAULT 'invited',   -- invited | joined
  invited_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  joined_at TIMESTAMPTZ,
  PRIMARY KEY (incident, name)
);
CREATE TABLE IF NOT EXISTS mi_warroom_msg (
  id BIGSERIAL PRIMARY KEY,
  incident TEXT NOT NULL,
  ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  author TEXT NOT NULL,
  team TEXT,
  source TEXT NOT NULL DEFAULT 'cockpit',   -- cockpit | teams | agent
  text TEXT NOT NULL,
  tags JSONB NOT NULL DEFAULT '[]',         -- observation | hypothesis | action | decision | customer_impact | question
  reply_to BIGINT
);
CREATE INDEX IF NOT EXISTS mi_warroom_msg_incident ON mi_warroom_msg (incident, id);

-- RCA / post-incident report drafted by the RCA agent at resolution
CREATE TABLE IF NOT EXISTS mi_report (
  incident TEXT PRIMARY KEY,
  body JSONB NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE mi_incident ADD COLUMN IF NOT EXISTS declared_at TIMESTAMPTZ;
ALTER TABLE mi_incident ADD COLUMN IF NOT EXISTS resolved_at TIMESTAMPTZ;
ALTER TABLE mi_incident ADD COLUMN IF NOT EXISTS root_cause TEXT;
ALTER TABLE mi_incident ADD COLUMN IF NOT EXISTS historical BOOLEAN NOT NULL DEFAULT false;
-- who owns the MI in the Cockpit (MIM manager or engineer); drives "My MIs"
ALTER TABLE mi_incident ADD COLUMN IF NOT EXISTS owner TEXT;
ALTER TABLE mi_incident ADD COLUMN IF NOT EXISTS owner_name TEXT;
ALTER TABLE mi_incident ADD COLUMN IF NOT EXISTS owned_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS mi_incident_mode_stage ON mi_incident (mode, stage);
CREATE INDEX IF NOT EXISTS mi_incident_owner ON mi_incident (owner) WHERE owner IS NOT NULL;
CREATE INDEX IF NOT EXISTS mi_event_incident_kind ON mi_event (incident, kind, id);
CREATE INDEX IF NOT EXISTS mi_approval_status ON mi_approval (status, incident);
CREATE INDEX IF NOT EXISTS mi_incident_created ON mi_incident (created_at DESC);
CREATE INDEX IF NOT EXISTS mi_event_human_actor ON mi_event (actor, incident) WHERE actor_type='human';
"""


_pool = None
_pool_lock = threading.Lock()
_db_seen = {"ok": False}


def _get_pool():
    """One small connection pool per process (psycopg_pool); without it, one connection per call as before."""
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                try:
                    from psycopg_pool import ConnectionPool
                    _pool = ConnectionPool(settings.pg_dsn, min_size=0, max_size=int(os.environ.get("PG_POOL_MAX", "16")),
                                           kwargs={"autocommit": True, "row_factory": dict_row}, open=True,
                                           check=ConnectionPool.check_connection)
                    import atexit
                    atexit.register(_pool.close, timeout=1)
                except ImportError:
                    _pool = False
    return _pool


@contextmanager
def conn() -> Iterator[psycopg.Connection]:
    pool = _get_pool()
    if pool and _db_seen["ok"]:          # until the database has answered once, connect directly so a DB that is down
        with pool.connection(timeout=15) as c:   # fails at once instead of waiting for the pool
            yield c
        return
    with psycopg.connect(settings.pg_dsn, autocommit=True, row_factory=dict_row, connect_timeout=5) as c:
        _db_seen["ok"] = True
        yield c


def init_schema() -> None:
    """Idempotent. Serialised with a Postgres advisory lock, so several API workers, workers and replicas starting
    together never race on CREATE TABLE / ALTER TABLE."""
    from mi import startup                  # waits for Postgres when the service starts first (Kubernetes)
    lock_conn = startup.wait_sync("Postgres", lambda: psycopg.connect(settings.pg_dsn, autocommit=True))
    with lock_conn as lockc:
        lockc.execute("SELECT pg_advisory_lock(727001)")
        try:
            with conn() as c:
                c.execute(SCHEMA)
            from mi import runtime          # settings, users, roles, health tables + one-time import from access.yaml
            runtime.init()
        finally:
            lockc.execute("SELECT pg_advisory_unlock(727001)")


def q(sql: str, params: tuple | dict | None = None) -> list[dict[str, Any]]:
    with conn() as c:
        cur = c.execute(sql, params)
        return cur.fetchall() if cur.description else []


def q1(sql: str, params: tuple | dict | None = None) -> dict[str, Any] | None:
    rows = q(sql, params)
    return rows[0] if rows else None


def j(value: Any) -> str:
    return json.dumps(value, default=str)
