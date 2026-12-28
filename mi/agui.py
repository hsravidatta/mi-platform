"""AG-UI (Agent-User Interaction protocol) for the MI Cockpit — used only where people work WITH agents.

Hybrid by design: lists, forms, admin and reports stay plain REST; the existing /stream (SSE) keeps refreshing the
Cockpit. AG-UI is used for the two places where an agent talks, acts and waits for a person:

* **The Commander conversation** (`POST /agui/commander`, RunAgentInput → SSE): the MI Commander answers in its
  own words built from facts, calls governed read-only tools (TOOL_CALL_* events, through mi.tools.registry like
  every agent), keeps the shared incident state (STATE_SNAPSHOT) and, when a decision is waiting, ends the run with
  an **interrupt** (RUN_FINISHED outcome "interrupt"). The person's answer comes back as `resume` and is decided by
  the same code and rules as the Approve button (tiers, roles, impersonation, escalation).
* **The live MI stream** (`GET /agui/mi/{n}/stream`): what the platform already records — stage changes, agent
  findings, tool calls, approvals — translated to AG-UI events: STEP_STARTED/FINISHED per stage, TOOL_CALL_* per
  governed tool call, STATE_DELTA (JSON Patch) on the shared state, ACTIVITY_SNAPSHOT for an approval card, CUSTOM
  `mi.event` for everything else. Nothing in the agents changes: they keep A2A and the tool API.

Events are encoded with the official SDK (`ag-ui-protocol`), so names and fields follow the specification.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from typing import Any, AsyncIterator

from ag_ui.core import events as E
from ag_ui.core import types as T
from ag_ui.encoder import EventEncoder

from mi import db

ENC = EventEncoder()
CONTENT_TYPE = ENC.get_content_type()
INC_RE = re.compile(r"\b(INC\d{5,})\b", re.I)
COMMANDER = "agent-commander"


def sse(ev: Any) -> str:
    return ENC.encode(ev)


def nid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


# ------------------------------------------------------------------ shared MI state
def mi_state(number: str) -> dict | None:
    inc = db.q1("SELECT number, title, priority, stage, owner, impacted_services, impacted_cis FROM mi_incident "
                "WHERE number=%s", (number,))
    if not inc:
        return None
    hyp = db.q1("SELECT summary, payload, ts FROM mi_event WHERE incident=%s AND kind IN ('hypothesis','investigation_open') "
                "ORDER BY id DESC LIMIT 1", (number,))
    prev = db.q("SELECT payload FROM mi_event WHERE incident=%s AND kind='hypothesis' ORDER BY id DESC LIMIT 2", (number,))
    found = db.q("SELECT DISTINCT ON (actor) actor, kind, summary, ts FROM mi_event WHERE incident=%s "
                 "AND kind IN ('finding','agent_step','runbook_match') ORDER BY actor, id DESC", (number,))
    pend = db.q("SELECT id, title, tier, why, blast_radius, rollback, change_number, created_at FROM mi_approval "
                "WHERE incident=%s AND status='pending' ORDER BY created_at", (number,))
    summ = db.q1("SELECT body FROM mi_summary WHERE incident=%s ORDER BY version DESC LIMIT 1", (number,))
    owner = None
    if inc.get("owner"):
        p = db.q1("SELECT name FROM mi_user WHERE login=%s", (inc["owner"],))
        owner = (p or {}).get("name") or inc["owner"]
    b = (summ or {}).get("body") or {}
    hp = (hyp or {}).get("payload") or {}
    conf = hp.get("confidence")
    was = ((prev[1]["payload"] or {}).get("confidence") if len(prev) > 1 else None)
    return {
        "number": inc["number"], "title": inc["title"], "priority": inc["priority"], "stage": inc["stage"], "owner": owner,
        "cause": (hyp or {}).get("summary"), "confidence": conf, "confidence_was": was,
        "ruled_out": [r.get("lob") for r in hp.get("ruled_out") or [] if r.get("lob")],
        "impact": b.get("headline") or inc["title"], "eta": b.get("eta"), "next_steps": list(b.get("next_steps") or [])[:3],
        "services": [s for s in inc.get("impacted_services") or [] if s],
        "agents": [{"agent": f["actor"], "kind": f["kind"], "summary": f["summary"][:300],
                    "ts": f["ts"].isoformat()} for f in sorted(found, key=lambda x: x["ts"], reverse=True)][:8],
        "approvals": [{"id": a["id"], "title": a["title"], "tier": a["tier"], "why": a["why"], "blast_radius": a["blast_radius"],
                       "rollback": a["rollback"], "change": a["change_number"], "since": a["created_at"].isoformat()}
                      for a in pend],
    }


def patch(old: dict, new: dict) -> list[dict]:
    """JSON Patch (RFC 6902) between two state dicts: top-level replace/add/remove (enough for this shape)."""
    ops = []
    for k, v in new.items():
        if k not in old:
            ops.append({"op": "add", "path": f"/{k}", "value": v})
        elif old[k] != v:
            ops.append({"op": "replace", "path": f"/{k}", "value": v})
    ops += [{"op": "remove", "path": f"/{k}"} for k in old if k not in new]
    return ops


# ------------------------------------------------------------------ the live MI stream
STAGES = ["DETECTED", "QUALIFYING", "DECLARED", "INVESTIGATING", "MITIGATING", "MONITORING", "RESOLVED"]


def _tool_rows(number: str, after: int) -> list[dict]:
    return db.q("SELECT id, ts, agent, tool, tier, allowed, reason, latency_ms, args, result_preview FROM mi_tool_call "
                "WHERE incident=%s AND id > %s ORDER BY id LIMIT 50", (number, after))


def tool_events(r: dict) -> list:
    tid = f"tc-{r['id']}"
    out = [E.ToolCallStartEvent(tool_call_id=tid, tool_call_name=r["tool"], parent_message_id=None),
           E.ToolCallArgsEvent(tool_call_id=tid, delta=json.dumps(r.get("args") or {}, default=str)),
           E.ToolCallEndEvent(tool_call_id=tid)]
    content = json.dumps({"agent": r["agent"], "allowed": r["allowed"], "reason": r["reason"], "ms": r["latency_ms"],
                          "preview": r.get("result_preview")}, default=str)
    out.append(E.ToolCallResultEvent(message_id=f"tr-{r['id']}", tool_call_id=tid, content=content, role="tool"))
    return out


def _event_value(ev: dict) -> dict:
    return {k: ev.get(k) for k in ("id", "ts", "actor", "actor_type", "kind", "summary", "evidence", "payload")}


async def live(number: str, is_disconnected) -> AsyncIterator[str]:
    import redis.asyncio as aioredis
    from mi import events
    from mi.config import settings
    thread, run = number, nid("live")
    yield sse(E.RunStartedEvent(thread_id=thread, run_id=run))
    state = await asyncio.to_thread(mi_state, number)
    if state is None:
        yield sse(E.RunErrorEvent(message=f"no incident {number}", code="not_found"))
        return
    yield sse(E.StateSnapshotEvent(snapshot=state))
    if state["stage"] in STAGES:
        yield sse(E.StepStartedEvent(step_name=state["stage"]))
    recent = await asyncio.to_thread(db.q, "SELECT id, ts, actor, actor_type, kind, summary, evidence, payload FROM mi_event "
                                     "WHERE incident=%s ORDER BY id DESC LIMIT 30", (number,))
    for ev in reversed(recent):
        ev["ts"] = ev["ts"].isoformat()
        yield sse(E.CustomEvent(name="mi.event", value={**_event_value(ev), "history": True}))
    last_tool = (await asyncio.to_thread(db.q1, "SELECT coalesce(max(id),0) AS m FROM mi_tool_call WHERE incident=%s",
                                         (number,)))["m"]
    for r in await asyncio.to_thread(_tool_rows, number, max(0, last_tool - 15)):
        for x in tool_events(r):
            yield sse(x)
    r = aioredis.from_url(settings.redis_url, decode_responses=True)
    ps = r.pubsub()
    await ps.subscribe(events.CHANNEL)
    stage, idle, last_poll = state["stage"], 0.0, 0.0
    try:
        while not await is_disconnected():
            msg = await ps.get_message(ignore_subscribe_messages=True, timeout=1.0)
            changed = False
            if msg:
                try:
                    ev = json.loads(msg["data"])
                except ValueError:
                    ev = {}
                if ev.get("incident") == number:
                    idle = 0
                    yield sse(E.CustomEvent(name="mi.event", value=_event_value(ev)))
                    changed = True
            if time.monotonic() - last_poll > 1.5:          # the tool ledger is not on the bus: read it
                last_poll = time.monotonic()
                for row in await asyncio.to_thread(_tool_rows, number, last_tool):
                    last_tool = row["id"]
                    for x in tool_events(row):
                        yield sse(x)
            if changed:
                new = await asyncio.to_thread(mi_state, number)
                if new and new != state:
                    if new["stage"] != stage:
                        yield sse(E.StepFinishedEvent(step_name=stage))
                        yield sse(E.StepStartedEvent(step_name=new["stage"]))
                        stage = new["stage"]
                    for a in new["approvals"]:
                        if a["id"] not in {x["id"] for x in state["approvals"]}:
                            yield sse(E.ActivitySnapshotEvent(message_id=f"appr-{a['id']}", activity_type="approval", content=a))
                    yield sse(E.StateDeltaEvent(delta=patch(state, new)))
                    state = new
                if stage == "RESOLVED" and not state["approvals"]:
                    yield sse(E.StepFinishedEvent(step_name="RESOLVED"))
                    yield sse(E.RunFinishedEvent(thread_id=thread, run_id=run, outcome={"type": "success"}))
                    return
            idle += 1
            if idle >= 15:
                idle = 0
                yield ": keep-alive\n\n"
    finally:
        await ps.unsubscribe(events.CHANNEL)
        await r.aclose()


# ------------------------------------------------------------------ the Commander conversation
def _last_user_text(inp: T.RunAgentInput) -> str:
    for m in reversed(inp.messages or []):
        if getattr(m, "role", "") == "user":
            c = getattr(m, "content", "")
            if isinstance(c, list):
                c = " ".join(getattr(p, "text", "") for p in c)
            return str(c or "")
    return ""


def _intent(text: str) -> str:
    t = text.lower()
    rules = [("approve", ("approv", "pending", "waiting for", "decide", "decision", "safe step")),
             ("changes", ("chang", "deploy", "what happened before", "release")),
             ("exec", ("exec", "update", "summary", "leadership", "brief")),
             ("people", ("who ", "on call", "on-call", "oncall", "people", "member")),
             ("knowledge", ("how do", "how to", "runbook", "procedure", "steps to", "kb ")),
             ("status", ("why", "cause", "status", "how bad", "down", "impact", "what's happening", "eta", "when"))]
    for name, kws in rules:
        if any(k in t for k in kws):
            return name
    return "status"


class Run:
    """Collects the AG-UI events of one Commander run (the text is streamed in small pieces)."""

    def __init__(self, inp: T.RunAgentInput):
        self.inp, self.out = inp, []
        self.msg = nid("msg")

    def ev(self, e) -> None:
        self.out.append(e)


async def _stream_text(text: str, mid: str) -> AsyncIterator[str]:
    yield sse(E.TextMessageStartEvent(message_id=mid, role="assistant"))
    words = text.split(" ")
    for i in range(0, len(words), 4):
        yield sse(E.TextMessageContentEvent(message_id=mid, delta=" ".join(words[i:i + 4]) + (" " if i + 4 < len(words) else "")))
        await asyncio.sleep(0.02)
    yield sse(E.TextMessageEndEvent(message_id=mid))


async def _tool(name: str, args: dict, incident: str | None, parent: str) -> tuple[list[str], Any]:
    """A governed tool call as the Commander, wrapped in TOOL_CALL_* events."""
    from mi.tools import registry
    tid = nid("tc")
    frames = [sse(E.ToolCallStartEvent(tool_call_id=tid, tool_call_name=name, parent_message_id=parent)),
              sse(E.ToolCallArgsEvent(tool_call_id=tid, delta=json.dumps(args, default=str))),
              sse(E.ToolCallEndEvent(tool_call_id=tid))]
    try:
        res = await asyncio.to_thread(registry.call, COMMANDER, name, args, incident)
        ok = True
    except Exception as exc:
        res, ok = {"error": f"{type(exc).__name__}: {exc}"[:300]}, False
    frames.append(sse(E.ToolCallResultEvent(message_id=nid("tr"), tool_call_id=tid, role="tool",
                                            content=json.dumps(res, default=str)[:4000])))
    return frames, (res if ok else None)


def _interrupts(state: dict) -> list[dict]:
    return [{"id": f"approve:{a['id']}", "reason": "approval", "message": f"{a['title']} (Tier {a['tier']})",
             "responseSchema": {"type": "object", "required": ["decision"], "properties": {
                 "decision": {"type": "string", "enum": ["approve", "reject"]}, "reason": {"type": "string"}}},
             "metadata": {"incident": state["number"], **a}} for a in state["approvals"][:3]]


def _open_mis() -> list[dict]:
    return db.q("SELECT number, title, priority, stage FROM mi_incident WHERE mode='mi' AND stage NOT IN ('RESOLVED','REJECTED') "
                "ORDER BY priority, created_at LIMIT 10")


def _polish(text: str, facts: dict, incident: str | None) -> str:
    """With a live model: one rewrite in plain words, facts only. Rules mode or an echo: the text as composed."""
    from mi.config import settings
    if settings.llm_mode not in ("live", "record"):
        return text
    try:
        from mi.clients.llm import complete
        out = complete("fast", "You are the MI Commander. Rewrite this answer for the person in at most 5 short sentences. "
                       "Keep every fact, number and identifier; add nothing.", json.dumps({"answer": text, "facts": facts},
                                                                                     default=str)[:8000],
                       300, agent=COMMANDER, incident=incident)
    except Exception:
        return text
    return text if not out or out.lstrip().startswith(("{", "[")) else out


async def commander(inp: T.RunAgentInput, user: dict, decide) -> AsyncIterator[str]:
    """One Commander run. `decide(approval_id, decision, reason)` applies a person's decision with the REST rules."""
    thread, run = inp.thread_id, inp.run_id
    yield sse(E.RunStartedEvent(thread_id=thread, run_id=run))
    fp = inp.forwarded_props if isinstance(inp.forwarded_props, dict) else {}
    try:
        # ---- resume: the person answered an interrupt
        if inp.resume:
            lines, incident = [], fp.get("incident")
            for r in inp.resume:
                if not r.interrupt_id.startswith("approve:"):
                    continue
                aid = r.interrupt_id.split(":", 1)[1]
                if r.status == "cancelled":
                    lines.append(f"Left {aid} for later: it is still waiting in Approvals.")
                    continue
                p = r.payload or {}
                d = p.get("decision")
                if d not in ("approve", "reject"):
                    lines.append(f"{aid}: no decision given.")
                    continue
                yield sse(E.StepStartedEvent(step_name="decide"))
                try:
                    res = await decide(aid, d, str(p.get("reason") or ""))
                    ok = not isinstance(res, dict) or res.get("ok", True)
                    lines.append((f"{'Approved' if d == 'approve' else 'Rejected'} {aid}. The workflow carries on from here; "
                                  "you'll see each step on the right.") if ok else f"{aid}: {res.get('error') or res}")
                except Exception as exc:
                    lines.append(f"{aid} was not decided: {getattr(exc, 'detail', None) or exc}")
                yield sse(E.StepFinishedEvent(step_name="decide"))
                row = await asyncio.to_thread(db.q1, "SELECT incident FROM mi_approval WHERE id=%s", (aid,))
                incident = incident or (row or {}).get("incident")
            if incident:
                st = await asyncio.to_thread(mi_state, incident)
                if st:
                    yield sse(E.StateSnapshotEvent(snapshot=st))
            async for f in _stream_text(" ".join(lines) or "Nothing to decide.", nid("msg")):
                yield f
            yield sse(E.RunFinishedEvent(thread_id=thread, run_id=run, outcome={"type": "success"}))
            return

        text = _last_user_text(inp)
        m = INC_RE.search(text)
        incident = (m.group(1).upper() if m else None) or fp.get("incident")
        intent = _intent(text)
        mid = nid("msg")
        rid = nid("rs")
        yield sse(E.ReasoningStartEvent(message_id=rid))
        yield sse(E.ReasoningMessageStartEvent(message_id=rid, role="reasoning"))
        what = {"approve": "what is waiting for a decision", "changes": "changes on the impacted CIs before the incident",
                "exec": "the latest executive summary", "people": "who is in the war room", "knowledge": "the knowledge base",
                "status": "cause, confidence, impact and what is ruled out"}[intent]
        if not incident and intent != "knowledge":
            thought = "Across open incidents: which are open and which decisions wait for a person."
        else:
            thought = ("Searching " + what + "." if intent == "knowledge" else f"Reading {incident}: {what}.")
        yield sse(E.ReasoningMessageContentEvent(message_id=rid, delta=thought))
        yield sse(E.ReasoningMessageEndEvent(message_id=rid))
        yield sse(E.ReasoningEndEvent(message_id=rid))
        state = await asyncio.to_thread(mi_state, incident) if incident else None
        if incident and not state:
            async for f in _stream_text(f"I can't find {incident}.", mid):
                yield f
            yield sse(E.RunFinishedEvent(thread_id=thread, run_id=run, outcome={"type": "success"}))
            return
        if state:
            yield sse(E.StateSnapshotEvent(snapshot=state))
        facts: dict = {"incident": incident, "intent": intent}
        answer = ""
        yield sse(E.StepStartedEvent(step_name=intent))

        if not incident and intent != "knowledge":
            mis = await asyncio.to_thread(_open_mis)
            pend = await asyncio.to_thread(db.q, "SELECT a.id, a.title, a.tier, a.incident FROM mi_approval a WHERE a.status='pending' "
                                           "ORDER BY a.created_at LIMIT 10")
            facts.update(open=mis, pending=pend)
            answer = (f"{len(mis)} major incident(s) open: " + "; ".join(f"{x['number']} P{x['priority']} {x['title']} ({x['stage'].lower()})"
                                                              for x in mis) + "." if mis else "No major incident is open.")
            if pend:
                answer += f" {len(pend)} decision(s) wait for a person: " + "; ".join(f"{p['incident']}: {p['title']}" for p in pend[:5]) + "."
                answer += " Ask about one, e.g. “why is " + pend[0]["incident"] + " down?”, and I'll bring its approval here."
        elif intent == "knowledge":
            frames, res = await _tool("kb.ask", {"q": text}, incident, mid)
            for f in frames:
                yield f
            res = res or {}
            hits = res.get("results") or []
            facts["knowledge"] = {"answer": res.get("answer"), "results": hits[:3]}
            if res.get("answer"):
                answer = f"From the knowledge base: {res['answer']}" + (
                    f" Source: {hits[0].get('title')} ({hits[0].get('url')})." if hits and hits[0].get("url") else "")
            elif hits:
                answer = "From the knowledge base: " + " ".join(f"{h.get('title')}: {str(h.get('excerpt', ''))[:220]}" for h in hits[:2])
            else:
                answer = "The knowledge base has nothing on that."
        elif intent == "changes":
            cis = (await asyncio.to_thread(db.q1, "SELECT impacted_cis, ci FROM mi_incident WHERE number=%s", (incident,))) or {}
            cis_l = [c for c in (cis.get("impacted_cis") or []) if c] or ([cis["ci"]] if cis.get("ci") else [])
            frames, res = await _tool("sn.change.window", {"cis": cis_l, "hours": 72}, incident, mid)
            for f in frames:
                yield f
            ch = (res or {}).get("changes") or []
            facts["changes"] = ch[:8]
            answer = (f"{len(ch)} change(s) on {', '.join(cis_l[:4])} in the 72 h before: " +
                      "; ".join(f"{c.get('number')} {c.get('short_description') or ''} ({c.get('state') or '?'})" for c in ch[:5]) + "."
                      if ch else f"No change on {', '.join(cis_l[:4]) or 'its CIs'} in the 72 h before {incident}.")
        elif intent == "exec":
            row = await asyncio.to_thread(db.q1, "SELECT body FROM mi_summary WHERE incident=%s ORDER BY version DESC LIMIT 1",
                                          (incident,))
            b = (row or {}).get("body") or {}
            facts["summary"] = b
            answer = (f"Latest executive summary (v{b.get('version')}): {b.get('exec')}" if b else
                      f"No summary yet for {incident}: the Summary agent writes one at declaration.")
        else:
            from mi.agents import scribe
            if intent == "people":
                answer = await asyncio.to_thread(scribe.answer, incident, "who")
            elif intent == "approve" and not state["approvals"]:
                answer = f"Nothing in {incident} is waiting for a decision right now."
            else:
                s = state
                conf = f" (confidence {s['confidence']}" + (f", was {s['confidence_was']}" if s.get("confidence_was") not in (None, s["confidence"]) else "") + ")" if s.get("confidence") is not None else ""
                answer = (f"{incident} is {s['stage'].lower()}. " + (f"Working cause: {s['cause']}{conf}. " if s.get("cause") else
                                                                     "No cause yet: the agents are still investigating. ")
                          + (f"Ruled out: {', '.join(s['ruled_out'])}. " if s["ruled_out"] else "")
                          + (f"ETA: {s['eta']}. " if s.get("eta") else "")
                          + (f"{len(s['approvals'])} step(s) wait for your decision below." if s["approvals"] else ""))
            facts["state"] = state
        yield sse(E.StepFinishedEvent(step_name=intent))
        answer = await asyncio.to_thread(_polish, answer, facts, incident)
        async for f in _stream_text(answer, mid):
            yield f
        ints = _interrupts(state) if state and state["approvals"] and intent in ("approve", "status") else []
        if ints:
            yield sse(E.RunFinishedEvent(thread_id=thread, run_id=run, outcome={"type": "interrupt", "interrupts": ints}))
        else:
            yield sse(E.RunFinishedEvent(thread_id=thread, run_id=run, outcome={"type": "success"}))
    except Exception as exc:                                   # never a broken stream: say what went wrong
        yield sse(E.RunErrorEvent(message=f"{type(exc).__name__}: {exc}"[:300], code="commander_error"))
