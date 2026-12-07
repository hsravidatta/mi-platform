"""Who owns a major incident, and every change of hands.

    take       nobody owns it: anyone who may own MIs takes it
    handover   the owner delegates it to someone (immediate; the new owner is told)
    request    someone asks the owner for it; the owner allows or declines in the Cockpit
    takeover   no answer within the time limit (Admin → Access → Ownership): a MIM manager takes it, with a reason;
               admins may take over at any time, with a reason
    assign     a MIM manager gives it to someone; replacing an existing owner needs a reason
    release    the owner (or a MIM manager) leaves it unowned
    auto       the person declaring / resolving an unowned MI becomes its owner

Every change is a row in mi_owner_change (from, to, how, by, reason, request, impersonator), an `owner_changed`
event on the timeline and a work note on the ServiceNow incident.
"""
from __future__ import annotations

import json
import logging

from mi import access, db, events

log = logging.getLogger("mi.ownership")

SQL = """
CREATE TABLE IF NOT EXISTS mi_owner_request (
  id BIGSERIAL PRIMARY KEY,
  incident TEXT NOT NULL,
  requester TEXT NOT NULL,
  requester_name TEXT,
  owner TEXT,                              -- the owner when asked
  note TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',  -- pending | approved | declined | cancelled | taken_over | superseded
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  decided_at TIMESTAMPTZ,
  decided_by TEXT,
  answer TEXT
);
CREATE INDEX IF NOT EXISTS mi_owner_request_open ON mi_owner_request (incident) WHERE status='pending';
CREATE TABLE IF NOT EXISTS mi_owner_change (
  id BIGSERIAL PRIMARY KEY,
  incident TEXT NOT NULL,
  from_login TEXT, from_name TEXT,
  to_login TEXT, to_name TEXT,
  via TEXT NOT NULL,
  by_login TEXT, by_name TEXT,
  reason TEXT NOT NULL DEFAULT '',
  request_id BIGINT,
  impersonator TEXT,
  at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS mi_owner_change_incident ON mi_owner_change (incident, id);
"""
VIA_TEXT = {"take": "took ownership", "handover": "handed over", "request": "handed over on request",
            "takeover": "taken over", "assign": "assigned", "release": "released", "auto": "owns it automatically"}


class OwnershipError(Exception):
    def __init__(self, msg: str, code: int = 400):
        super().__init__(msg)
        self.code = code


def timeout_min() -> int:
    from mi import runtime
    try:
        return int(runtime.get("owner_request_timeout_min") or 10)
    except (TypeError, ValueError):
        return 10


def may_own(login: str) -> tuple[bool, str]:
    p = access._person(login=login)
    if not p or p.get("enabled") is False:
        return False, ""
    role = p.get("role", "")
    ok = access.can(role, "warroom_post") or access.can(role, "declare") or bool(p.get("admin"))
    return ok, p.get("name") or login


def _inc(number: str) -> dict:
    row = db.q1("SELECT number, owner, owner_name, stage, sys_id, mode FROM mi_incident WHERE number=%s", (number,))
    if not row:
        raise OwnershipError("no such incident", 404)
    return row


def _notify(login: str | None, payload: dict) -> None:
    if not login:
        return
    try:
        import redis

        from mi.config import settings
        redis.Redis.from_url(settings.redis_url).publish("mi:events", json.dumps({"event": "ownership", "to": login, **payload}))
    except Exception:
        pass


