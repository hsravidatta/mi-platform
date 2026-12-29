"""Services wait for their dependencies at start-up instead of exiting (Kubernetes starts every pod at once)."""
import asyncio

import pytest

from mi import startup


def test_wait_sync_retries_until_the_dependency_answers(monkeypatch):
    monkeypatch.setattr(startup.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 4:
            raise OSError("No route to host")
        return "ok"

    assert startup.wait_sync("Postgres", flaky, total=60) == "ok"
    assert calls["n"] == 4


def test_wait_sync_gives_up_after_its_budget():
    with pytest.raises(OSError):
        startup.wait_sync("Postgres", lambda: (_ for _ in ()).throw(OSError("down")), total=0)


def test_wait_async_retries(monkeypatch):
    async def no_sleep(s):
        return None
    monkeypatch.setattr(startup.asyncio, "sleep", no_sleep)
    calls = {"n": 0}

    async def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionRefusedError("refused")
        return 42

    assert asyncio.run(startup.wait_async("NATS", flaky, total=60)) == 42


def test_budget_reads_the_environment(monkeypatch):
    monkeypatch.setenv("MI_STARTUP_WAIT", "45")
    assert startup.budget() == 45
    monkeypatch.setenv("MI_STARTUP_WAIT", "nonsense")
    assert startup.budget() == 300
