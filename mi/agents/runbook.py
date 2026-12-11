"""Runbook agent: find the matching runbook, run its READ-ONLY diagnostic steps, interpret the output,
and propose the remediation steps (with tiers) from the runbook front-matter. LangGraph."""
from __future__ import annotations

from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from mi import knowledge
from mi.tools import registry

AGENT = "agent-runbook"


class RB(TypedDict, total=False):
    number: str
    symptoms: str
    runbook_id: str | None
    doc: dict
    results: list[dict]
    applies: bool
    confidence: float
    diagnosis: str
    evidence: list[str]
    remediation: list[dict]


def _interpret(action: str, out: Any) -> tuple[bool, str]:
    """Deterministic interpretation of the diagnostic output (the runbook's 'interpret' hint)."""
    if action == "sap.wp.status":
        d = out["dialog"]
        return d["busy_ratio"] >= 0.95, f"SM50: {d['busy']}/{d['total']} dialog WPs busy, {d['waiting_on_enqueue']} waiting on enqueue"
    if action == "sap.enqueue.locks":
        return out["entries"] > 500, f"SM12: {out['entries']} {out['table']} lock entries, top owner {out['top_owner']}"
    if action == "sap.job.status":
        jobs = out.get("jobs", [])
        j = jobs[0] if jobs else {}
        bad = j.get("status") == "active" and int(j.get("parallel_tasks", 0)) > 8
        return bad, (f"SM37: {j.get('jobname')} {j.get('status')} with {j.get('parallel_tasks')} parallel tasks"
                     if j else "SM37: job not found")
    if action == "sap.db.blocking":
        b = out.get("blocking", [])
        return bool(b), (f"DB: {b[0]['blocker']} ({b[0]['blocker_sessions']} sessions) blocks {b[0]['waiters']}"
                         if b else "DB: no blocking sessions")
    if action == "cpi.failed.messages":
        res = out["d"]["results"]
        return bool(res), (f"CPI: {out['d']['__count']} failed messages; latest: {res[0].get('_error') or res[0].get('CustomStatus')}"
                           if res else "CPI: no failed messages")
    if action == "host.service.status":
        st = out.get("hosts") or {}
        bad = [f"{h} {v}" for h, v in st.items() if v != "running"]
        return bool(bad), (f"{out.get('service')}: {', '.join(bad)}" if bad else f"{out.get('service')} running on all {len(st)} host(s)") + (
            f" ({out['error']})" if out.get("error") else "")
    if action == "lab.linux.health":
        bad = [h for h, ok in (out.get("hosts") or {}).items() if not ok]
        return bool(bad), (f"{len(bad)}/{out.get('total', 0)} host(s) failing their health check: {', '.join(bad)}"
                           if bad else f"all {out.get('total', 0)} host(s) healthy")
    if action == "opsramp.alerts":
        return bool(out.get("count")), f"{out.get('count', 0)} matching alert(s)" + (
            f": {out['alerts'][0]['subject']}" if out.get("alerts") else "")
    return False, str(out)[:160]


DOWN = r"(?:is\s+)?(?:down|stopped|not running|not responding|failed|crash(?:ed|ing)?|unavailable|dead)"


def slots(number: str, text: str) -> dict:
    """What the incident names: its CIs (scope), the service, the hosts. Hosts are Admin → Hosts names (or their CI)
    found in the text or on the incident; the service is one a runbook or AWX template knows, else '<word> down'."""
    import re

    from mi import db, runbook_index
    row = db.q1("SELECT impacted_cis, ci FROM mi_incident WHERE number=%s", (number,)) or {}
    scope = sorted(set(row.get("impacted_cis") or []) | ({row["ci"]} if row.get("ci") else set()))
    low = (text or "").lower()
    hosts = []
    for h in db.q("SELECT name, ci FROM mi_rem_host"):
        names = {h["name"].lower()} | ({h["ci"].lower()} if h.get("ci") else set())
        if any(re.search(rf"(?<![\w.-]){re.escape(n)}(?![\w-])", low) for n in names) or names & {c.lower() for c in scope}:
            hosts.append(h["name"])
    service = None
    known = runbook_index.known_services()
    for sv in sorted(known, key=len, reverse=True):
        if re.search(rf"(?<![\w.-]){re.escape(sv)}(?![\w-])", low):
            service = sv
            break
    if not service:
        m = re.search(rf"\b([a-z][a-z0-9@._-]{{1,40}})\s+(?:service\s+)?{DOWN}", low)
        if m and m.group(1) not in ("service", "server", "host", "system", "site", "application", "app", "the"):
            service = m.group(1)
    return {"scope": scope, "service": service, "hosts": hosts}


