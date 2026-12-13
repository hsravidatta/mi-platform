"""Comms agent: the current-status updates for the war room and for executive leadership.

Cadence (Workflow ▸ Comms agent, editable): an initial notification within `initial_minutes` (15) of declaration,
then a new update every `every_minutes` (30) or as soon as a milestone is reached (cause identified, fix approved,
fix applied, service recovering, resolved), whichever comes first. A final update follows resolution.

Each update is a DRAFT with two texts written from the same facts (summary, context pack, findings, war-room
decisions and questions, approvals): a technical war-room update and a business executive update. The MI owner
approves it, optionally after editing either text; MIM managers can also push an update at any moment ("Post update
now"). Nothing is posted without a human, unless the workflow sets `auto_post_minutes` > 0.
Posting: war-room text → the MI's war-room channel, exec text → the exec channel (pasted by the MIM manager or the
default), plus a ServiceNow work note. The cadence poller (CommsWorkflow, every 20 s) also refreshes the context pack.
"""
from __future__ import annotations

import datetime as dt
import re
from zoneinfo import ZoneInfo

from mi import db, events, workflowdef
from mi.clients import llm


def _short(text: str, n: int = 160) -> str:
    """Up to the first sentence, or n characters cut at a word, with an ellipsis."""
    text = " ".join(str(text or "").split())
    first = text.split(". ")[0]
    if len(first) <= n:
        return first.rstrip(".")
    return text[:n].rsplit(" ", 1)[0].rstrip(",;:") + "…"

AGENT = "agent-comms"
SQL = """
CREATE TABLE IF NOT EXISTS mi_comms (
  id BIGSERIAL PRIMARY KEY,
  incident TEXT NOT NULL,
  seq INT NOT NULL,
  kind TEXT NOT NULL,                    -- initial | scheduled | milestone | manual | final
  reason TEXT NOT NULL DEFAULT '',
  warroom_text TEXT NOT NULL,
  exec_text TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',-- pending | posted | discarded | superseded
  due_at TIMESTAMPTZ,
  edited BOOLEAN NOT NULL DEFAULT false,
  stale BOOLEAN NOT NULL DEFAULT false,  -- newer information arrived after the draft was edited
  reminded BOOLEAN NOT NULL DEFAULT false,
  created_by TEXT NOT NULL DEFAULT 'agent-comms',
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  decided_by TEXT,
  posted_at TIMESTAMPTZ,
  channels JSONB NOT NULL DEFAULT '[]',
  post_note TEXT
);
CREATE INDEX IF NOT EXISTS mi_comms_incident ON mi_comms (incident, id);
"""
MILESTONES = {"hypothesis": "Cause identified", "approval_decided": "Fix approved", "action_executed": "Fix applied",
              "resolved": "Service restored"}
STAGE_PLAIN = {"DECLARED": "Major incident declared; teams engaged", "INVESTIGATING": "Investigating",
               "MITIGATING": "Fix in progress", "MONITORING": "Service recovering; monitoring",
               "RESOLVED": "Resolved", "QUALIFYING": "Being assessed"}


def init() -> None:
    db.q(SQL)


