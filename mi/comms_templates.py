"""Message templates for the war room and the executive channel: same wording every time, no AI rewriting.

Templates: {warroom, exec} × {declared, update, resolved}, plus exec.rca (the RCA draft notice). The first line is the title (the bold line of the
Teams card), the rest is the body. Placeholders `{{name}}` are filled from facts the code computes (counts, times,
owner, cause, impact...), never by a model. Rules:

- a line with a placeholder that is empty is left out ("Ruled out: {{ruled_out}}" only when something was);
- `{{name|text}}` uses *text* when the value is empty, and keeps the line;
- unknown placeholders are refused when saving, so a typo can't reach a channel.

Admins edit them in Admin → Agents → Message templates (preview against a real MI, reset to the default).
"""
from __future__ import annotations

import re

from mi import db

SQL = """
CREATE TABLE IF NOT EXISTS mi_comms_template (
  key TEXT PRIMARY KEY,
  text TEXT NOT NULL,
  enabled BOOLEAN NOT NULL DEFAULT true,
  updated_by TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

# placeholder → what it holds (shown in the editor)
VARS: dict[str, str] = {
    "number": "MI number, e.g. INC0010160",
    "priority": "1, 2…",
    "title": "the MI's title",
    "heading": "'Update #3' or 'Final update'",
    "update_no": "3",
    "time": "now, in the comms time zone (HH:MM)",
    "stage": "plain status, e.g. 'Fix in progress'",
    "elapsed_min": "minutes since detection",
    "owner": "MI owner (or 'unassigned')",
    "reason": "why this update (milestone, schedule, manual)",
    "services": "impacted services",
    "impact": "business impact, e.g. '3 user incident(s) linked, 412 Salesforce orders queued (none lost)'",
    "business_notes": "what the business said in the war room (latest)",
    "understanding": "current understanding (technical)",
    "confidence": "confidence of the current understanding, e.g. 0.82",
    "cause": "first sentence of the cause, or empty while unknown",
    "ruled_out": "what the agents ruled out",
    "suspicious_changes": "changes worth a look",
    "signals": "alert counts per monitoring tool",
    "done": "actions done (last 3)",
    "in_flight": "actions in flight",
    "decisions": "war-room decisions",
    "open_questions": "open questions in the war room",
    "next_step": "the next step",
    "eta": "expected restoration",
    "next_update": "time of the next update (HH:MM)",
    "invited": "people invited to the war room (declared)",
    "resolved_after_min": "minutes from detection to resolution",
    "fix_evidence": "the AWX fix and service check result (resolved)",
    "problem": "problem record number (RCA draft)",
    "preventive_actions": "number of preventive actions proposed (RCA draft)",
    "report_link": "link to the RCA report",
    "war_room_link": "link to the war room",
    "mi_link": "link to the MI workspace",
}

DEFAULTS: dict[str, dict] = {
    "warroom.declared": {"label": "War room · MI declared", "text":
        "🔴 Major Incident declared · {{number}} · P{{priority}} · war room open\n"
        "{{title}}\n"
        "Services: {{services}}\n"
        "Owner: {{owner}}\n"
        "Invited: {{invited}}\n"
        "Join the war room in the MI Cockpit, or reply here with @MI so the agent captures it."},
    "exec.declared": {"label": "Executive · MI declared", "text":
        "🔴 Major Incident · {{title}} ({{number}}, P{{priority}})\n"
        "A major incident has been declared at {{time}} and the response team is engaged.\n"
        "Impacted: {{services}}.\n"
        "Business impact: {{impact|being assessed}}.\n"
        "MI owner: {{owner}}. Next update by {{next_update}}."},
    "warroom.update": {"label": "War room · update", "text":
        "{{heading}} · {{number}} · P{{priority}} · {{time}}\n"
        "Status: {{stage}} · {{elapsed_min}} min since detection · owner {{owner}}\n"
        "Why this update: {{reason}}\n"
        "Current understanding: {{understanding}} (confidence {{confidence}})\n"
        "Ruled out: {{ruled_out}}\n"
        "Changes worth a look: {{suspicious_changes}}\n"
        "Signals: {{signals}}\n"
        "Done: {{done}}\n"
        "In flight: {{in_flight}}\n"
        "Decisions: {{decisions}}\n"
        "Open questions: {{open_questions}}\n"
        "Next: {{next_step}}. Next update by {{next_update}} or at the next milestone."},
    "exec.update": {"label": "Executive · update", "text":
        "{{heading}}: {{title}} ({{number}}, P{{priority}})\n"
        "Status: {{stage}}.\n"
        "Impacted: {{services}}.\n"
        "Business impact: {{impact|being assessed}}.\n"
        "From the business: {{business_notes}}.\n"
        "Cause: {{cause|under investigation; all relevant teams engaged}}.\n"
        "Next steps: {{next_step}}.\n"
        "Expected restoration: {{eta}}. Next update by {{next_update}}."},
    "warroom.resolved": {"label": "War room · resolved", "text":
        "✅ Resolved · {{number}} · P{{priority}} · {{time}}\n"
        "Resolved after {{resolved_after_min}} min. Cause: {{cause|see the RCA}}.\n"
        "{{fix_evidence}}\n"
        "Next: RCA draft and problem record; post-incident review to be scheduled."},
    "exec.resolved": {"label": "Executive · resolved", "text":
        "✅ Resolved: {{title}} ({{number}}, P{{priority}})\n"
        "Service restored at {{time}}, {{resolved_after_min}} minutes after detection.\n"
        "Impacted: {{services}}.\n"
        "Business impact: {{impact|none reported}}.\n"
        "Cause: {{cause|under analysis}}.\n"
        "A root-cause report follows."},
    "exec.rca": {"label": "Executive · RCA draft", "text":
        "📄 Root-cause analysis draft · {{title}} ({{number}})\n"
        "Cause: {{cause|to be confirmed by the problem owner}}.\n"
        "Duration: {{resolved_after_min}} minutes.\n"
        "Impacted: {{services}}.\n"
        "Preventive actions proposed: {{preventive_actions|none yet}}.\n"
        "Problem record: {{problem}}.\n"
        "Report: {{report_link}}"},
}

_PH = re.compile(r"\{\{\s*([a-z_]+)\s*(?:\|([^}]*))?\}\}")
_ready = False


def _init() -> None:
    global _ready
    if not _ready:
        db.q(SQL)
        _ready = True


def render(text: str, values: dict) -> tuple[str, str]:
    """(title, body). Lines with an empty placeholder (no |fallback) are dropped."""
    out = []
    for line in text.replace("\r\n", "\n").split("\n"):
        drop = False

        def sub(m: re.Match) -> str:
            nonlocal drop
            v = values.get(m.group(1))
            v = "" if v is None else str(v).strip()
            if not v:
                if m.group(2) is not None:
                    return m.group(2).strip()
                drop = True
            return v
        new = _PH.sub(sub, line)
        if not drop:
            out.append(new.rstrip())
    while out and not out[0].strip():
        out.pop(0)
    title = out[0] if out else ""
    body = "\n".join(out[1:]).strip()
    return title, body


def unknown(text: str) -> list[str]:
    return sorted({m.group(1) for m in _PH.finditer(text or "") if m.group(1) not in VARS})


def get(key: str) -> dict:
    """{key, label, text, enabled, default, custom}."""
    if key not in DEFAULTS:
        raise KeyError(key)
    _init()
    r = db.q1("SELECT text, enabled, updated_by, updated_at FROM mi_comms_template WHERE key=%s", (key,))
    d = DEFAULTS[key]
    return {"key": key, "label": d["label"], "text": r["text"] if r else d["text"], "enabled": r["enabled"] if r else True,
            "default": d["text"], "custom": bool(r), "updated_by": (r or {}).get("updated_by"),
            "updated_at": r["updated_at"].isoformat() if r and r.get("updated_at") else None}


def listing() -> list[dict]:
    return [get(k) for k in DEFAULTS]


def save(key: str, text: str, enabled: bool, by: str) -> dict:
    if key not in DEFAULTS:
        raise KeyError(key)
    bad = unknown(text)
    if bad:
        raise ValueError("unknown placeholder(s): " + ", ".join("{{" + b + "}}" for b in bad))
    if not render(text, {k: "x" for k in VARS})[0]:
        raise ValueError("the first line (the title) is empty")
    _init()
    db.q("INSERT INTO mi_comms_template (key, text, enabled, updated_by) VALUES (%s,%s,%s,%s) ON CONFLICT (key) DO UPDATE "
         "SET text=EXCLUDED.text, enabled=EXCLUDED.enabled, updated_by=EXCLUDED.updated_by, updated_at=now()",
         (key, text.strip(), bool(enabled), by))
    from mi import runtime
    runtime.audit(by, "comms", key, "template saved" + ("" if enabled else " (off)"))
    return get(key)


def reset(key: str, by: str) -> dict:
    _init()
    db.q("DELETE FROM mi_comms_template WHERE key=%s", (key,))
    from mi import runtime
    runtime.audit(by, "comms", key, "template reset to default")
    return get(key)


def message(key: str, values: dict) -> tuple[str, str] | None:
    """Rendered (title, body) of a template, or None when it is switched off."""
    t = get(key)
    if not t["enabled"]:
        return None
    return render(t["text"], values)
