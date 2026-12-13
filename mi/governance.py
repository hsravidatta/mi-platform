"""Governance records: who signed in, what changed, and proof that the trail was not edited afterwards.

* **Sign-ins** (`mi_signin`): every local and Entra ID sign-in, failed attempt, lock-out, unlock and sign-out, with
  the method, IP address and browser. Local accounts lock after N failed attempts in a row (Admin → Platform →
  Audit log); Entra ID accounts are protected by Entra's own smart lock-out, so only the outcome is recorded here.
* **Tamper evidence**: `mi_setting_audit` (the audit log) and `mi_signin` are *hash-chained*: each row stores the
  SHA-256 of its own content plus the previous row's hash, so editing or deleting any row breaks every hash after
  it. A database trigger also refuses UPDATE, DELETE and TRUNCATE on both tables. `verify()` walks the chain.
* **SIEM forwarding**: new rows are posted, in order, to a webhook (plain JSON or Splunk HEC) so a copy lives
  outside the platform; the watermark is kept in `mi_audit_forward`.
* **Record search** (`records()`): one query layer behind the Governance screen for the audit log, sign-ins,
  incident decisions, agent tool calls and outbound API calls (filters, paging, CSV export, counts for a search).
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from mi import db

log = logging.getLogger("mi.governance")

CHAINED = {
    "mi_setting_audit": ("actor", "area", "item", "change", "impersonator"),
    "mi_signin": ("login", "display", "method", "result", "reason", "ip", "user_agent"),
}
LOCK_IDS = {"mi_setting_audit": 727101, "mi_signin": 727102}

SQL = """
CREATE TABLE IF NOT EXISTS mi_signin (
  id BIGSERIAL PRIMARY KEY,
  ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  login TEXT NOT NULL,
  display TEXT,
  method TEXT NOT NULL,              -- local | entra | entra-simulated | cli
  result TEXT NOT NULL,              -- success | failed | locked | signout | unlocked
  reason TEXT,
  ip TEXT,
  user_agent TEXT,
  prev_hash TEXT,
  hash TEXT
);
CREATE INDEX IF NOT EXISTS mi_signin_ts ON mi_signin (ts DESC);
CREATE INDEX IF NOT EXISTS mi_signin_login ON mi_signin (lower(login), ts DESC);
ALTER TABLE mi_setting_audit ADD COLUMN IF NOT EXISTS prev_hash TEXT;
ALTER TABLE mi_setting_audit ADD COLUMN IF NOT EXISTS hash TEXT;
CREATE INDEX IF NOT EXISTS mi_setting_audit_ts ON mi_setting_audit (ts DESC);
CREATE TABLE IF NOT EXISTS mi_audit_forward (
  tbl TEXT PRIMARY KEY,
  last_id BIGINT NOT NULL DEFAULT 0,
  last_ok TIMESTAMPTZ,
  last_error TEXT,
  last_error_at TIMESTAMPTZ
);
CREATE OR REPLACE FUNCTION mi_append_only() RETURNS trigger AS $$
BEGIN
  IF TG_OP = 'UPDATE' AND OLD.hash IS NULL THEN RETURN NEW; END IF;   -- one-time back-fill of rows from before the chain
  RAISE EXCEPTION 'the % table is append-only: % is not allowed', TG_TABLE_NAME, TG_OP;
END $$ LANGUAGE plpgsql;
"""


def _trigger_sql(table: str) -> str:
    return f"""
