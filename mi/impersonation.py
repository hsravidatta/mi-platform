"""Impersonation ("act as another user"), regulated, for demos of several personas and for support.

Admin → Access → Impersonation decides:
  * on/off (off by default);
  * who may impersonate: admins, optionally narrowed to a list;
  * whom: non-admins (default), demo/local accounts only, or anyone;
  * consent: the person must accept (default), is only notified, or none — and each person can pre-consent in their
    profile ("admins may act as me");
  * maximum duration (30 min default) and whether decisions (approve, declare, resolve) are allowed while acting.

Every session is a row in mi_impersonation (who, as whom, why, consent, start, end). While it lasts, everything the
session does is recorded under the impersonated person AND carries the impersonator: mi_event.impersonator,
mi_setting_audit.impersonator, approvals (decided_via), war-room messages — so the trail always shows "X (as Y)".
Microsoft 365 / e-mail actions are refused while acting as someone else (they would use that person's mailbox).
"""
from __future__ import annotations

import contextvars
import datetime as dt
from typing import Any

from mi import db

SQL = """
CREATE TABLE IF NOT EXISTS mi_impersonation (
  id BIGSERIAL PRIMARY KEY,
  requester TEXT NOT NULL,
  requester_display TEXT NOT NULL DEFAULT '',
  target TEXT NOT NULL,
  target_display TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL,
  consent_mode TEXT NOT NULL,
  status TEXT NOT NULL,                 -- pending | approved | denied | active | ended | expired | cancelled
  requested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  decided_at TIMESTAMPTZ,
  started_at TIMESTAMPTZ,
  ends_at TIMESTAMPTZ,
  ended_at TIMESTAMPTZ,
  ended_how TEXT,
  ip TEXT, user_agent TEXT
);
CREATE INDEX IF NOT EXISTS mi_impersonation_target ON mi_impersonation (target, status);
ALTER TABLE mi_event ADD COLUMN IF NOT EXISTS impersonator TEXT;
ALTER TABLE mi_setting_audit ADD COLUMN IF NOT EXISTS impersonator TEXT;
ALTER TABLE mi_approval ADD COLUMN IF NOT EXISTS decided_via TEXT;
ALTER TABLE mi_warroom_msg ADD COLUMN IF NOT EXISTS impersonator TEXT;
ALTER TABLE mi_user ADD COLUMN IF NOT EXISTS allow_impersonation BOOLEAN NOT NULL DEFAULT false;
"""

# who is really acting in this request (set by need_user; read by events.emit and runtime.audit)
current: contextvars.ContextVar[str | None] = contextvars.ContextVar("mi_impersonator", default=None)


def cfg() -> dict:
    from mi import runtime

    def g(k: str, d: Any) -> Any:
        v = runtime.get(k)
        return d if v in (None, "") else v
    return {"enabled": bool(g("imp_enabled", False)),
            "impersonators": [x.strip() for x in str(g("imp_impersonators", "")).split(",") if x.strip()],
            "targets": g("imp_targets", "non_admins"), "consent": g("imp_consent", "consent"),
            "minutes": int(g("imp_max_minutes", 30)), "decisions": bool(g("imp_allow_decisions", False))}


def may_impersonate(u: dict) -> bool:
    c = cfg()
    if not c["enabled"] or u.get("impersonator"):
        return False
    from mi import access
    if not access.is_admin(u):
        return False
    return not c["impersonators"] or u["name"] in c["impersonators"]


def targets(u: dict) -> list[dict]:
    """People this admin may act as."""
    c = cfg()
    rows = db.q("SELECT login, name, team, role, admin, upn, allow_impersonation, password_hash IS NOT NULL AS local "
                "FROM mi_user WHERE enabled AND login<>%s ORDER BY name", (u["name"],))
    from mi import access
    out = []
    for r in rows:
        if c["targets"] == "non_admins" and r["admin"]:
            continue
        if c["targets"] == "demo_users" and (r["admin"] or not (r["local"] or str(r.get("upn") or "").endswith(".example"))):
            continue
        out.append({"login": r["login"], "name": r["name"], "team": r["team"], "role": r["role"],
                    "role_label": access.roles().get(r["role"], {}).get("label", r["role"]),
                    "preconsented": bool(r["allow_impersonation"])})
    return out


def request(u: dict, target: str, reason: str, ip: str = "", ua: str = "") -> dict:
    c = cfg()
    if not may_impersonate(u):
        raise PermissionError("impersonation is off, or you are not allowed to impersonate")
    t = next((x for x in targets(u) if x["login"] == target), None)
    if not t:
        raise PermissionError("you can't act as this person (Admin → Access → Impersonation decides whom)")
    if len(reason.strip()) < 5:
        raise ValueError("give a reason (it is kept in the audit trail)")
    mode = "none" if c["consent"] == "consent" and t["preconsented"] else c["consent"]
    db.q("UPDATE mi_impersonation SET status='cancelled', ended_at=now(), ended_how='superseded' "
         "WHERE requester=%s AND status IN ('pending','approved')", (u["name"],))
    row = db.q1("INSERT INTO mi_impersonation (requester, requester_display, target, target_display, reason, consent_mode, "
                "status, ip, user_agent, decided_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
                (u["name"], u.get("display", u["name"]), target, t["name"], reason.strip()[:300], mode,
                 "pending" if mode == "consent" else "approved", ip, ua[:200], None if mode == "consent" else dt.datetime.now(dt.timezone.utc)))
    from mi import runtime
    runtime.audit(u["name"], "impersonation", target, f"requested ({mode}): {reason.strip()[:200]}")
    if mode in ("consent", "notify"):
        _notify(row)
    return _pub(row)


