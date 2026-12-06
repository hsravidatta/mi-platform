"""E-mail recipient allow-list, OpenTelemetry config helpers, and the Postgres/Redis datastore file (no services)."""
import pytest

from mi import datastore, mailer, telemetry


def test_only_allowed_domains_receive_mail(monkeypatch):
    monkeypatch.setattr(mailer, "allowed_domains", lambda: ["northwind.example", "*.northwind.co.uk"])
    assert mailer.check_recipients([" Arjun.Mehta@northwind.example ", "arjun.mehta@northwind.example",
                                    "x@eu.northwind.co.uk"]) == ["arjun.mehta@northwind.example", "x@eu.northwind.co.uk"]
    with pytest.raises(mailer.MailError, match="refused: someone@gmail.com"):
        mailer.check_recipients(["a@northwind.example", "someone@gmail.com"])
    with pytest.raises(mailer.MailError, match="Not an e-mail address"):
        mailer.check_recipients(["not-an-address"])
    with pytest.raises(mailer.MailError, match="at least one"):
        mailer.check_recipients([])
    assert not mailer.domain_ok("a@northwind.example.evil.com", ["northwind.example"])


def test_otel_headers_and_disabled_export_is_a_noop(monkeypatch):
    assert telemetry._headers("Authorization=Api-Token abc, x-team = 7\nk=v=w") == \
        {"Authorization": "Api-Token abc", "x-team": "7", "k": "v=w"}
    monkeypatch.setattr(telemetry.settings, "otel_enabled", False)
    assert telemetry.SW["traces"].current() is None
    telemetry.add("events", 1, kind="x")          # no provider set up: must not raise


def test_datastore_dsn_round_trip_and_file(tmp_path, monkeypatch):
    f = datastore.pg_fields("postgresql://mi:p%40ss@db.example:6543/mi?sslmode=require")
    assert f["host"] == "db.example" and f["port"] == 6543 and f["password"] == "p@ss" and f["sslmode"] == "require"
    assert datastore.pg_fields(datastore.pg_dsn(f)) == f
    r = datastore.redis_fields("rediss://default:t0k@cache.example:6380/2")
    assert r["tls"] and r["db"] == 2 and r["password"] == "t0k"
    assert datastore.redis_fields(datastore.redis_url(r)) == r
    monkeypatch.setenv("DATASTORE_FILE", str(tmp_path / "ds.json"))
    datastore.save("postgres", {**f, "host": "managed.example", "password": "s3cret"}, "admin")
    raw = (tmp_path / "ds.json").read_text()
    assert "s3cret" not in raw and "password_enc" in raw            # encrypted at rest
    eff = datastore.effective_pg("postgresql://mi:mi@localhost:5432/mi")
    assert "managed.example" in eff and "s3cret" in eff
    d = datastore.describe("postgresql://mi:mi@localhost:5432/mi", "redis://localhost:6379/0")
    assert d["postgres"]["source"] == "admin" and d["postgres"]["password"] == "" and d["redis"]["source"] == "env"
    datastore.reset("postgres")
    assert datastore.effective_pg("postgresql://mi:mi@localhost:5432/mi") == "postgresql://mi:mi@localhost:5432/mi"