DROP TRIGGER IF EXISTS {table}_append_only ON {table};
CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION mi_append_only();
DROP TRIGGER IF EXISTS {table}_no_truncate ON {table};
CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON {table} FOR EACH STATEMENT EXECUTE FUNCTION mi_append_only();
"""


def init() -> None:
    db.q(SQL)
    for table in CHAINED:
        _backfill(table)
        db.q(_trigger_sql(table))


# ------------------------------------------------------------------ hash chain
def _ts(v: Any) -> str:
    if isinstance(v, str):
        v = datetime.fromisoformat(v)
    return v.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _digest(table: str, prev: str, ts: Any, row: dict) -> str:
    body = json.dumps([table, prev or "", _ts(ts)] + [row.get(c) if row.get(c) is not None else "" for c in CHAINED[table]],
                      ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode()).hexdigest()


def append(table: str, row: dict) -> dict:
    """Insert one row at the end of the chain (serialised per table with a transaction-scoped advisory lock)."""
    cols = CHAINED[table]
    with db.conn() as c:
        with c.transaction():
            c.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_IDS[table],))
            last = c.execute(f"SELECT hash FROM {table} ORDER BY id DESC LIMIT 1").fetchone()
            prev = (last or {}).get("hash") or ""
            ts = datetime.now(timezone.utc)
            h = _digest(table, prev, ts, row)
            out = c.execute(
                f"INSERT INTO {table} (ts, {', '.join(cols)}, prev_hash, hash) VALUES (%s, {', '.join(['%s'] * len(cols))}, %s, %s) "
                f"RETURNING *", (ts, *[row.get(k) for k in cols], prev, h)).fetchone()
    _kick()
    return out


def _backfill(table: str) -> None:
    """Rows written before the chain existed get their hashes once, in id order (init runs under the schema lock)."""
    rows = db.q(f"SELECT * FROM {table} WHERE hash IS NULL ORDER BY id")
    if not rows:
        return
    first = rows[0]["id"]
    before = db.q1(f"SELECT hash FROM {table} WHERE id < %s AND hash IS NOT NULL ORDER BY id DESC LIMIT 1", (first,))
    prev = (before or {}).get("hash") or ""
    for r in rows:
        h = _digest(table, prev, r["ts"], r)
        db.q(f"UPDATE {table} SET prev_hash=%s, hash=%s WHERE id=%s", (prev, h, r["id"]))
        prev = h
    log.info("hash chain: back-filled %d row(s) of %s", len(rows), table)


def verify(table: str) -> dict:
    """Walk the whole chain. Any edited, inserted or deleted row shows up as the first id whose hash or link breaks."""
    prev, n, bad = "", 0, None
    with db.conn() as c, c.transaction():
        cur = c.cursor(name=f"verify_{table}")          # server-side cursor: constant memory on big tables
        cur.itersize = 2000
        cur.execute(f"SELECT * FROM {table} ORDER BY id")
        for r in cur:
            n += 1
            if (r.get("prev_hash") or "") != prev:
                bad = {"id": r["id"], "problem": "link broken: a row before it was deleted, added or changed"}
                break
            if _digest(table, prev, r["ts"], r) != r.get("hash"):
                bad = {"id": r["id"], "problem": "content changed after it was written"}
                break
            prev = r["hash"]
    return {"table": table, "rows": n, "ok": bad is None, "first_bad": bad, "head": prev[:16],
            "checked_at": datetime.now(timezone.utc).isoformat()}


def verify_all() -> list[dict]:
    return [verify(t) for t in CHAINED]


# ------------------------------------------------------------------ sign-ins and lock-out
def client_ip(request) -> str:
    """The first X-Forwarded-For hop when the platform is behind a reverse proxy, else the socket peer."""
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return xff or (request.client.host if request.client else "")


def record_signin(login: str, method: str, result: str, request=None, display: str | None = None,
                  reason: str | None = None) -> None:
    try:
        append("mi_signin", {
            "login": (login or "?")[:120], "display": (display or "")[:120] or None, "method": method,
            "result": result, "reason": (reason or "")[:300] or None,
            "ip": client_ip(request)[:64] if request is not None else None,
            "user_agent": (request.headers.get("user-agent") or "")[:300] if request is not None else None})
    except Exception as exc:                                    # never block a sign-in on the trail
        log.warning("could not record the sign-in of %s: %s", login, exc)


def _lock_policy() -> tuple[int, int]:
    from mi import runtime
    return int(runtime.get("signin_lock_after") or 0), int(runtime.get("signin_lock_minutes") or 15)


def lock_state(login: str, table: str = "mi_signin") -> dict:
    """Locked when the last N attempts since the last success/unlock, all within the lock window, failed."""
    after, minutes = _lock_policy()
    if after <= 0 or not login:
        return {"locked": False, "failures": 0}
    since = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    last_good = db.q1(f"SELECT max(ts) AS t FROM {table} WHERE lower(login)=lower(%s) AND result IN ('success','unlocked')",
                      (login,))
    start = max(since, last_good["t"]) if last_good and last_good["t"] else since
    r = db.q1(f"SELECT count(*) AS n, max(ts) AS last FROM {table} WHERE lower(login)=lower(%s) AND result='failed' "
              "AND method='local' AND ts > %s", (login, start))
    n = int(r["n"] or 0)
    if n >= after:
        until = r["last"] + timedelta(minutes=minutes)
        return {"locked": True, "failures": n, "until": until.isoformat(),
                "minutes_left": max(1, int((until - datetime.now(timezone.utc)).total_seconds() // 60) + 1)}
    return {"locked": False, "failures": n}


def locked_accounts() -> list[dict]:
    after, minutes = _lock_policy()
    if after <= 0:
        return []
    since = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    names = db.q("SELECT DISTINCT lower(login) AS login FROM mi_signin WHERE result='failed' AND method='local' AND ts > %s",
                 (since,))
    out = []
    for n in names:
        st = lock_state(n["login"])
        if st["locked"]:
            out.append({"login": n["login"], **st})
    return out


def unlock(login: str, by: str) -> None:
    record_signin(login, "local", "unlocked", reason=f"unlocked by {by}")
    from mi import runtime
    runtime.audit(by, "user", login, "sign-in lock removed")


# ------------------------------------------------------------------ SIEM forwarding
_wake = threading.Event()
_started = {"v": False}


def _kick() -> None:
    _wake.set()


def _siem() -> dict:
    from mi import runtime
    return {"url": (runtime.get("audit_siem_url") or "").strip(), "token": runtime.get("audit_siem_token") or "",
            "format": runtime.get("audit_siem_format") or "json"}


def _event(table: str, r: dict) -> dict:
    kind = "audit" if table == "mi_setting_audit" else "signin"
    e = {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in r.items()}
    return {"source": "mi-platform", "kind": kind, **e}


def forward_once(batch: int = 200) -> dict:
    """Send rows after each table's watermark, oldest first. Stops at the first failure so order is kept."""
    cfg = _siem()
    if not cfg["url"]:
        return {"sent": 0, "configured": False}
    import httpx
    from mi import runtime
    sent = 0
    with db.conn() as lockc:                                   # one forwarder at a time across workers
        got = lockc.execute("SELECT pg_try_advisory_lock(727103) AS ok").fetchone()["ok"]
        if not got:
            return {"sent": 0, "configured": True, "busy": True}
        try:
            for table in CHAINED:
                db.q("INSERT INTO mi_audit_forward (tbl, last_id) VALUES (%s, 0) ON CONFLICT DO NOTHING", (table,))
                wm = db.q1("SELECT last_id FROM mi_audit_forward WHERE tbl=%s", (table,))["last_id"]
                rows = db.q(f"SELECT * FROM {table} WHERE id > %s ORDER BY id LIMIT %s", (wm, batch))
                if not rows:
                    continue
                events = [_event(table, r) for r in rows]
                if cfg["format"] == "splunk_hec":
                    body = "\n".join(json.dumps({"time": datetime.fromisoformat(e["ts"]).timestamp(), "sourcetype": f"mi:{e['kind']}",
                                                 "source": "mi-platform", "event": e}, default=str) for e in events)
                    headers = {"Authorization": f"Splunk {cfg['token']}"} if cfg["token"] else {}
                else:
                    body = json.dumps(events, default=str)
                    headers = {"Authorization": f"Bearer {cfg['token']}"} if cfg["token"] else {}
                try:
                    r = httpx.post(cfg["url"], content=body, headers={"Content-Type": "application/json", **headers},
                                   timeout=10, verify=runtime.verify())
                    if r.status_code >= 300:
                        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
                except Exception as exc:
                    db.q("UPDATE mi_audit_forward SET last_error=%s, last_error_at=now() WHERE tbl=%s", (str(exc)[:300], table))
                    return {"sent": sent, "configured": True, "error": str(exc)[:300]}
                db.q("UPDATE mi_audit_forward SET last_id=%s, last_ok=now(), last_error=NULL WHERE tbl=%s",
                     (rows[-1]["id"], table))
                sent += len(rows)
        finally:
            lockc.execute("SELECT pg_advisory_unlock(727103)")
    return {"sent": sent, "configured": True}


