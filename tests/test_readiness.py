"""Readiness for Kubernetes probes: /readyz and `mi probe`."""
from mi import readiness


def test_ready_when_all_dependencies_answer(monkeypatch):
    monkeypatch.setattr(readiness, "_pg", lambda: None)
    monkeypatch.setattr(readiness, "_redis", lambda: None)
    monkeypatch.setattr(readiness, "_temporal", lambda: None)
    r = readiness.check()
    assert r["ok"] and set(r["checks"]) == {"postgres", "redis", "temporal"}


def test_one_failing_dependency_makes_it_not_ready(monkeypatch):
    def down():
        raise ConnectionError("refused")
    monkeypatch.setattr(readiness, "_pg", lambda: None)
    monkeypatch.setattr(readiness, "_temporal", down)
    r = readiness.check(redis=False)
    assert not r["ok"] and "refused" in r["checks"]["temporal"]["error"] and "redis" not in r["checks"]


def test_cache_keeps_probes_cheap(monkeypatch):
    calls = []
    monkeypatch.setattr(readiness, "_pg", lambda: calls.append(1))
    readiness._cache.update(t=0.0, v=None)
    readiness.check(temporal=False, redis=False, max_age=60)
    readiness.check(temporal=False, redis=False, max_age=60)
    assert len(calls) == 1
