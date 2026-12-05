"""Connectors that speak each vendor's real API paths (real system or emulator, same code)."""
from __future__ import annotations

import logging
import time

import httpx

from mi import db

log = logging.getLogger("mi.clients")


def record_call(connector: str, method: str, path: str, status: int | None, started: float, emulated: bool) -> None:
    """API activity log shown in the MI Cockpit (/integrations)."""
    try:
        db.q("INSERT INTO mi_api_call (connector, method, path, status, latency_ms, emulated) VALUES (%s,%s,%s,%s,%s,%s)",
             (connector, method, path[:400], status, int((time.time() - started) * 1000), emulated))
    except Exception as exc:  # never let logging break a call
        log.debug("api log failed: %s", exc)


class Logged:
    """Small wrapper around httpx.Client that records every call."""

    def __init__(self, connector: str, base_url: str, emulated: bool, **kw):
        from mi import runtime
        self.connector, self.emulated = connector, emulated
        # trust_env: honours HTTPS_PROXY / NO_PROXY (Admin → Network or the host environment)
        self.http = httpx.Client(base_url=base_url, timeout=kw.pop("timeout", 15), verify=runtime.verify(),
                                 trust_env=True, **kw)

    def request(self, method: str, path: str, **kw) -> httpx.Response:
        started = time.time()
        status = None
        try:
            resp = self.http.request(method, path, **kw)
            status = resp.status_code
            return resp
        finally:
            record_call(self.connector, method, path, status, started, self.emulated)