def forward_status() -> dict:
    cfg = _siem()
    rows = {r["tbl"]: r for r in db.q("SELECT * FROM mi_audit_forward")}
    out = {"configured": bool(cfg["url"]), "url": cfg["url"], "format": cfg["format"], "tables": []}
    for table in CHAINED:
        total = db.q1(f"SELECT coalesce(max(id),0) AS m FROM {table}")["m"]
        f = rows.get(table) or {}
        out["tables"].append({"table": table, "behind": max(0, total - (f.get("last_id") or 0)) if cfg["url"] else None,
                              "last_ok": f.get("last_ok"), "last_error": f.get("last_error"), "last_error_at": f.get("last_error_at")})
    return out


def start_forwarder() -> None:
    if _started["v"]:
        return
    _started["v"] = True

    def loop() -> None:
        while True:
            _wake.wait(15)
            _wake.clear()
            try:
                res = forward_once()
                if res.get("error"):
                    time.sleep(30)                             # back off; rows stay queued behind the watermark
            except Exception as exc:
                log.warning("SIEM forwarder: %s", exc)
                time.sleep(30)
    threading.Thread(target=loop, name="audit-forwarder", daemon=True).start()


# ------------------------------------------------------------------ record search (Governance screen)
def _approvals_sql() -> str:
    return ("SELECT id::text AS ref, coalesce(decided_at, created_at) AS ts, incident, tier, title, status, decided_by, "
            "decided_via, reason FROM mi_approval")


