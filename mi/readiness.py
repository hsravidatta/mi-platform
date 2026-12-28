"""Readiness checks for container orchestrators (Kubernetes probes, Docker health checks).

`/healthz` (API) only says the process answers: Kubernetes restarts the pod when it stops answering.
`/readyz` (API) and `mi probe` (workers, intake) also check the dependencies the process needs before it should get
traffic or work: Postgres, Redis (API) and the Temporal frontend (workers). A failing dependency makes the pod
not-ready, so it is taken out of the Service, but not restarted: restarting would not fix the database.
"""
from __future__ import annotations

import time
from typing import Any

_cache: dict[str, Any] = {"t": 0.0, "v": None}


def _timed(fn) -> dict:
    t = time.monotonic()
    try:
        fn()
        return {"ok": True, "ms": int((time.monotonic() - t) * 1000)}
    except Exception as exc:
        return {"ok": False, "ms": int((time.monotonic() - t) * 1000), "error": f"{type(exc).__name__}: {exc}"[:200]}


def _pg() -> None:
    import psycopg
    from mi.config import settings
    with psycopg.connect(settings.pg_dsn, connect_timeout=3) as c:
        c.execute("SELECT 1")


def _redis() -> None:
    import redis
    from mi.config import settings
    redis.Redis.from_url(settings.redis_url, socket_connect_timeout=3, socket_timeout=3).ping()


def _temporal() -> None:
    import asyncio
    from temporalio.client import Client
    from mi.config import settings

    async def go():
        await asyncio.wait_for(Client.connect(settings.temporal_host, namespace=getattr(settings, "temporal_namespace", "default")), 5)
    asyncio.run(go())


def check(temporal: bool = True, redis: bool = True, max_age: float = 0.0) -> dict:
    if max_age and _cache["v"] and time.monotonic() - _cache["t"] < max_age:
        return _cache["v"]
    checks = {"postgres": _timed(_pg)}
    if redis:
        checks["redis"] = _timed(_redis)
    if temporal:
        checks["temporal"] = _timed(_temporal)
    out = {"ok": all(c["ok"] for c in checks.values()), "checks": checks}
    _cache.update(t=time.monotonic(), v=out)
    return out