def change(number: str, to_login: str | None, via: str, by: dict, reason: str = "", request_id: int | None = None,
           only_if_unowned: bool = False) -> dict:
    """The one place an owner changes. Returns {owner, owner_name, from}."""
    inc = _inc(number)
    to_name = None
    if to_login:
        ok, to_name = may_own(to_login)
        if not ok:
            raise OwnershipError(f"{to_login} can't own MIs (unknown, disabled, or the role doesn't allow it)")
    if only_if_unowned:
        row = db.q1("UPDATE mi_incident SET owner=%s, owner_name=%s, owned_at=now() WHERE number=%s AND owner IS NULL "
                    "RETURNING number", (to_login, to_name, number))
        if not row:
            return {"owner": inc["owner"], "owner_name": inc["owner_name"], "unchanged": True}
    else:
        db.q("UPDATE mi_incident SET owner=%s, owner_name=%s, owned_at=CASE WHEN %s::text IS NULL THEN NULL ELSE now() END "
             "WHERE number=%s RETURNING number", (to_login, to_name, to_login, number))
    from mi import impersonation
    imp = impersonation.current.get(None)
    by_login, by_name = by.get("name"), by.get("display", by.get("name"))
    db.q("INSERT INTO mi_owner_change (incident, from_login, from_name, to_login, to_name, via, by_login, by_name, reason, "
         "request_id, impersonator) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
         (number, inc["owner"], inc["owner_name"], to_login, to_name, via, by_login, by_name, reason or "", request_id, imp))
    # anything still asked of the old owner is moot now
    db.q("UPDATE mi_owner_request SET status='superseded', decided_at=now(), decided_by=%s WHERE incident=%s "
         "AND status='pending' AND (%s::bigint IS NULL OR id<>%s) RETURNING id", (by_login, number, request_id, request_id))
    frm = inc["owner_name"] or inc["owner"]
    if to_login:
        summary = {"take": f"{to_name} took ownership",
                   "handover": f"{frm} handed this MI over to {to_name}",
                   "request": f"{frm} handed this MI over to {to_name} (on request)",
                   "takeover": f"{by_name} took over this MI from {frm or 'nobody'}",
                   "assign": f"{by_name} assigned this MI to {to_name}" + (f" (was {frm})" if frm else ""),
                   "auto": f"{to_name} owns this MI (automatically)"}.get(via, f"{to_name} owns this MI")
    else:
        summary = f"Ownership released by {by_name}" + (f" (was {frm})" if frm and frm != by_name else "")
    if reason:
        summary += f" — {reason}"
    events.emit(number, by_name or "system", "owner_changed", summary[:400], actor_type="human",
                payload={"from": inc["owner"], "to": to_login, "via": via, "reason": reason, "request": request_id})
    try:
        if inc["sys_id"]:
            from mi.clients.servicenow import ServiceNow
            ServiceNow().work_note("incident", inc["sys_id"], f"MI owner in the MI Cockpit: {to_name or 'none'} ({summary})")
    except Exception as exc:
        log.info("owner work note failed: %s", exc)
    for who in {to_login, inc["owner"]} - {by_login, None}:
        _notify(who, {"incident": number, "kind": "changed", "text": summary})
    return {"owner": to_login, "owner_name": to_name, "from": inc["owner"]}


# ------------------------------------------------------------------ requests
def _req(rid: int) -> dict:
    r = db.q1("SELECT * FROM mi_owner_request WHERE id=%s", (rid,))
    if not r:
        raise OwnershipError("no such request", 404)
    return r


def _out(r: dict) -> dict:
    o = {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in r.items()}
    if r.get("status") == "pending" and r.get("created_at"):
        import datetime as dt
        o["takeover_after"] = (r["created_at"] + dt.timedelta(minutes=timeout_min())).isoformat()
    return o


def request(number: str, u: dict, note: str) -> dict:
    inc = _inc(number)
    if not inc["owner"]:
        raise OwnershipError("nobody owns this MI: take it instead")
    if inc["owner"] == u["name"]:
        raise OwnershipError("you already own it")
    ok, _ = may_own(u["name"])
    if not ok:
        raise OwnershipError("your role can't own MIs", 403)
    if not (note or "").strip():
        raise OwnershipError("say why you need it (the owner sees this)")
    mine = db.q1("SELECT * FROM mi_owner_request WHERE incident=%s AND requester=%s AND status='pending'", (number, u["name"]))
    if mine:
        return _out(mine)
    r = db.q1("INSERT INTO mi_owner_request (incident, requester, requester_name, owner, note) VALUES (%s,%s,%s,%s,%s) "
              "RETURNING *", (number, u["name"], u.get("display", u["name"]), inc["owner"], note.strip()[:500]))
    events.emit(number, u.get("display", u["name"]), "owner_request",
                f"{u.get('display', u['name'])} asks {inc['owner_name'] or inc['owner']} for ownership — {note.strip()[:200]}",
                actor_type="human", payload={"request": r["id"]})
    _notify(inc["owner"], {"incident": number, "kind": "request", "id": r["id"], "text": note})
    return _out(r)