def find(s: RB) -> RB:
    """Indexed search (structured fields, then full text), accepted only if the runbook covers one of this incident's
    CIs: a runbook for another system must never be run (or proposed) for this incident, even when that other system
    is also down. No written runbook: a proposal from the AWX catalog when the service and hosts are known."""
    sl = slots(s["number"], s["symptoms"])
    res = registry.call(AGENT, "runbook.search", {"q": s["symptoms"], "cis": sl["scope"], "service": sl["service"],
                                                  "hosts": sl["hosts"]}, incident=s["number"])
    scope = set(sl["scope"])
    named = set(sl["hosts"])
    for h in res.get("results") or []:
        doc = knowledge.get(h["id"]) or {}
        if named and h.get("hosts") and not named & set(h["hosts"]):
            continue                                   # written for other hosts than the ones this incident names
        if sl["service"] and h.get("services") and sl["service"] not in h["services"]:
            continue                                   # written for other services than the one this incident names
        if not doc.get("cis") or not scope or scope & set(doc["cis"]):
            return {"runbook_id": h["id"], "doc": doc}
    if sl["service"] and sl["hosts"]:
        res = registry.call(AGENT, "awx.catalog.propose", {"service": sl["service"], "hosts": sl["hosts"], "incident": s["number"]},
                            incident=s["number"])
        if res.get("runbook_id"):
            return {"runbook_id": res["runbook_id"], "doc": knowledge.get(res["runbook_id"]) or {}}
    return {"runbook_id": None, "doc": {}}


def diagnose(s: RB) -> RB:
    results = []
    for step in (s["doc"] or {}).get("diagnostics", []):
        try:
            out = registry.call(AGENT, step["action"], step.get("params") or {}, incident=s["number"])
            hit, text = _interpret(step["action"], out)
        except Exception as exc:
            hit, text = False, f"diagnostic failed: {exc}"
        results.append({"id": step["id"], "name": step["name"], "action": step["action"], "positive": hit, "result": text})
    return {"results": results}


def conclude(s: RB) -> RB:
    res = s.get("results", [])
    if not res:
        return {"applies": False, "confidence": 0.0, "diagnosis": "No matching runbook", "evidence": [], "remediation": []}
    pos = [r for r in res if r["positive"]]
    doc = s["doc"]
    need = int(doc["min_positive"]) if str(doc.get("min_positive", "")).isdigit() else max(2, len(res) - 2)
    applies = len(pos) >= min(need, len(res)) and bool(pos)
    remediation = [{"id": r["id"], "name": r["name"], "action": r["action"], "tier": int(r.get("tier", 2)),
                    "params": r.get("params") or {}, "preconditions": r.get("preconditions", []),
                    "rollback": r.get("rollback", "")} for r in doc.get("remediation", [])] if applies else []
    return {"applies": applies, "confidence": round(0.5 + 0.5 * len(pos) / len(res), 2),
            "diagnosis": f"{doc.get('title')} ({len(pos)}/{len(res)} diagnostics positive)" if applies else
                         f"{doc.get('title')} does not match ({len(pos)}/{len(res)} positive)",
            "evidence": [f"{s['runbook_id']}:{r['id']} {r['result']}" for r in res],
            "remediation": remediation}


_g = StateGraph(RB)
_g.add_node("find", find)
_g.add_node("diagnose", diagnose)
_g.add_node("conclude", conclude)
_g.add_edge(START, "find")
_g.add_edge("find", "diagnose")
_g.add_edge("diagnose", "conclude")
_g.add_edge("conclude", END)
GRAPH = _g.compile()


def run(number: str, symptoms: str) -> dict:
    out = GRAPH.invoke({"number": number, "symptoms": symptoms})
    out.pop("doc", None)
    return dict(out)
