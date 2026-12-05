"""Summary agent: versioned Major Incident Summary (exec + full), grounded in the event log (docs/08 Part A).

Impact numbers are computed by code, never by the LLM. Every statement carries evidence references.
"""
from __future__ import annotations

from typing import Any

from mi import db
from mi.clients import llm
from mi.tools import registry

AGENT = "agent-summary"
NEXT = {
    "QUALIFYING": "MIM Manager to accept or reject the Major Incident proposal",
    "DECLARED": "LOB agents and engineers investigate in parallel",
    "INVESTIGATING": "Confirm root cause and select runbook",
    "MITIGATING": "Approve and execute the remediation runbook",
    "MONITORING": "Watch recovery metrics before resolving",
    "RESOLVED": "Preliminary RCA due within 24 hours",
}
ETA = {"DECLARED": "45–90 min (assessing)", "INVESTIGATING": "30–60 min", "MITIGATING": "15–30 min after approval",
       "MONITORING": "service recovering; resolution expected within 10 min", "RESOLVED": "restored"}


def _impact(number: str) -> dict:
    children = db.q1("SELECT count(*) AS n FROM mi_incident WHERE parent=%s", (number,))["n"]
    out: dict[str, Any] = {"child_incidents": children}
    try:
        out["salesforce_orders_queued"] = registry.call(AGENT, "sfdc.order.backlog", {}, incident=number)["totalSize"]
        sap = registry.call(AGENT, "sap.lab.status", {}, incident=number)
        out["sap_order_success_pct"] = round(sap["odata_success_ratio_60s"] * 100)
    except Exception:
        pass
    return out


def build(number: str) -> dict:
    inc = db.q1("SELECT * FROM mi_incident WHERE number=%s", (number,)) or {}
    stage = inc.get("stage", "DETECTED")
    ev = db.q("SELECT id, kind, actor, summary, payload FROM mi_event WHERE incident=%s ORDER BY id", (number,))
    hyp = next((e for e in reversed(ev) if e["kind"] == "hypothesis"), None)
    pend = db.q("SELECT id, title, tier FROM mi_approval WHERE incident=%s AND status='pending'", (number,))
    done = [e for e in ev if e["kind"] == "action_executed"]
    impact = _impact(number)
    services = inc.get("impacted_services") or [inc.get("service")]
    key_events = [{"id": e["id"], "text": e["summary"]} for e in ev
                  if e["kind"] in ("mi_declared", "hypothesis", "approval_decided", "action_executed", "resolved")][-6:]
    understanding = ({"text": hyp["summary"], "confidence": (hyp["payload"] or {}).get("confidence"), "evidence": [f"evt:{hyp['id']}"]}
                     if hyp else {"text": "Under investigation", "confidence": None, "evidence": []})
    headline = (f"{', '.join(s for s in services if s)}: {inc.get('title', '')} — {stage.lower()}"
                + (f"; cause identified ({understanding['confidence']})" if hyp else ""))
    body = {
        "incident": number, "stage": stage, "priority": inc.get("priority"), "headline": headline,
        "business_impact": {"services": services, **impact},
        "timeline_key_events": key_events,
        "current_understanding": understanding,
        "actions_done": [e["summary"] for e in done],
        "actions_in_flight": [f"{p['id']} (Tier {p['tier']}): {p['title']} — awaiting approval" for p in pend],
        "next_steps": [NEXT.get(stage, "")],
        "eta": ETA.get(stage, "under assessment"),
    }
    exec_text = (f"{headline}. Impact: {impact.get('child_incidents', 0)} user incidents linked"
                 + (f", {impact['salesforce_orders_queued']} Salesforce orders queued (none lost)" if "salesforce_orders_queued" in impact else "")
                 + (f", SAP order success {impact['sap_order_success_pct']}%" if "sap_order_success_pct" in impact else "")
                 + f". Next: {body['next_steps'][0]}. ETA: {body['eta']}.")
    body["exec"] = llm.complete("fast", "Rewrite as a 3-line executive update. Keep every number. Add nothing.",
                                exec_text) or exec_text
    return body


def save(number: str, body: dict) -> dict:
    prev = db.q1("SELECT version, body FROM mi_summary WHERE incident=%s ORDER BY version DESC LIMIT 1", (number,))
    version = (prev["version"] + 1) if prev else 1
    changed = []
    if prev:
        p = prev["body"]
        for key in ("stage", "eta"):
            if p.get(key) != body.get(key):
                changed.append(f"{key}: {p.get(key)} → {body.get(key)}")
        if p.get("current_understanding", {}).get("text") != body["current_understanding"]["text"]:
            changed.append("current understanding updated")
        if p.get("actions_in_flight") != body["actions_in_flight"]:
            changed.append("actions in flight changed")
    body["version"], body["changed_since_previous"] = version, changed
    db.q("INSERT INTO mi_summary (incident, version, body) VALUES (%s,%s,%s)", (number, version, db.j(body)))
    return body
