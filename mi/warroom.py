"""Major Incident war room: one per declared MI. SMEs post from the MI Cockpit (or Teams via the outgoing webhook);
the Scribe agent tags each message; the Commander mirrors key events into the room so everyone shares one picture.
Captured messages feed the Summary agent (comms) and the RCA agent (report)."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import redis
import yaml

from mi import db, events
from mi.agents import scribe
from mi.config import settings

ROSTER = Path(os.environ.get("KNOWLEDGE_DIR", Path(__file__).resolve().parent.parent / "knowledge")) / "oncall" / "roster.yaml"
CAPTURE = {"decision", "action", "customer_impact", "hypothesis"}


def _pub(msg: dict) -> None:
    try:
        redis.Redis.from_url(settings.redis_url).publish(events.CHANNEL, json.dumps({"type": "warroom", **msg}, default=str))
    except redis.RedisError:
        pass


def roster(lobs: list[str], extra: list[str] | None = None) -> list[dict]:
    r = yaml.safe_load(ROSTER.read_text())
    people = list(r.get("always", []))
    for lob in list(lobs) + list(extra or []):
        people += r.get("lob", {}).get(lob, [])
    seen, out = set(), []
    for p in people:
        if p["name"] not in seen:
            seen.add(p["name"])
            out.append(p)
    return out


def invite_team(incident: str, team: str) -> int:
    """Invite the on-call people whose team matches (e.g. 'Network' → Network-Ops) to the war room."""
    r = yaml.safe_load(ROSTER.read_text())
    key = team.lower().split()[0] if team else ""
    people = [p for grp in r.get("lob", {}).values() for p in grp if key and key in p["team"].lower()]
    n = 0
    for p in people:
        row = db.q1("INSERT INTO mi_warroom_member (incident, name, team, role) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING "
                    "RETURNING name", (incident, p["name"], p["team"], p["role"]))
        n += 1 if row else 0
    return n


def is_open(incident: str) -> bool:
    return bool(db.q1("SELECT 1 AS x FROM mi_warroom_member WHERE incident=%s LIMIT 1", (incident,)))


def open_room(incident: str, lobs: list[str], extra: list[str] | None = None) -> list[dict]:
    people = roster(lobs, extra)
    for p in people:
        db.q("INSERT INTO mi_warroom_member (incident, name, team, role) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
             (incident, p["name"], p["team"], p["role"]))
    events.emit(incident, "mi-commander", "warroom_opened",
                f"War room opened: {len(people)} people invited ({', '.join(sorted({p['team'] for p in people}))})",
                payload={"invited": people})
    post(incident, "MI Commander", "agent",
         f"War room for {incident} is open. Post what you see, what you're doing and what you decide here: I capture it "
         "for the RCA and the exec updates. Ask me anything with @mi (status, cause, approvals, next, summary, who).",
         team="AI agent", classify_it=False)
    return people


def join(incident: str, name: str, team: str | None = None, role: str | None = None) -> None:
    row = db.q1("SELECT status FROM mi_warroom_member WHERE incident=%s AND name=%s", (incident, name))
    if row and row["status"] == "joined":
        return
    db.q("INSERT INTO mi_warroom_member (incident, name, team, role, status, joined_at) VALUES (%s,%s,%s,%s,'joined',now()) "
         "ON CONFLICT (incident, name) DO UPDATE SET status='joined', joined_at=now()", (incident, name, team, role))
    m = db.q1("SELECT * FROM mi_warroom_member WHERE incident=%s AND name=%s", (incident, name))
    events.emit(incident, name, "warroom_joined", f"{name} ({m.get('team') or 'guest'}) joined the war room", actor_type="human")
    _pub({"incident": incident, "event": "member", "member": m})


def post(incident: str, author: str, source: str, text: str, team: str | None = None,
         classify_it: bool = True) -> dict:
    tags = scribe.classify(text, incident) if classify_it and source != "agent" else []
    imp = None
    if source == "cockpit":
        from mi import impersonation
        imp = impersonation.current.get()
    row = db.q1("INSERT INTO mi_warroom_msg (incident, author, team, source, text, tags, impersonator) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING *", (incident, author, team, source, text, db.j(tags), imp))
    _pub({"incident": incident, "event": "message", "message": row})
    if source in ("cockpit", "agent"):            # Teams users see what is said in the Cockpit war room
        from mi import m365
        m365.mirror_text(incident, author + (" (MI Cockpit)" if source == "cockpit" else ""), text, team or "")
    if source != "agent":
        if author not in ("MI Commander",):
            join(incident, author, team)
        captured = [t for t in tags if t in CAPTURE]
        if captured:
            events.emit(incident, scribe.AGENT, "warroom_capture",
                        f"Captured {', '.join(t.replace('_', ' ') for t in captured)} from {author}: {text[:160]}",
                        payload={"msg_id": row["id"], "tags": tags, "author": author, "team": team})
        _mentions(incident, row)
        from mi import change_links                # "CHG0012345 covers the restart": linked to the MI, read only
        change_links.scan_text(incident, text, "warroom", f"war room ({author})", author)
        proposed = []
        try:                                       # War-room Action agent: proposals for the MI owner
            from mi.agents import actions
            proposed = actions.on_message(incident, row) or []
            if not proposed:
                from mi.agents.actions import classify
                proposed = classify(text)          # refreshed an open proposal: still an instruction, not a question
        except Exception as exc:
            import logging
            logging.getLogger("mi.warroom").warning("action agent failed: %s", exc)
        m = re.search(r"@(mi|agent|commander)\b[:,]?\s*(.*)", text, re.I)
        if m and not proposed:                     # "@mi close this incident" is handled as an action, above
            post(incident, "MI Commander", "agent", scribe.answer(incident, m.group(2) or "status"), team="AI agent",
                 classify_it=False)
    return row


def _mentions(incident: str, row: dict) -> None:
    """@login in a message: the person gets a notification at once (pushed, not polled)."""
    handles = {h.lower().rstrip(".") for h in re.findall(r"(?:^|[\s(])@([A-Za-z0-9._-]+)", row.get("text") or "")} - {"mi", "agent", "commander"}
    if not handles:
        return
    from mi import notify
    for u in db.q("SELECT login, name FROM mi_user WHERE enabled AND lower(login) = ANY(%s)", (list(handles),)):
        if u["name"] != row.get("author"):
            notify.push(u["login"], "mention", {"incident": incident, "author": row.get("author"), "text": (row.get("text") or "")[:300],
                                                "msg_id": row.get("id")})


def messages(incident: str, after: int = 0) -> list[dict]:
    return db.q("SELECT * FROM mi_warroom_msg WHERE incident=%s AND id>%s ORDER BY id", (incident, after))


def latest(incident: str, limit: int = 150, before: int | None = None) -> list[dict]:
    """The newest `limit` messages (older than `before`), oldest first: a busy war room never loads whole."""
    rows = db.q("SELECT * FROM mi_warroom_msg WHERE incident=%s AND (%s::bigint IS NULL OR id < %s::bigint) "
                "ORDER BY id DESC LIMIT %s", (incident, before, before, limit))
    return rows[::-1]


def count(incident: str) -> int:
    return (db.q1("SELECT count(*) AS n FROM mi_warroom_msg WHERE incident=%s", (incident,)) or {"n": 0})["n"]


def members(incident: str) -> list[dict]:
    return db.q("SELECT * FROM mi_warroom_member WHERE incident=%s ORDER BY status DESC, team, name", (incident,))


def captured(incident: str) -> list[dict]:
    return db.q("SELECT id, ts, author, team, text, tags FROM mi_warroom_msg WHERE incident=%s AND source<>'agent' "
                "AND tags ?| array['decision','action','customer_impact','hypothesis'] ORDER BY id", (incident,))