def decide(rid: int, u: dict, decision: str, answer: str = "") -> dict:
    r = _req(rid)
    if r["status"] != "pending":
        raise OwnershipError(f"already {r['status']}", 409)
    inc = _inc(r["incident"])
    if decision == "cancel":
        if r["requester"] != u["name"]:
            raise OwnershipError("only the person who asked can cancel", 403)
        db.q("UPDATE mi_owner_request SET status='cancelled', decided_at=now(), decided_by=%s WHERE id=%s RETURNING id",
             (u["name"], rid))
        return _out(_req(rid))
    if inc["owner"] != u["name"] and not access.is_admin(u):
        raise OwnershipError("only the current owner answers", 403)
    if decision == "approve":
        db.q("UPDATE mi_owner_request SET status='approved', decided_at=now(), decided_by=%s, answer=%s WHERE id=%s RETURNING id",
             (u["name"], answer, rid))
        change(r["incident"], r["requester"], "request", u, r["note"], request_id=rid)
    elif decision == "decline":
        db.q("UPDATE mi_owner_request SET status='declined', decided_at=now(), decided_by=%s, answer=%s WHERE id=%s RETURNING id",
             (u["name"], answer, rid))
        events.emit(r["incident"], u.get("display", u["name"]), "owner_request",
                    f"{u.get('display', u['name'])} declined {r['requester_name']}'s ownership request" + (f" — {answer}" if answer else ""),
                    actor_type="human", payload={"request": rid})
        _notify(r["requester"], {"incident": r["incident"], "kind": "declined", "id": rid, "text": answer})
    else:
        raise OwnershipError("decision: approve, decline or cancel")
    return _out(_req(rid))


def takeover(number: str, u: dict, reason: str) -> dict:
    """A MIM manager whose request went unanswered past the time limit, or an admin at any time."""
    inc = _inc(number)
    if not (reason or "").strip():
        raise OwnershipError("a reason is required to take over")
    if inc["owner"] == u["name"]:
        raise OwnershipError("you already own it")
    admin = access.is_admin(u)
    lead = access.can(u["role"], "declare") or admin
    if not lead:
        raise OwnershipError("only MIM managers (after an unanswered request) and admins can take over", 403)
    r = db.q1("SELECT * FROM mi_owner_request WHERE incident=%s AND requester=%s AND status='pending' "
              "AND created_at < now() - make_interval(mins => %s) ORDER BY id LIMIT 1", (number, u["name"], timeout_min()))
    if not admin and not r:
        raise OwnershipError(f"ask the owner first; you can take over if they don't answer within {timeout_min()} min", 403)
    if r:
        db.q("UPDATE mi_owner_request SET status='taken_over', decided_at=now(), decided_by=%s WHERE id=%s RETURNING id",
             (u["name"], r["id"]))
    return change(number, u["name"], "takeover", u, reason.strip(), request_id=r["id"] if r else None)


def handover(number: str, u: dict, to: str, note: str) -> dict:
    inc = _inc(number)
    if inc["owner"] != u["name"] and not access.is_admin(u):
        raise OwnershipError("only the owner hands an MI over (MIM managers can reassign)", 403)
    if to == inc["owner"]:
        raise OwnershipError("they already own it")
    return change(number, to, "handover", u, (note or "").strip())


# ------------------------------------------------------------------ reads
def open_for(number: str) -> list[dict]:
    return [_out(r) for r in db.q("SELECT * FROM mi_owner_request WHERE incident=%s AND status='pending' ORDER BY id", (number,))]


def inbox(login: str) -> dict:
    incoming = db.q("SELECT r.* FROM mi_owner_request r JOIN mi_incident i ON i.number=r.incident "
                    "WHERE r.status='pending' AND i.owner=%s ORDER BY r.id", (login,))
    outgoing = db.q("SELECT * FROM mi_owner_request WHERE requester=%s AND (status='pending' OR decided_at > now() - interval '1 hour') "
                    "ORDER BY id DESC LIMIT 20", (login,))
    return {"incoming": [_out(r) for r in incoming], "outgoing": [_out(r) for r in outgoing], "timeout_min": timeout_min()}


def history(number: str | None = None, limit: int = 300) -> list[dict]:
    rows = db.q("SELECT * FROM mi_owner_change " + ("WHERE incident=%s " if number else "") + "ORDER BY id DESC LIMIT %s",
                ((number, limit) if number else (limit,)))
    return [{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in r.items()} for r in rows]