KINDS: dict[str, dict] = {
    "audit": {"label": "Audit log", "admin": True, "from": "mi_setting_audit",
              "cols": ["ts", "actor", "area", "item", "change", "impersonator"],
              "text": ["actor", "area", "item", "change", "coalesce(impersonator,'')"],
              "who": ["actor", "coalesce(impersonator,'')"],
              "filters": {"area": "area = %s"}, "facets": {"area": "area"}},
    "signins": {"label": "Sign-ins", "admin": True, "from": "mi_signin",
                "cols": ["ts", "login", "display", "method", "result", "reason", "ip", "user_agent"],
                "text": ["login", "coalesce(display,'')", "coalesce(reason,'')", "coalesce(ip,'')", "coalesce(user_agent,'')"],
                "who": ["login", "coalesce(display,'')"],
                "filters": {"result": "result = %s", "method": "method = %s"}, "facets": {"result": "result", "method": "method"}},
    "decisions": {"label": "Incident decisions", "admin": False, "from": f"({_approvals_sql()}) d",
                  "cols": ["ts", "incident", "tier", "title", "status", "decided_by", "decided_via", "reason", "ref"],
                  "text": ["incident", "title", "coalesce(decided_by,'')", "coalesce(reason,'')", "coalesce(decided_via,'')"],
                  "who": ["coalesce(decided_by,'')", "coalesce(decided_via,'')"], "incident": "incident",
                  "filters": {"status": "status = %s", "tier": "tier = %s::int"}, "facets": {"status": "status", "tier": "tier"}},
    "toolcalls": {"label": "Agent tool calls", "admin": False, "from": "mi_tool_call",
                  "cols": ["ts", "agent", "tool", "tier", "allowed", "reason", "latency_ms", "incident"],
                  "text": ["agent", "tool", "coalesce(reason,'')", "coalesce(incident,'')"], "who": ["agent"], "incident": "incident",
                  "filters": {"result": "allowed = (%s = 'allowed')", "agent": "agent = %s"},
                  "facets": {"agent": "agent", "result": "CASE WHEN allowed THEN 'allowed' ELSE 'denied' END"}},
    "apicalls": {"label": "Outbound API calls", "admin": False, "from": "mi_api_call",
                 "cols": ["ts", "connector", "method", "path", "status", "latency_ms", "emulated"],
                 "text": ["connector", "method", "path", "coalesce(status::text,'')"], "who": [],
                 "filters": {"connector": "connector = %s",
                             "status": "(CASE WHEN status IS NULL THEN 'error' ELSE (status/100)::text || 'xx' END) = %s"},
                 "facets": {"connector": "connector",
                            "status": "CASE WHEN status IS NULL THEN 'error' ELSE (status/100)::text || 'xx' END"}},
}


