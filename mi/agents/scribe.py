"""War-room Scribe agent: reads every war-room message (MI Cockpit or Teams), tags what matters for the RCA and for
communications, and answers questions addressed to it (@mi ...). Tagging is rules-first; with LLM_MODE=live the
model may add tags, but never removes the rules' tags (deterministic floor)."""
from __future__ import annotations

import re

from mi import db
from mi.clients import llm

AGENT = "agent-scribe"
TAGS = ("decision", "action", "customer_impact", "hypothesis", "observation", "question")
RULES = [
    ("decision", r"\b(decided|decision|we will|we'll|agreed|go ahead|go-ahead|approved?|hold off|do not|don't)\b"),
    ("action", r"\b(i will|i'll|i am|i'm|restart\w*|cancel\w*|roll\w* back|rollback|raising|raised|replay\w*|"
               r"failover|failing over|reschedul\w*|scal\w* up|action:)\b"),
    ("customer_impact", r"\b(customer|customers|users?|orders?|revenue|sla|invoice\w*|shipments?|sales team|"
                        r"cannot|can't|unable|impact\w*)\b"),
    ("hypothesis", r"\b(suspect|might be|could be|probably|likely|root cause|looks like|caused by|because)\b"),
    ("observation", r"(\b(seeing|see|observed|shows?|showing|is at|are at|spik\w*|queue\w*|backlog|errors?|"
                    r"timeouts?|sm50|sm12|sm37|st22|latency|cpu|503)\b|\d+\s?%|\d{2,})"),
]


def classify(text: str, incident: str | None = None) -> list[str]:
    t = text.lower()
    tags = [name for name, rx in RULES if re.search(rx, t)]
    if t.rstrip().endswith("?"):
        tags.append("question")
    extra = llm.complete("fast", "Tag this major-incident war-room message. Answer with a comma-separated subset of: "
                         + ", ".join(TAGS) + ". Nothing else.", text, max_tokens=20,
                         agent="agent-scribe", incident=incident)
    if extra:
        tags += [x.strip() for x in extra.lower().split(",") if x.strip() in TAGS]
    return list(dict.fromkeys(tags))


_ASK = ("how ", "what ", "where ", "who ", "when ", "which ", "why ", "can ", "should ", "is ", "are ", "does ", "do ")


def _knowledge_answer(question: str) -> str | None:
    """A question that isn't about this MI's status: ask the knowledge sources (RAG agent, Confluence, SharePoint)."""
    from mi import runtime
    q = (question or "").strip()
    if runtime.get("kn_in_qa") is False or len(q) < 8 or not (q.endswith("?") or q.lower().startswith(_ASK) or q.lower().startswith(("kb ", "find ", "search "))):
        return None
    try:
        from mi import knowledge_sources
        out = knowledge_sources.search(q.removeprefix("kb ").removeprefix("find ").removeprefix("search "), 3)
    except Exception:
        return None
    if not out["results"]:
        return None
    lead = out.get("answer") or out["results"][0]["excerpt"][:300]
    refs = " · ".join(f"[{i + 1}] {h['title']} ({h.get('origin') or h['source']}) {h['url']}" for i, h in enumerate(out["results"][:3]))
    return f"From knowledge: {lead}\nSources: {refs}"


def answer(incident: str, question: str) -> str:
    """Reply to '@mi <question>' with facts from the event log (no free-form invention)."""
    q = question.lower()
    inc = db.q1("SELECT * FROM mi_incident WHERE number=%s", (incident,)) or {}
    pend = db.q("SELECT id, title, tier FROM mi_approval WHERE incident=%s AND status='pending'", (incident,))
    summ = db.q1("SELECT body FROM mi_summary WHERE incident=%s ORDER BY version DESC LIMIT 1", (incident,))
    hyp = db.q1("SELECT summary FROM mi_event WHERE incident=%s AND kind='hypothesis' ORDER BY id DESC LIMIT 1", (incident,))
    if any(k in q for k in ("approv", "waiting", "pending", "blocked")):
        return ("Waiting on: " + "; ".join(f"{p['id']} (Tier {p['tier']}) {p['title']}" for p in pend)) if pend \
            else "Nothing is waiting for approval right now."
    if any(k in q for k in ("cause", "why", "hypothesis")):
        return f"Current working hypothesis: {hyp['summary']}" if hyp else "No hypothesis yet: LOB agents are still investigating."
    if any(k in q for k in ("who", "member", "people")):
        rows = db.q("SELECT name, team, status FROM mi_warroom_member WHERE incident=%s ORDER BY team", (incident,))
        return "In the room: " + ", ".join(f"{r['name']} ({r['team']}{'' if r['status'] == 'joined' else ', invited'})" for r in rows)
    if any(k in q for k in ("summary", "update", "exec")) and summ:
        return f"Summary v{summ['body'].get('version')}: {summ['body'].get('exec')}"
    if any(k in q for k in ("next", "eta", "plan")) and summ:
        b = summ["body"]
        return f"Next: {'; '.join(b.get('next_steps') or [])}. ETA: {b.get('eta')}."
    kn = _knowledge_answer(question)
    if kn:
        return kn
    return (f"{incident} is {inc.get('stage', 'unknown')}. "
            + (f"Hypothesis: {hyp['summary']} " if hyp else "")
            + (f"Waiting on {len(pend)} approval(s)." if pend else "")
            + " Ask me: status · cause · approvals · next · summary · who")
