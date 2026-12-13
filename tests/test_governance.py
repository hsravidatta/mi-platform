"""Governance: hash-chained append-only logs, sign-in lock-out, record search. Runs against a scratch table so the
real (append-only) logs are never written by tests; skipped when Postgres is not reachable."""
import os

import pytest

from mi import governance as g


def _db():
    try:
        from mi import db
        db.q("SELECT 1")
        return db
    except Exception:
        return None


db = _db()
needs_db = pytest.mark.skipif(db is None, reason="Postgres not reachable")


@pytest.fixture
def scratch(monkeypatch):
    t = f"mi_test_signin_{os.getpid()}"
    db.q(g.SQL)
    db.q(f"DROP TABLE IF EXISTS {t}; CREATE TABLE {t} (LIKE mi_signin INCLUDING DEFAULTS)")
    db.q(g._trigger_sql(t))
    monkeypatch.setitem(g.CHAINED, t, g.CHAINED["mi_signin"])
    monkeypatch.setitem(g.LOCK_IDS, t, 727199)
    monkeypatch.setattr(g, "_kick", lambda: None)
    yield t
    db.q(f"DROP TABLE IF EXISTS {t}")


def test_digest_depends_on_content_order_and_previous_hash():
    row = {"login": "a", "method": "local", "result": "failed"}
    h1 = g._digest("mi_signin", "", "2026-01-01T00:00:00+00:00", row)
    assert h1 == g._digest("mi_signin", "", "2026-01-01T00:00:00+00:00", dict(row))
    assert h1 != g._digest("mi_signin", "x", "2026-01-01T00:00:00+00:00", row)
    assert h1 != g._digest("mi_signin", "", "2026-01-01T00:00:01+00:00", row)
    assert h1 != g._digest("mi_signin", "", "2026-01-01T00:00:00+00:00", {**row, "result": "success"})


@needs_db
def test_chain_is_append_only_and_detects_tampering(scratch):
    for i in range(4):
        g.append(scratch, {"login": f"u{i}", "method": "local", "result": "failed"})
    assert g.verify(scratch)["ok"] and g.verify(scratch)["rows"] == 4
    for sql in (f"UPDATE {scratch} SET result='success'", f"DELETE FROM {scratch}", f"TRUNCATE {scratch}"):
        with pytest.raises(Exception, match="append-only"):
            db.q(sql)
    # someone with owner rights switches the guard off and rewrites history: the chain shows it
    db.q(f"ALTER TABLE {scratch} DISABLE TRIGGER USER")
    second = db.q(f"SELECT id FROM {scratch} ORDER BY id")[1]["id"]
    db.q(f"UPDATE {scratch} SET result='success' WHERE id=%s", (second,))
    v = g.verify(scratch)
    assert not v["ok"] and v["first_bad"]["id"] == second and "changed" in v["first_bad"]["problem"]
    db.q(f"UPDATE {scratch} SET result='failed' WHERE id=%s", (second,))
    assert g.verify(scratch)["ok"]
    db.q(f"DELETE FROM {scratch} WHERE id=%s", (second,))
    v = g.verify(scratch)
    assert not v["ok"] and "link broken" in v["first_bad"]["problem"]


@needs_db
def test_lock_after_failures_and_unlock_or_success_resets(scratch, monkeypatch):
    monkeypatch.setattr(g, "_lock_policy", lambda: (3, 15))
    rec = lambda result: g.append(scratch, {"login": "Pat", "method": "local", "result": result})  # noqa: E731
    rec("failed"); rec("failed")
    assert not g.lock_state("pat", scratch)["locked"]
    rec("failed")
    st = g.lock_state("PAT", scratch)
    assert st["locked"] and st["failures"] == 3 and st["minutes_left"] >= 14
    rec("unlocked")
    assert not g.lock_state("pat", scratch)["locked"]
    rec("failed"); rec("success"); rec("failed")
    assert g.lock_state("pat", scratch)["failures"] == 1
    monkeypatch.setattr(g, "_lock_policy", lambda: (0, 15))
    rec("failed"); rec("failed"); rec("failed")
    assert not g.lock_state("pat", scratch)["locked"]


@needs_db
def test_record_filters_build_and_run():
    where, args = g._where("signins", {"q": "arjun wrong", "result": "failed", "from": "2026-01-01", "to": "2026-12-31"})
    assert where.count("ILIKE") == 2 * len(g.KINDS["signins"]["text"]) and "result = %s" in where and len(args) > 5
    for kind in g.KINDS:
        r = g.records(kind, {"q": "zz-no-such-thing-zz"}, 5, 0)
        assert r["total"] == 0 and r["rows"] == []
        g.facets(kind)
    assert g.export_csv("apicalls", {"q": "zz-no-such-thing-zz"}).splitlines() == [",".join(g.KINDS["apicalls"]["cols"])]
    assert set(g.allowed_kinds(False)) == {"decisions", "toolcalls", "apicalls"}
