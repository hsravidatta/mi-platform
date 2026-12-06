"""Where the platform's own Postgres and Redis live, editable in Admin → Database & cache.

The settings themselves live in Postgres, so the connection to Postgres can't: it is kept in a small file on a volume
shared by every platform container (DATASTORE_FILE, default /app/state/datastore.json; `.native/datastore.json` in
native mode), with passwords encrypted (same key as Admin secrets). The file wins over PG_DSN / REDIS_URL from .env.
Saved values apply when the platform services restart (Admin offers the restart). Saving is refused unless a
connection test with exactly those values passes; `mi admin datastore-reset` (or deleting the file) goes back to .env.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time
import urllib.parse
from pathlib import Path
from typing import Any

PG_KEYS = ("host", "port", "database", "user", "password", "sslmode", "sslrootcert", "application_name")
REDIS_KEYS = ("host", "port", "db", "username", "password", "tls", "tls_verify")


def path() -> Path:
    p = os.environ.get("DATASTORE_FILE")
    if p:
        return Path(p)
    return Path("/app/state/datastore.json") if Path("/app/state").is_dir() else Path(".native/datastore.json")


def _fernet():
    from cryptography.fernet import Fernet
    seed = os.environ.get("SETTINGS_KEY") or os.environ.get("SESSION_SECRET") or "dev-session-secret-change-me"
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("mi-settings:" + seed).encode()).digest()))


def load() -> dict:
    if os.environ.get("MI_DATASTORE_IGNORE") == "1":
        return {}
    try:
        return json.loads(path().read_text())
    except Exception:
        return {}


def _plain(section: dict) -> dict:
    s = dict(section or {})
    if s.get("password_enc"):
        try:
            s["password"] = _fernet().decrypt(s.pop("password_enc").encode()).decode()
        except Exception:
            s.pop("password_enc", None)
    return s


# ------------------------------------------------------------------ DSN / URL <-> fields
def pg_fields(dsn: str) -> dict:
    u = urllib.parse.urlsplit(dsn)
    q = dict(urllib.parse.parse_qsl(u.query))
    return {"host": u.hostname or "", "port": u.port or 5432, "database": (u.path or "/").lstrip("/"),
            "user": urllib.parse.unquote(u.username or ""), "password": urllib.parse.unquote(u.password or ""),
            "sslmode": q.get("sslmode", "prefer"), "sslrootcert": q.get("sslrootcert", ""),
            "application_name": q.get("application_name", "")}


def pg_dsn(f: dict) -> str:
    auth = urllib.parse.quote(f.get("user") or "", safe="")
    if f.get("password"):
        auth += ":" + urllib.parse.quote(f["password"], safe="")
    q = {k: f[k] for k in ("sslmode", "sslrootcert", "application_name") if f.get(k)}
    return (f"postgresql://{auth}@{f.get('host') or 'localhost'}:{int(f.get('port') or 5432)}/{f.get('database') or 'mi'}"
            + (("?" + urllib.parse.urlencode(q)) if q else ""))


def redis_fields(url: str) -> dict:
    u = urllib.parse.urlsplit(url)
    q = dict(urllib.parse.parse_qsl(u.query))
    return {"host": u.hostname or "", "port": u.port or 6379, "db": int((u.path or "/0").lstrip("/") or 0),
            "username": urllib.parse.unquote(u.username or ""), "password": urllib.parse.unquote(u.password or ""),
            "tls": u.scheme == "rediss", "tls_verify": q.get("ssl_cert_reqs", "required") != "none"}


def redis_url(f: dict) -> str:
    auth = ""
    if f.get("username") or f.get("password"):
        auth = urllib.parse.quote(f.get("username") or "", safe="") + ":" + urllib.parse.quote(f.get("password") or "", safe="") + "@"
    scheme = "rediss" if f.get("tls") else "redis"
    q = "?ssl_cert_reqs=none" if f.get("tls") and not f.get("tls_verify", True) else ""
    return f"{scheme}://{auth}{f.get('host') or 'localhost'}:{int(f.get('port') or 6379)}/{int(f.get('db') or 0)}{q}"


# ------------------------------------------------------------------ effective values (used by mi.config at start)
def effective_pg(env_dsn: str) -> str:
    s = load().get("postgres")
    return pg_dsn({**pg_fields(env_dsn), **_plain(s)}) if s else env_dsn


def effective_redis(env_url: str) -> str:
    s = load().get("redis")
    return redis_url({**redis_fields(env_url), **_plain(s)}) if s else env_url


def describe(env_dsn: str, env_redis: str) -> dict:
    """What Admin shows: current fields (passwords masked), where they come from, and the file."""
    data = load()

    def mask(f: dict) -> dict:
        f = dict(f)
        f["password_set"] = bool(f.get("password"))
        f["password"] = ""
        return f
    pg = {**pg_fields(env_dsn), **_plain(data.get("postgres") or {})}
    rd = {**redis_fields(env_redis), **_plain(data.get("redis") or {})}
    return {"postgres": {**mask(pg), "source": "admin" if data.get("postgres") else "env"},
            "redis": {**mask(rd), "source": "admin" if data.get("redis") else "env"},
            "file": str(path()), "saved_at": data.get("saved_at"), "saved_by": data.get("saved_by"),
            "supervised": os.environ.get("MI_SUPERVISED") == "1"}


def merge_form(kind: str, form: dict, current: dict) -> dict:
    keys = PG_KEYS if kind == "postgres" else REDIS_KEYS
    out = {k: form.get(k, current.get(k)) for k in keys}
    if not form.get("password"):                     # blank password = keep the current one
        out["password"] = current.get("password", "")
    return out


def save(kind: str, fields: dict, by: str) -> None:
    data = load()
    sec = {k: v for k, v in fields.items() if k != "password"}
    if fields.get("password"):
        sec["password_enc"] = _fernet().encrypt(fields["password"].encode()).decode()
    data[kind] = sec
    data["saved_at"], data["saved_by"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), by
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(p)


def reset(kind: str | None = None) -> None:
    data = load()
    for k in ([kind] if kind else ["postgres", "redis"]):
        data.pop(k, None)
    p = path()
    if any(k in data for k in ("postgres", "redis")):
        p.write_text(json.dumps(data, indent=2))
    elif p.exists():
        p.unlink()


# ------------------------------------------------------------------ connection tests
def test_pg(f: dict) -> dict:
    import psycopg
    steps: list[dict] = []
    t = time.time()
    try:
        with psycopg.connect(pg_dsn(f), connect_timeout=8, autocommit=True) as c:
            steps.append({"name": "Connect", "status": "ok", "ms": int((time.time() - t) * 1000),
                          "detail": f"{f.get('user')}@{f.get('host')}:{f.get('port')}/{f.get('database')}"})
            v = c.execute("SHOW server_version").fetchone()[0]
            ssl = c.execute("SELECT coalesce((SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()), false)").fetchone()[0]
            steps.append({"name": "Server", "status": "ok" if int(v.split(".")[0]) >= 14 else "warn",
                          "detail": f"PostgreSQL {v} · TLS {'on' if ssl else 'off'}"})
            ext = c.execute("SELECT 1 FROM pg_available_extensions WHERE name='vector'").fetchone()
            steps.append({"name": "pgvector", "status": "ok" if ext else "warn",
                          "detail": "available" if ext else "not available (needed later for long-term memory)"})
            can = c.execute("SELECT has_database_privilege(current_user, current_database(), 'CREATE')").fetchone()[0]
            steps.append({"name": "Create tables", "status": "ok" if can else "fail",
                          "detail": "allowed" if can else "the user can't create tables in this database"})
            n = c.execute("SELECT count(*) FROM information_schema.tables WHERE table_name LIKE 'mi\\_%'").fetchone()[0]
            steps.append({"name": "MI schema", "status": "ok" if n else "warn",
                          "detail": f"{n} MI tables found" if n else "empty database: the schema is created on restart, "
                          "but settings, users and MI history are not copied (restore a pg_dump first)"})
            mx = c.execute("SHOW max_connections").fetchone()[0]
            steps.append({"name": "max_connections", "status": "ok" if int(mx) >= 100 else "warn", "detail": mx})
    except Exception as exc:
        steps.append({"name": "Connect", "status": "fail", "ms": int((time.time() - t) * 1000),
                      "detail": f"{type(exc).__name__}: {exc}"[:300]})
    return {"ok": all(s["status"] != "fail" for s in steps), "steps": steps}


def test_redis(f: dict) -> dict:
    import redis
    steps: list[dict] = []
    t = time.time()
    try:
        r = redis.Redis.from_url(redis_url(f), socket_timeout=6, socket_connect_timeout=6)
        r.ping()
        steps.append({"name": "Connect + PING", "status": "ok", "ms": int((time.time() - t) * 1000),
                      "detail": f"{f.get('host')}:{f.get('port')} db {f.get('db')} · TLS {'on' if f.get('tls') else 'off'}"})
        info = r.info("server")
        steps.append({"name": "Server", "status": "ok",
                      "detail": f"{'Valkey' if info.get('valkey_version') else 'Redis'} {info.get('valkey_version') or info.get('redis_version')}"})
        k = f"mi:datastore-test:{os.getpid()}"
        r.set(k, "1", ex=10)
        r.publish("mi:datastore-test", "1")
        steps.append({"name": "Read / write / pub-sub", "status": "ok" if r.get(k) else "fail", "detail": "SET, GET, PUBLISH"})
    except Exception as exc:
        steps.append({"name": "Connect", "status": "fail", "ms": int((time.time() - t) * 1000),
                      "detail": f"{type(exc).__name__}: {exc}"[:300]})
    return {"ok": all(s["status"] != "fail" for s in steps), "steps": steps}


def request_restart(redis_url_now: str) -> bool:
    """Ask every platform process to restart (they exit; Docker's restart policy starts them with the new file)."""
    import redis
    try:
        redis.Redis.from_url(redis_url_now, socket_timeout=3).publish("mi:restart", "datastore")
        return True
    except Exception:
        return False


def listen_for_restart(redis_url_now: str, name: str) -> None:
    """Supervised containers only (MI_SUPERVISED=1): exit on 'mi:restart' so Docker starts us with new settings."""
    if os.environ.get("MI_SUPERVISED") != "1":
        return
    import threading

    def run() -> None:
        import redis
        while True:
            try:
                ps = redis.Redis.from_url(redis_url_now).pubsub()
                ps.subscribe("mi:restart")
                for m in ps.listen():
                    if m.get("type") == "message":
                        import logging
                        logging.getLogger("mi").warning("%s restarting to apply new database/cache settings", name)
                        time.sleep(1.5)
                        os._exit(0)
            except Exception:
                time.sleep(5)
    threading.Thread(target=run, daemon=True, name="restart-listener").start()


def merge_current(kind: str, env_dsn: str, env_redis: str) -> dict[str, Any]:
    data = load()
    if kind == "postgres":
        return {**pg_fields(env_dsn), **_plain(data.get("postgres") or {})}
    return {**redis_fields(env_redis), **_plain(data.get("redis") or {})}