def _notify(row: dict) -> None:
    """Tell the person in the Cockpit (and by e-mail when e-mail is set up)."""
    try:
        import json

        import redis

        from mi.config import settings
        redis.Redis.from_url(settings.redis_url).publish("mi:events", json.dumps(
            {"event": "impersonation", "target": row["target"], "id": row["id"], "requester": row["requester_display"],
             "mode": row["consent_mode"], "reason": row["reason"]}))
    except Exception:
        pass
    try:
        from mi import mailer
        p = db.q1("SELECT upn FROM mi_user WHERE login=%s", (row["target"],))
        if p and p.get("upn"):
            ask = row["consent_mode"] == "consent"
            mailer.send(kind="impersonation", incident=None, sender_login="mi-cockpit", sender_name="MI Cockpit",
                        sender_upn=None, to=[p["upn"]],
                        subject=f"{row['requester_display']} {'asks to act' if ask else 'is acting'} as you in the MI Cockpit",
                        html=(f"<p>{row['requester_display']} {'asks to act' if ask else 'is acting'} as you in the MI "
                              f"Cockpit.</p><p>Reason: {row['reason']}</p>"
                              + ("<p>Open the MI Cockpit to allow or deny.</p>" if ask else
                                 "<p>Everything done is recorded as done by them on your behalf.</p>")),
                        text=f"{row['requester_display']} {'asks to act' if ask else 'is acting'} as you. Reason: {row['reason']}")
    except Exception:
        pass


def _pub(row: dict) -> dict:
    return {k: (v.isoformat() if isinstance(v, dt.datetime) else v) for k, v in row.items() if k not in ("ip", "user_agent")}


def inbox(login: str) -> list[dict]:
    rows = db.q("SELECT * FROM mi_impersonation WHERE target=%s AND status='pending' AND requested_at > now() - interval '10 minutes'",
                (login,))
    return [_pub(r) for r in rows]


def decide(login: str, rid: int, allow: bool) -> dict:
    row = db.q1("UPDATE mi_impersonation SET status=%s, decided_at=now() WHERE id=%s AND target=%s AND status='pending' "
                "RETURNING *", ("approved" if allow else "denied", rid, login))
    if not row:
        raise ValueError("this request is no longer pending")
    from mi import runtime
    runtime.audit(login, "impersonation", row["requester"], f"{'allowed' if allow else 'denied'} acting as them (request {rid})")
    return _pub(row)


def status(u: dict, rid: int) -> dict:
    row = db.q1("SELECT * FROM mi_impersonation WHERE id=%s AND requester=%s", (rid, u["name"]))
    if row and row["status"] == "pending" and row["requested_at"] < dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=10):
        row = db.q1("UPDATE mi_impersonation SET status='expired', ended_at=now(), ended_how='no answer' WHERE id=%s RETURNING *", (rid,))
    return _pub(row) if row else {}


def start(u: dict, rid: int) -> tuple[dict, dict]:
    """Returns (the impersonated identity for the session, the record). The caller swaps the session."""
    from mi import access
    row = db.q1("SELECT * FROM mi_impersonation WHERE id=%s AND requester=%s AND status='approved'", (rid, u["name"]))
    if not row:
        raise PermissionError("not approved (or already used)")
    if not may_impersonate(u):
        raise PermissionError("impersonation is off, or you are not allowed")
    p = access._person(login=row["target"])
    if not p:
        raise PermissionError("that person no longer exists")
    ends = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=cfg()["minutes"])
    row = db.q1("UPDATE mi_impersonation SET status='active', started_at=now(), ends_at=%s WHERE id=%s RETURNING *", (ends, rid))
    ident = access._identity(p, row["target"], p.get("role") or access.FALLBACK_ROLE, "impersonation", upn=p.get("upn"))
    ident["impersonator"] = {"name": u["name"], "display": u.get("display", u["name"]), "id": rid,
                             "ends_at": ends.isoformat(), "reason": row["reason"], "original": u}
    from mi import runtime
    runtime.audit(u["name"], "impersonation", row["target"], f"started acting as {row['target_display']} (request {rid}, "
                  f"until {ends:%H:%M} UTC)")
    return ident, _pub(row)


def stop(ident: dict, how: str = "stopped") -> dict | None:
    imp = ident.get("impersonator") or {}
    if not imp:
        return None
    db.q("UPDATE mi_impersonation SET status=%s, ended_at=now(), ended_how=%s WHERE id=%s AND status='active' RETURNING 1",
         ("expired" if how == "expired" else "ended", how, imp.get("id")))
    from mi import runtime
    runtime.audit(imp["name"], "impersonation", ident["name"], f"{how} acting as {ident.get('display')} (request {imp.get('id')})")
    return imp.get("original")


def expired(ident: dict) -> bool:
    imp = ident.get("impersonator") or {}
    try:
        return bool(imp) and dt.datetime.fromisoformat(imp["ends_at"]) < dt.datetime.now(dt.timezone.utc)
    except Exception:
        return True


def log(limit: int = 200) -> list[dict]:
    db.q("UPDATE mi_impersonation SET status='expired', ended_at=ends_at, ended_how='time limit' "
         "WHERE status='active' AND ends_at < now() RETURNING 1")
    return [_pub(r) for r in db.q("SELECT * FROM mi_impersonation ORDER BY id DESC LIMIT %s", (limit,))]