def _cfg() -> dict:
    d = workflowdef.active()
    return {"enabled": workflowdef.enabled(d, "comms") if workflowdef.step(d, "comms") else True,
            "initial": int(workflowdef.cfg(d, "comms", "initial_minutes", 15)),
            "every": int(workflowdef.cfg(d, "comms", "every_minutes", 30)),
            "auto": int(workflowdef.cfg(d, "comms", "auto_post_minutes", 0))}


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _tz():
    from mi.config import settings
    try:
        return ZoneInfo(settings.comms_timezone or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def _hm(t: dt.datetime) -> str:
    z = _tz()
    return t.astimezone(z).strftime("%H:%M ") + (t.astimezone(z).tzname() or "")


# ------------------------------------------------------------------ writing
def facts(number: str, kind: str = "update", reason: str = "") -> dict:
    """The values every message template can use. All computed here from the MI's data: nothing is made up."""
    from mi import comms_templates
    from mi.agents import context as ctx
    from mi.agents import summary
    from mi.config import settings
    inc = db.q1("SELECT * FROM mi_incident WHERE number=%s", (number,)) or {}
    s = summary.build(number)
    c = ctx.get(number) or {}
    cfg = _cfg()
    seq = (db.q1("SELECT count(*) AS n FROM mi_comms WHERE incident=%s AND status='posted'", (number,))["n"] or 0) + 1
    stage = inc.get("stage", "")
    final = kind in ("final", "resolved") or stage == "RESOLVED"
    nxt = _now() + dt.timedelta(minutes=cfg["every"])
    start = inc.get("created_at")
    end = inc.get("resolved_at") if final and inc.get("resolved_at") else _now()
    elapsed = int((end - start).total_seconds() // 60) if start else 0
    imp = s["business_impact"]
    und = s["current_understanding"]
    findings = db.q("SELECT DISTINCT ON (actor) actor, summary FROM mi_event WHERE incident=%s AND kind='finding' "
                    "ORDER BY actor, id DESC", (number,))
    ruled = [f"{f['actor'].replace('agent-', '')}: {_short(f['summary'].split('] ', 1)[-1])}" for f in findings
             if f["summary"].startswith("[ruled out]")]
    questions = db.q("SELECT author, text FROM mi_warroom_msg WHERE incident=%s AND tags ? 'question' ORDER BY id DESC LIMIT 2",
                     (number,))
    sus = [x for x in c.get("changes", []) if x.get("suspicious")]
    alerts = c.get("alerts", {})
    impact = []
    if imp.get("child_incidents"):
        impact.append(f"{imp['child_incidents']} user incident(s) linked")
    if "salesforce_orders_queued" in imp:
        impact.append(f"{imp['salesforce_orders_queued']} Salesforce orders queued (none lost)")
    if "sap_order_success_pct" in imp:
        impact.append(f"SAP order success {imp['sap_order_success_pct']}%")
    cause = ""
    if und.get("confidence") or final:
        cause = (inc.get("root_cause") if final and inc.get("root_cause") else und.get("text") or "").split(". ")[0].rstrip(".")
        cause = re.sub(r"\s*\(\d+/\d+ diagnostics positive\)", "", cause)
    evidence = ""
    if final:
        try:
            from mi import remediation
            evidence = remediation.closing_evidence(number, limit=600).split("\nCheck output:")[0]
        except Exception:
            evidence = ""
    people = db.q("SELECT name FROM mi_warroom_member WHERE incident=%s ORDER BY name", (number,))
    base = settings.public_base_url.rstrip("/")
    v = {
        "number": number, "priority": inc.get("priority", "?"), "title": inc.get("title") or number,
        "heading": "Final update" if final else f"Update #{seq}", "update_no": seq, "time": _hm(_now()),
        "stage": STAGE_PLAIN.get(stage, stage.title()), "elapsed_min": elapsed, "owner": inc.get("owner_name") or "unassigned",
        "reason": reason, "services": ", ".join(x for x in imp.get("services", []) if x) or inc.get("service") or "",
        "impact": ", ".join(impact),
        "business_notes": (s["war_room"]["customer_impact_notes"] or [""])[0].rstrip(". "),
        "understanding": und.get("text", ""), "confidence": und.get("confidence") or "",
        "cause": cause, "ruled_out": "; ".join(ruled[:3]),
        "suspicious_changes": "; ".join(f"{x['number']} {x.get('short_description', '')} ({x['suspicious']})" for x in sus[:2]),
        "signals": (f"OpsRamp {len(alerts.get('opsramp', []))}, ITOM {len(alerts.get('itom', []))}, "
                    f"Dynatrace {len(alerts.get('dynatrace', []))}, AppDynamics {len(alerts.get('appdynamics', []))}, "
                    f"Splunk errors {len(c.get('logs', []))}") if c else "",
        "done": "; ".join(s["actions_done"][-3:]), "in_flight": "; ".join(s["actions_in_flight"][:3]),
        "decisions": "; ".join(s["war_room"]["decisions"][:2]),
        "open_questions": "; ".join(f"{q['author']}: {q['text']}" for q in questions),
        "next_step": (s["next_steps"] or [""])[0], "eta": s.get("eta", ""), "next_update": _hm(nxt),
        "invited": ", ".join(p["name"] for p in people), "resolved_after_min": elapsed if final else "",
        "fix_evidence": evidence, "war_room_link": f"{base}/#/mi/{number}/warroom", "mi_link": f"{base}/#/mi/{number}",
        "report_link": f"{base}/reports/{number}", "problem": "", "preventive_actions": "",
    }
    return {k: v.get(k, "") for k in comms_templates.VARS}


def text_of(key: str, values: dict) -> str:
    """A template rendered as plain text (title line + body), or '' when the template is switched off."""
    from mi import comms_templates
    m = comms_templates.message(key, values)
    return "" if not m else (m[0] + ("\n" + m[1] if m[1] else ""))


def compose(number: str, kind: str, reason: str = "") -> tuple[str, str]:
    """War-room (technical) and executive (business) texts from the templates (Admin → Agents → Message templates),
    filled with facts computed in code. The executive text is rewritten by the AI only if that is switched on."""
    from mi import runtime
    v = facts(number, kind, reason)
    which = "resolved" if v["heading"] == "Final update" else "update"
    wr, ex = text_of(f"warroom.{which}", v), text_of(f"exec.{which}", v)
    if ex and runtime.get("comms_exec_ai"):
        ex = llm.complete("fast", "Rewrite as a concise executive update for business leaders. Keep every number, "
                                  "name and time exactly. Add nothing. Keep the first line.", ex,
                          agent="agent-comms", incident=number) or ex
    return wr, ex


def draft(number: str, kind: str, reason: str = "", due_at: dt.datetime | None = None, by: str = AGENT) -> dict:
    """A new pending draft; any older pending draft for the MI is superseded."""
    wr, ex = compose(number, kind, reason)
    db.q("UPDATE mi_comms SET status='superseded' WHERE incident=%s AND status='pending'", (number,))
    seq = (db.q1("SELECT coalesce(max(seq),0) AS n FROM mi_comms WHERE incident=%s", (number,))["n"] or 0) + 1
    row = db.q1("INSERT INTO mi_comms (incident, seq, kind, reason, warroom_text, exec_text, due_at, created_by) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *", (number, seq, kind, reason, wr, ex, due_at or _now(), by))
    label = {"initial": "Initial notification", "final": "Final update", "manual": "Update (requested)"}.get(kind, "Update")
    events.emit(number, AGENT, "comms_draft", f"{label} drafted for approval" + (f": {reason}" if reason else ""),
                payload={"id": row["id"], "kind": kind})
    return row


def regenerate(cid: int, reason: str = "") -> dict | None:
    row = db.q1("SELECT * FROM mi_comms WHERE id=%s AND status='pending'", (cid,))
    if not row:
        return None
    wr, ex = compose(row["incident"], row["kind"], reason or row["reason"])
    return db.q1("UPDATE mi_comms SET warroom_text=%s, exec_text=%s, reason=%s, edited=false, stale=false WHERE id=%s "
                 "RETURNING *", (wr, ex, reason or row["reason"], cid))


# ------------------------------------------------------------------ posting
def exec_channel(number: str) -> bool:
    from mi import m365
    if m365.mode() == "off":
        from mi.config import settings
        return bool(settings.teams_url_exec)
    return bool(db.q1("SELECT 1 AS x FROM mi_teams_binding WHERE incident=%s AND purpose='exec'", (number,))) \
        or bool(m365.default_link("exec"))


def post(cid: int, by: str, warroom_text: str | None = None, exec_text: str | None = None,
         channels: tuple[str, ...] = ("warroom", "exec")) -> dict:
    from mi.clients import teams
    row = db.q1("SELECT * FROM mi_comms WHERE id=%s", (cid,))
    if not row or row["status"] != "pending":
        raise ValueError("this update is no longer pending")
    number = row["incident"]
    wr = (warroom_text if warroom_text is not None else row["warroom_text"]).strip()
    ex = (exec_text if exec_text is not None else row["exec_text"]).strip()
    edited = wr != row["warroom_text"].strip() or ex != row["exec_text"].strip()
    sent, notes = [], []
    title = wr.splitlines()[0] if wr else f"Update · {number}"
    if "warroom" in channels and wr:
        teams.post(teams.card(title, text="\n\n".join(wr.splitlines()[1:])), incident=number)
        sent.append("warroom")
    if "exec" in channels and ex:
        if exec_channel(number):
            teams.post(teams.card(ex.splitlines()[0], text="\n\n".join(ex.splitlines()[1:])), channel="exec", incident=number)
            sent.append("exec")
        else:
            notes.append("no exec channel set for this MI: paste its link on the Teams channels tab")
    inc = db.q1("SELECT sys_id FROM mi_incident WHERE number=%s", (number,))
    if inc and inc.get("sys_id"):
        try:
            from mi.clients.servicenow import ServiceNow
            ServiceNow().work_note("incident", inc["sys_id"], f"Comms {title}\n{ex}")
            sent.append("servicenow")
        except Exception as exc:
            notes.append(f"ServiceNow work note failed: {exc}")
    db.q("UPDATE mi_comms SET status='posted', warroom_text=%s, exec_text=%s, edited=edited OR %s, decided_by=%s, "
         "posted_at=now(), channels=%s, post_note=%s WHERE id=%s", (wr, ex, edited, by, db.j(sent), "; ".join(notes) or None, cid))
    events.emit(number, by, "comms_posted", f"{title} posted to {', '.join(sent) or 'nowhere'}"
                + (" (edited)" if edited else "") + (f". {'; '.join(notes)}" if notes else ""),
                actor_type="system" if by.startswith("agent") else "human", payload={"id": cid, "channels": sent})
    return {"ok": True, "channels": sent, "notes": notes}


def discard(cid: int, by: str) -> None:
    row = db.q1("UPDATE mi_comms SET status='discarded', decided_by=%s WHERE id=%s AND status='pending' RETURNING incident",
                (by, cid))
    if row:
        events.emit(row["incident"], by, "comms_discarded", "Draft update discarded", actor_type="human")


def listing(number: str) -> dict:
    rows = db.q("SELECT * FROM mi_comms WHERE incident=%s AND status<>'superseded' ORDER BY id DESC LIMIT 50", (number,))
    cfg = _cfg()
    last = next((r for r in rows if r["status"] == "posted"), None)
    nxt = (last["posted_at"] + dt.timedelta(minutes=cfg["every"])) if last else None
    return {"items": rows, "pending": next((r for r in rows if r["status"] == "pending"), None), "cadence": cfg,
            "next_scheduled": nxt, "exec_channel": exec_channel(number), "timezone": str(_tz())}


# ------------------------------------------------------------------ cadence (called every 20 s)
def _knob(key: str, default: int) -> int:
    """Admin → Performance & scale (live), else .env, else the default."""
    try:
        from mi import runtime
        return max(1, int(runtime.get(key) or default))
    except Exception:
        return default


def tick() -> dict:
    """One pass over the running MIs. Built for hundreds of them: MIs are handled in parallel, and
    context refresh — the expensive part — is capped per pass (stalest first). Both are set in Admin → Performance & scale."""
    cfg = _cfg()
    out = {"drafted": 0, "auto_posted": 0, "context": 0, "mis": 0}
    if not cfg["enabled"]:
        return out
    now = _now()
    mis = db.q("SELECT number, stage, declared_at FROM mi_incident WHERE mode='mi' AND NOT historical AND declared_at IS NOT NULL "
               "AND (stage NOT IN ('RESOLVED','REJECTED') OR resolved_at > now() - interval '2 hours')")
    out["mis"] = len(mis)
    stale = db.q("SELECT i.number FROM mi_incident i LEFT JOIN mi_context c ON c.incident=i.number WHERE i.mode='mi' "
                 "AND NOT i.historical AND i.declared_at IS NOT NULL AND i.stage NOT IN ('RESOLVED','REJECTED') "
                 "AND (c.updated_at IS NULL OR c.updated_at < now() - interval '10 minutes') "
                 "ORDER BY c.updated_at NULLS FIRST LIMIT %s", (_knob("context_per_tick", 10),))
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=_knob("comms_workers", 8)) as pool:
        out["context"] = sum(pool.map(_context_one, [r["number"] for r in stale]))
        for r in pool.map(lambda m: _tick_one(m, cfg, now), mis):
            out["drafted"] += r["drafted"]
            out["auto_posted"] += r["auto_posted"]
    return out


def _context_one(n: str) -> int:
    try:
        from mi.agents import context as ctx
        ctx.build(n)
        return 1
    except Exception as exc:
        events.emit(n, "agent-context", "context_error", f"Context refresh failed: {exc}"[:300], actor_type="system")
        return 0


def _tick_one(m: dict, cfg: dict, now: dt.datetime) -> dict:
    out = {"drafted": 0, "auto_posted": 0}
    n = m["number"]
    try:
        rows = db.q("SELECT * FROM mi_comms WHERE incident=%s AND status<>'superseded' ORDER BY id", (n,))
        pending = next((r for r in reversed(rows) if r["status"] == "pending"), None)
        posted = [r for r in rows if r["status"] == "posted"]
        if m["stage"] == "RESOLVED":
            if not any(r["kind"] == "final" for r in rows):
                draft(n, "final", "service restored", now)
                out["drafted"] += 1
            return out
        if not rows:
            draft(n, "initial", "major incident declared", m["declared_at"] + dt.timedelta(minutes=cfg["initial"]))
            out["drafted"] += 1
            return out
        since = max(r["created_at"] for r in rows)
        ms = [MILESTONES.get(e["kind"]) or "Service recovering" for e in db.q(
            "SELECT kind, summary FROM mi_event WHERE incident=%s AND ts > %s AND (kind = ANY(%s) OR "
            "(kind='state_change' AND summary LIKE 'Stage → MONITORING%%')) ORDER BY id",
            (n, since, list(MILESTONES)))
            if not (e["kind"] == "approval_decided" and "approved" not in e["summary"].lower())]
        ms = list(dict.fromkeys(ms))
        if ms:
            reason = "milestone: " + ", ".join(ms)
            if pending and pending["edited"]:
                if not pending["stale"]:
                    db.q("UPDATE mi_comms SET stale=true WHERE id=%s", (pending["id"],))
            elif pending:
                db.q("UPDATE mi_comms SET kind='milestone', due_at=LEAST(due_at, now()) WHERE id=%s", (pending["id"],))
                regenerate(pending["id"], reason)
                events.emit(n, AGENT, "comms_draft", f"Draft update refreshed: {reason}", payload={"id": pending["id"]})
            else:
                draft(n, "milestone", reason, now)
                out["drafted"] += 1
        elif not pending and posted and now - posted[-1]["posted_at"] >= dt.timedelta(minutes=cfg["every"]):
            draft(n, "scheduled", f"{cfg['every']}-minute update", posted[-1]["posted_at"] + dt.timedelta(minutes=cfg["every"]))
            out["drafted"] += 1
        pending = db.q1("SELECT * FROM mi_comms WHERE incident=%s AND status='pending' ORDER BY id DESC LIMIT 1", (n,))
        if pending and cfg["auto"] and now - pending["created_at"] >= dt.timedelta(minutes=cfg["auto"]):
            post(pending["id"], "agent-comms (auto-posted: not approved in time)")
            out["auto_posted"] += 1
        elif pending and pending["due_at"] and now > pending["due_at"] and not pending["reminded"]:
            db.q("UPDATE mi_comms SET reminded=true WHERE id=%s", (pending["id"],))
            events.emit(n, AGENT, "comms_overdue", "Update is due: the MI owner needs to approve (or edit) the draft",
                        payload={"id": pending["id"]})
    except Exception as exc:                          # one MI never blocks the others
        events.emit(n, AGENT, "comms_error", f"Comms agent could not prepare an update: {exc}"[:300], actor_type="system")
    return out


def _refresh_context(number: str, stage: str) -> int:
    if stage in ("RESOLVED", "REJECTED"):
        return 0
    r = db.q1("SELECT updated_at FROM mi_context WHERE incident=%s", (number,))
    if r and _now() - r["updated_at"] < dt.timedelta(minutes=10):
        return 0
    from mi.agents import context as ctx
    ctx.build(number)
    return 1
