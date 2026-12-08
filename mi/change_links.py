"""Change records linked to an MI — read only.

Change control belongs to your ServiceNow process (and to AWX, if it gates its jobs on a change); the platform never
raises, approves or closes a change. It only notices change numbers that show up around the MI's remediation and
reads their state from ServiceNow, so the MI, its timeline and the RCA show which change covered the fix:

- AWX jobs the MI ran: the job's extra vars (e.g. a survey's change number) and its output;
- war-room messages (Cockpit and Teams): "CHG0012345 covers the restart";
- linked by hand on the MI (Remediation jobs → Link a change).

Recent changes on the impacted CIs (the "what changed before it broke?" suspects) are a different thing and stay
with the Context agent (sn.change.window / sn.change.recent).
"""
from __future__ import annotations

import logging
import re
import time

from mi import db, events

log = logging.getLogger("mi.change_links")
CHG = re.compile(r"\bCHG\d{7}\b")
STATE = {"-5": "New", "-4": "Assess", "-3": "Authorize", "-2": "Scheduled", "-1": "Implement", "0": "Review",
         "3": "Closed", "4": "Canceled"}
SQL = """
CREATE TABLE IF NOT EXISTS mi_change_link (
  incident TEXT NOT NULL,
  number TEXT NOT NULL,
  source TEXT NOT NULL,                      -- awx | warroom | manual
  detail TEXT,
  linked_by TEXT,
  linked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (incident, number)
);
"""
_ready = False
_cache: dict[str, tuple[float, dict]] = {}


def _init() -> None:
    global _ready
    if not _ready:
        db.q(SQL)
        _ready = True


def find(text: str) -> list[str]:
    return list(dict.fromkeys(CHG.findall(text or "")))


def lookup(num: str, max_age: float = 30) -> dict:
    """The change as ServiceNow has it now (cached for a few seconds). Never raises."""
    hit = _cache.get(num)
    if hit and time.time() - hit[0] < max_age:
        return hit[1]
    out: dict = {"number": num}
    try:
        from mi.clients.servicenow import ServiceNow
        from mi.config import settings
        rows = ServiceNow().query("change_request", f"number={num}", limit=1)
        if rows:
            r = rows[0]
            st = str(r.get("state") or "")
            out.update(found=True, sys_id=r.get("sys_id"), short_description=r.get("short_description"),
                       type=r.get("type"), state=STATE.get(st, st), approval=r.get("approval"),
                       cmdb_ci=r.get("cmdb_ci") if isinstance(r.get("cmdb_ci"), str) else (r.get("cmdb_ci") or {}).get("display_value"),
                       start=r.get("start_date"), end=r.get("end_date"), close_code=r.get("close_code"),
                       url=f"{settings.snow_url.rstrip('/')}/nav_to.do?uri=change_request.do?sys_id={r.get('sys_id')}")
        else:
            out.update(found=False, error="not found in ServiceNow")
    except Exception as exc:
        out.update(found=False, error=str(exc)[:200])
    _cache[num] = (time.time(), out)
    return out


def link(incident: str, num: str, source: str, detail: str = "", by: str = "") -> bool:
    """Record a change number for the MI (once); an event on the timeline the first time. Returns True if new."""
    num = num.strip().upper()
    if not CHG.fullmatch(num):
        raise ValueError("a change number looks like CHG0012345")
    _init()
    row = db.q1("INSERT INTO mi_change_link (incident, number, source, detail, linked_by) VALUES (%s,%s,%s,%s,%s) "
                "ON CONFLICT DO NOTHING RETURNING number", (incident, num, source, detail[:300], by or None))
    if not row:
        return False
    c = lookup(num, 0)
    what = f": {c['short_description']}" if c.get("short_description") else (" (not found in ServiceNow)" if c.get("found") is False else "")
    st = f" · {c.get('state')}" if c.get("state") else ""
    events.emit(incident, "mi-commander", "change_linked", f"Change {num} linked from {detail or source}{what}{st}",
                evidence=[f"chg:{num}"], payload={"change": num, "source": source})
    return True


def unlink(incident: str, num: str, by: str) -> bool:
    _init()
    ok = bool(db.q1("DELETE FROM mi_change_link WHERE incident=%s AND number=%s RETURNING 1", (incident, num.upper())))
    if ok:
        events.emit(incident, "mi-commander", "change_unlinked", f"Change {num.upper()} unlinked by {by}")
    return ok


def scan_text(incident: str, text: str, source: str, detail: str, by: str = "") -> list[str]:
    """Link every change number in a piece of text. Never raises (it runs inside other flows)."""
    new = []
    try:
        for n in find(text):
            if link(incident, n, source, detail, by):
                new.append(n)
    except Exception as exc:
        log.info("change link scan failed: %s", exc)
    return new


def linked(incident: str, fresh: bool = False) -> list[dict]:
    _init()
    rows = db.q("SELECT * FROM mi_change_link WHERE incident=%s ORDER BY linked_at", (incident,))
    out = []
    for r in rows:
        c = lookup(r["number"], 0 if fresh else 30)
        out.append({**c, "source": r["source"], "detail": r["detail"], "linked_by": r["linked_by"],
                    "linked_at": r["linked_at"].isoformat() if hasattr(r["linked_at"], "isoformat") else r["linked_at"]})
    return out
