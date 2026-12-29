"""Start-up waits: a service that starts before Postgres, NATS or Temporal waits for them instead of exiting.

On Kubernetes every pod starts at once (after `k3d cluster start`, a node restart or a reschedule), and a process that
exits on its first refused connection goes into CrashLoopBackOff, whose back-off grows to 5 minutes. Docker Compose hid
this with depends_on. MI_STARTUP_WAIT (seconds, default 300) is how long to wait before giving up.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Awaitable, Callable

log = logging.getLogger("mi.startup")


def budget() -> float:
    try:
        return float(os.environ.get("MI_STARTUP_WAIT", "300"))
    except ValueError:
        return 300.0


def _delays(total: float):
    end, d = time.monotonic() + total, 1.0
    while True:
        left = end - time.monotonic()
        if left <= 0:
            return
        yield min(d, left)
        d = min(d * 2, 10.0)


def wait_sync(what: str, fn: Callable[[], Any], total: float | None = None) -> Any:
    """Call fn until it succeeds; between tries wait 1, 2, 4 … 10 s; after `total` seconds raise the last error."""
    delays, n = _delays(budget() if total is None else total), 0
    while True:
        try:
            out = fn()
            if n:
                log.info("%s is reachable", what)
            return out
        except Exception as exc:
            d = next(delays, None)
            if d is None:
                raise
            n += 1
            log.warning("waiting for %s (%s): %s", what, n, str(exc).splitlines()[0][:200])
            time.sleep(d)


async def wait_async(what: str, fn: Callable[[], Awaitable[Any]], total: float | None = None) -> Any:
    delays, n = _delays(budget() if total is None else total), 0
    while True:
        try:
            out = await fn()
            if n:
                log.info("%s is reachable", what)
            return out
        except Exception as exc:
            d = next(delays, None)
            if d is None:
                raise
            n += 1
            log.warning("waiting for %s (%s): %s", what, n, str(exc).splitlines()[0][:200])
            await asyncio.sleep(d)