def allowed_kinds(is_admin: bool) -> list[str]:
    return [k for k, v in KINDS.items() if is_admin or not v["admin"]]


def _where(kind: str, f: dict) -> tuple[str, list]:
    spec, parts, args = KINDS[kind], [], []
    q = (f.get("q") or "").strip()
    if q:
        for term in q.split()[:8]:                             # every word must match somewhere in the row
            parts.append("(" + " OR ".join(f"{c} ILIKE %s" for c in spec["text"]) + ")")
            args += [f"%{term}%"] * len(spec["text"])
    if f.get("who") and spec["who"]:
        parts.append("(" + " OR ".join(f"{c} ILIKE %s" for c in spec["who"]) + ")")
        args += [f"%{f['who'].strip()}%"] * len(spec["who"])
    if f.get("incident") and spec.get("incident"):
        parts.append(f"{spec['incident']} ILIKE %s")
        args.append(f"%{f['incident'].strip()}%")
    if f.get("from"):
        parts.append("ts >= %s::timestamptz")
        args.append(f["from"])
    if f.get("to"):
        parts.append("ts < (%s::date + 1)::timestamptz" if len(str(f["to"])) == 10 else "ts <= %s::timestamptz")
        args.append(f["to"])
    for k, frag in spec["filters"].items():
        if f.get(k) not in (None, ""):
            parts.append(frag)
            args.append(f[k])
    return (" WHERE " + " AND ".join(parts)) if parts else "", args


def records(kind: str, f: dict, limit: int = 50, offset: int = 0) -> dict:
    spec = KINDS[kind]
    where, args = _where(kind, f)
    total = db.q1(f"SELECT count(*) AS n FROM {spec['from']}{where}", tuple(args))["n"]
    rows = db.q(f"SELECT {', '.join(spec['cols'])} FROM {spec['from']}{where} ORDER BY ts DESC LIMIT %s OFFSET %s",
                tuple(args + [max(1, min(limit, 500)), max(0, offset)]))
    return {"kind": kind, "label": spec["label"], "total": total, "rows": rows, "limit": limit, "offset": offset,
            "columns": spec["cols"], "filters": list(spec["filters"]), "has_incident": bool(spec.get("incident")),
            "has_who": bool(spec["who"])}


def facets(kind: str) -> dict:
    spec = KINDS[kind]
    out = {}
    for k, expr in spec["facets"].items():
        out[k] = [r["v"] for r in db.q(f"SELECT DISTINCT {expr} AS v FROM {spec['from']} WHERE {expr} IS NOT NULL "
                                       f"ORDER BY 1 LIMIT 100") if r["v"] not in (None, "")]
    return out


def counts(q: str, kinds: list[str], f: dict | None = None) -> dict:
    base = {k: v for k, v in (f or {}).items() if k in ("from", "to")}
    return {k: db.q1(f"SELECT count(*) AS n FROM {KINDS[k]['from']}{_where(k, {**base, 'q': q})[0]}",
                     tuple(_where(k, {**base, 'q': q})[1]))["n"] for k in kinds}


def export_csv(kind: str, f: dict, cap: int = 50000) -> str:
    spec = KINDS[kind]
    where, args = _where(kind, f)
    rows = db.q(f"SELECT {', '.join(spec['cols'])} FROM {spec['from']}{where} ORDER BY ts DESC LIMIT %s", tuple(args + [cap]))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(spec["cols"])
    for r in rows:
        w.writerow([_ts(r[c]) if c == "ts" and r[c] else ("" if r[c] is None else r[c]) for c in spec["cols"]])
    return buf.getvalue()
