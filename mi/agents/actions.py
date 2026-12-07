"""War-room Action agent: reads every human war-room message (MI Cockpit and Teams) for things that should move the
MI forward, and turns them into a proposal for the MI owner — it never closes or changes anything on its own,
except the low-risk "fix applied → Monitoring" step when an admin allows it.

  "service restarted, users confirm OK, ticket can be closed"  → propose Mark resolved (note prefilled)
  "restarted the app pool" / "rolled back CHG…" / "failover done" → propose Monitoring (or do it, if allowed)
  "please restart payroll-app on app-prd-07" / "can we roll back"  → propose a remediation action (approval-gated)
  "send an update to leadership" / "update the execs"               → propose a Comms update (owner approves the draft)
  "we need a DBA" / "page the network team"                          → propose inviting that team (on-call roster)

Rules first (predictable, explainable); the model (`fast`) only re-checks borderline messages when LLM mode is live.
Each proposal is a row in mi_suggestion; the agent acknowledges in the war room so people know it was understood.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from mi import db, events, runtime

log = logging.getLogger("mi.actions")
AGENT = "agent-warroom-action"
NAME = "War-room Action agent"

SQL = """
CREATE TABLE IF NOT EXISTS mi_suggestion (
  id BIGSERIAL PRIMARY KEY,
  ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  incident TEXT NOT NULL,
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  author TEXT NOT NULL DEFAULT '',
  msg_id BIGINT,
  payload JSONB NOT NULL DEFAULT '{}'::jsonb,
  status TEXT NOT NULL DEFAULT 'open',
  decided_by TEXT,
  decided_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS mi_suggestion_open ON mi_suggestion (incident, status);
"""

NEG = re.compile(r"\b(not|n't|no longer|still not|isn't|aren't|hasn't|haven't|don't|cannot|can't|unable|failed to|"
                 r"didn't|before we|should we|shall we|if we|once we|after we|\?)", re.I)
RESOLVE = re.compile(r"\b(ticket|incident|mi|it|this)\b.{0,25}\b(can|could|may|shall|should)\s+be\s+(closed|resolved)\b|"
                     r"\b(close|resolve|closing|resolving)\s+(the\s+|this\s+|our\s+)?(ticket|incident|mi|major\s+incident|issue)\b|"
                     r"\bmark\s+(it|this|the\s+(ticket|incident|mi))\s+(as\s+)?(resolved|closed)\b|"
                     r"\b(it|this|issue|problem|incident|ticket|mi|outage)\s+(is|has\s+been|was|got|is\s+now)\s+(now\s+)?(resolved|fixed|closed)\b|"
                     r"\bresolved\s+(with|by|via|after|through)\b|"
                     r"\bservice\s+(is\s+)?(restored|back|recovered|up)\b|\b(users?|business)\s+confirm(ed|s)?\b|"
                     r"\ball\s+(good|green|clear)\b|\bworking\s+(fine|normally|again)\b", re.I)
FIXED = re.compile(r"\b(restarted|bounced|rebooted|recycled|rolled\s*back|reverted|failed\s*over|cleared|purged|"
                   r"released|killed|redeployed|patched|scaled\s*(up|out)|fix(ed)?\s+(applied|deployed)|"
                   r"applied\s+the\s+fix|re-?enabled|disabled\s+the\s+rule)\b", re.I)
ASK = re.compile(r"\b(please|pls|can\s+(someone|we|you)|could\s+(someone|we|you)|need\s+to|let'?s|we\s+should|"
                 r"go\s+ahead\s+(and|with)|request(ing)?)\b.{0,40}\b(restart|bounce|reboot|recycle|roll\s*back|"
                 r"revert|fail\s*over|clear|purge|release|kill|redeploy|scale)\b", re.I)
COMMS = re.compile(r"\b(send|post|share|give)\b.{0,30}\b(update|status|comms|communication)\b|\b(update|inform|notify|"
                   r"brief)\s+(the\s+)?(execs?|executives?|leadership|management|stakeholders|business)\b", re.I)
PAGE = re.compile(r"\b(need|get|page|call|bring\s+in|involve|loop\s+in|engage)\b.{0,20}\b(a\s+|the\s+)?"
                  r"(dba|database|network|security|sap\s*basis|basis|storage|vendor|microsoft|salesforce|cloud|"
                  r"windows|linux|integration|cpi)\b", re.I)
TEAMS_FOR = {"dba": "Database", "database": "Database", "network": "Network", "security": "Security",
             "sap basis": "SAP Basis", "basis": "SAP Basis", "storage": "Storage", "cloud": "Cloud platform",
             "windows": "Windows", "linux": "Linux", "integration": "Integration (CPI)", "cpi": "Integration (CPI)",
             "salesforce": "Salesforce", "vendor": "Vendor", "microsoft": "Vendor"}


def _cfg(key: str, default: Any) -> Any:
    try:
        v = runtime.get(key)
        return default if v is None else v
    except Exception:
        return default


def classify(text: str) -> list[dict]:
    """What the message asks for, most decisive first. Each: kind, title, detail, payload. Pure function."""
    t = " ".join(text.split())
    out: list[dict] = []
    neg = bool(NEG.search(t))
    if RESOLVE.search(t) and not neg:
        out.append({"kind": "resolve", "title": "Mark the MI resolved?",
                    "detail": "The war room says the service is restored / the ticket can be closed.",
                    "payload": {"note": re.sub(r"^(@(mi|agent|commander)\b[:,]?\s*)?((pls|please|kindly)\s+)?", "", t, flags=re.I)[:400]}})
    if FIXED.search(t) and not neg and not ASK.search(t):
        out.append({"kind": "monitoring", "title": "Fix applied: move to Monitoring?",
                    "detail": "A fix was reported as done; watch recovery before resolving.",
                    "payload": {"action": FIXED.search(t).group(0)}})
    m = ASK.search(t)
    if m:
        out.append({"kind": "action", "title": f"Requested action: {m.group(m.lastindex)}",
                    "detail": "Someone asked for a remediation action. It needs an approval of the right tier before "
                              "anything runs.", "payload": {"verb": m.group(m.lastindex), "text": t[:300]}})
    if COMMS.search(t):
        out.append({"kind": "comms", "title": "Prepare an update now?",
                    "detail": "Someone asked for a status update; the Comms agent drafts it for the owner to approve.",
                    "payload": {}})
    if any(o["kind"] == "resolve" for o in out):          # resolving covers "fix applied"
        out = [o for o in out if o["kind"] != "monitoring"]
    p = PAGE.search(t)
    if p and not neg:
        key = re.sub(r"\s+", " ", p.group(p.lastindex).lower())
        team = TEAMS_FOR.get(key, key.title())
        out.append({"kind": "invite", "title": f"Bring in {team}?", "detail": f"Invite the {team} on-call to the war room.",
                    "payload": {"team": team}})
    return out


def on_message(incident: str, msg: dict) -> list[dict]:
    """Called for every human war-room message. Creates proposals (deduplicated) and acknowledges once."""
    if not _cfg("warroom_action_enabled", True):
        return []
    inc = db.q1("SELECT stage, owner, owner_name FROM mi_incident WHERE number=%s", (incident,)) or {}
    if inc.get("stage") in ("RESOLVED", "REJECTED", None):
        return []
    made = []
    for s in classify(msg.get("text") or ""):
        old = db.q1("SELECT * FROM mi_suggestion WHERE incident=%s AND kind=%s AND status='open'", (incident, s["kind"]))
        if old:                                        # one open proposal per kind: it now carries the newest message
            row = db.q1("UPDATE mi_suggestion SET detail=%s, author=%s, msg_id=%s, payload=%s, ts=now() WHERE id=%s RETURNING *",
                        (s["detail"], msg.get("author", ""), msg.get("id"), db.j(s["payload"]), old["id"]))
            _push(incident, inc, row, msg)
            continue
        if s["kind"] == "monitoring" and inc.get("stage") == "MONITORING":
            continue
        row = db.q1("INSERT INTO mi_suggestion (incident, kind, title, detail, author, msg_id, payload) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING *",
                    (incident, s["kind"], s["title"], s["detail"], msg.get("author", ""), msg.get("id"), db.j(s["payload"])))
        if s["kind"] == "monitoring" and _cfg("warroom_action_auto_monitoring", False):
            _apply(row, "auto", {})
            continue
        made.append(row)
        _push(incident, inc, row, msg)
        events.emit(incident, AGENT, "suggestion", f"{s['title']} — from {msg.get('author')}: {(msg.get('text') or '')[:140]}",
                    payload={"id": row["id"], "kind": s["kind"]})
    if made and _cfg("warroom_action_ack", True):
        from mi import warroom
        who = inc.get("owner_name") or "the MIM manager"
        what = "; ".join(m["title"].rstrip("?") for m in made)
        warroom.post(incident, NAME, "agent", f"Noted from {msg.get('author')}: {what}. {who} can confirm in the MI "
                     "Cockpit (nothing happens until then).", team="AI agent", classify_it=False)
    return made


def _push(incident: str, inc: dict, row: dict, msg: dict) -> None:
    """The owner (or, with no owner, every MIM manager) gets the proposal as a popup, at once."""
    from mi import notify
    data = {"incident": incident, "sid": row["id"], "proposal": row["kind"], "title": row["title"],
            "author": msg.get("author", ""), "text": (msg.get("text") or "")[:400],
            "note": (row.get("payload") or {}).get("note", "") if isinstance(row.get("payload"), dict) else ""}
    if inc.get("owner"):
        notify.push(inc["owner"], "proposal", data)
    else:
        notify.push(None, "proposal", data, cap="resolve")


def open_for(incident: str) -> list[dict]:
    rows = db.q("SELECT * FROM mi_suggestion WHERE incident=%s AND status='open' ORDER BY id", (incident,))
    for r in rows:
        r["ts"] = r["ts"].isoformat()
    return rows


def decide(sid: int, decision: str, by: str, extra: dict | None = None) -> dict:
    row = db.q1("SELECT * FROM mi_suggestion WHERE id=%s", (sid,))
    if not row or row["status"] != "open":
        raise ValueError("this proposal was already handled")
    if decision == "dismiss":
        db.q("UPDATE mi_suggestion SET status='dismissed', decided_by=%s, decided_at=now() WHERE id=%s RETURNING 1", (by, sid))
        events.emit(row["incident"], by, "suggestion_dismissed", f"{by} dismissed: {row['title']}", actor_type="human")
        return {"ok": True, "status": "dismissed"}
    return _apply(row, by, extra or {})


def _apply(row: dict, by: str, extra: dict) -> dict:
    """Do what was accepted. Resolve is done by the caller (the Mark resolved flow), the rest here."""
    n, kind = row["incident"], row["kind"]
    res: dict[str, Any] = {"ok": True, "kind": kind}
    if kind == "monitoring":
        db.q("UPDATE mi_incident SET stage='MONITORING' WHERE number=%s AND stage NOT IN ('RESOLVED','REJECTED') RETURNING 1", (n,))
        events.emit(n, AGENT if by == "auto" else by, "state_change",
                    f"Stage → MONITORING: fix reported in the war room ({row['payload'].get('action', 'fix applied')})"
                    + ("" if by == "auto" else f", confirmed by {by}"), actor_type="agent" if by == "auto" else "human")
    elif kind == "comms":
        from mi.agents import comms
        d = comms.draft(n, "manual", reason=f"requested in the war room, confirmed by {by}")
        res["draft"] = (d or {}).get("id")
    elif kind == "invite":
        from mi import warroom
        team = row["payload"].get("team", "")
        added = warroom.invite_team(n, team) if hasattr(warroom, "invite_team") else 0
        events.emit(n, by, "warroom_invite", f"{by} invited the {team} on-call ({added} person(s))", actor_type="human")
        res["invited"] = added
    elif kind == "action":
        events.emit(n, by, "action_requested", f"{by} accepted the requested action '{row['payload'].get('verb')}': "
                    "it runs only through an approved remediation step (runbook or AWX)", actor_type="human",
                    payload={"text": row["payload"].get("text")})
    db.q("UPDATE mi_suggestion SET status=%s, decided_by=%s, decided_at=now() WHERE id=%s RETURNING 1",
         ("auto" if by == "auto" else "accepted", by, row["id"]))
    return res
