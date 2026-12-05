"""MIM Commander (single SPOC): triage graph + merge of LOB/runbook findings. LangGraph.

Decisions are structured and deterministic in rules mode; with LLM_MODE=live the narrative text comes from
your LiteLLM server (alias mi-reasoning). Evidence references are always attached.
"""
from __future__ import annotations

from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from mi.clients import llm
from mi.tools import registry

AGENT = "agent-commander"


class Triage(TypedDict, total=False):
    number: str
    incident: dict
    ci: str
    service: str
    impacted_cis: list[str]
    impacted_services: list[str]
    alerts: list[dict]
    similar: dict
    kb: list[dict]
    lobs: list[str]
    agent_reasons: dict
    allowed: dict | None
    recommend_mi: bool
    narrative: str
    evidence: list[str]


def _t(tool: str, args: dict, number: str) -> Any:
    return registry.call(AGENT, tool, args, incident=number)


def load(s: Triage) -> Triage:
    inc = _t("sn.incident.get", {"number": s["number"]}, s["number"]) or {}
    return {"incident": inc, "ci": inc.get("cmdb_ci", ""), "service": inc.get("business_service", "")}


def impact(s: Triage) -> Triage:
    rels = _t("sn.cmdb.relationships", {"ci": s["ci"]}, s["number"])["relationships"] if s["ci"] else []
    cis = {s["ci"]} if s["ci"] else set()
    services = {s["service"]} if s["service"] else set()
    for r in rels:
        for name in (r["parent"], r["child"]):
            (services if name and name[0].isupper() else cis).add(name)
    # second hop for services that depend on the impacted CIs (e.g. Salesforce → SAP order integration)
    for ci in list(cis):
        if ci == s["ci"]:
            continue
        for r in _t("sn.cmdb.relationships", {"ci": ci}, s["number"])["relationships"]:
            if r["parent"] and r["parent"][0].isupper():
                services.add(r["parent"])
    return {"impacted_cis": sorted(c for c in cis if c), "impacted_services": sorted(x for x in services if x)}


def alerts(s: Triage) -> Triage:
    res = _t("opsramp.alerts", {"minutes": 60}, s["number"])["alerts"]
    related = [a for a in res if a["resource"] in s["impacted_cis"] or a["app"] in s["impacted_services"]]
    return {"alerts": related or res[:10]}


def history(s: Triage) -> Triage:
    symptoms = " ".join([s["incident"].get("short_description", "")] + [a["subject"] for a in s["alerts"][:5]])
    return {"similar": _t("sn.history.similar", {"ci": s["ci"]}, s["number"]),
            "kb": _t("kb.search", {"q": symptoms}, s["number"])["results"]}


def decide(s: Triage) -> Triage:
    """Pick investigating agents from the registry by their triggers (keywords, services, rule-out on every P1),
    limited to the agents enabled in the active workflow definition."""
    from mi.agents import registry as agent_registry
    text = " ".join(s["impacted_cis"] + s["impacted_services"] + [str(s["incident"].get("short_description", ""))]
                    + [f"{a.get('resource') or ''} {a.get('subject') or ''}" for a in s["alerts"]])
    p1 = str(s["incident"].get("priority", "")).startswith("1")
    allowed = s.get("allowed")
    picked = agent_registry.select(text, s["impacted_services"], p1)
    if allowed is not None:
        picked = [a for a in picked if allowed.get(a["id"], allowed.get("__default__", True))]
    if not picked:
        fallback = [a["id"] for a in agent_registry.agents(include_disabled=False)
                    if allowed is None or allowed.get(a["id"], allowed.get("__default__", True))][:1]
        picked = [{"id": f, "why": "no trigger matched: default agent"} for f in fallback]
    crit = [a for a in s["alerts"] if a["state"] == "CRITICAL"]
    return {"lobs": [a["id"] for a in picked], "agent_reasons": {a["id"]: a["why"] for a in picked},
            "recommend_mi": p1 or len(crit) >= 2,
            "evidence": [f"alert:{a['id']}" for a in crit[:5]] + [f"inc:{i['number']}" for i in s["similar"]["incidents"][:2]]}


def narrate(s: Triage) -> Triage:
    crit = [a for a in s["alerts"] if a["state"] == "CRITICAL"]
    sim = s["similar"]["incidents"]
    template = (f"{s['incident'].get('short_description', 'Incident')} affects {', '.join(s['impacted_services']) or s['service']}. "
                f"{len(crit)} critical alerts correlate ({', '.join(sorted({a['subject'].split(' on ')[0] for a in crit})[:4])}). "
                + (f"Similar past major incident: {sim[0]['number']} ({sim[0]['short_description']}). " if sim else "")
                + ("Recommend declaring a Major Incident." if s["recommend_mi"] else "Monitoring; MI criteria not met."))
    text = llm.complete("reasoning", "You are the IT Major Incident Commander. Write 3 factual sentences. "
                        "Only use the facts given. No speculation.", template) or template
    return {"narrative": text}


_g = StateGraph(Triage)
for name, fn in (("load", load), ("impact", impact), ("alerts", alerts), ("history", history),
                 ("decide", decide), ("narrate", narrate)):
    _g.add_node(name, fn)
_g.add_edge(START, "load")
for a, b in (("load", "impact"), ("impact", "alerts"), ("alerts", "history"), ("history", "decide"),
             ("decide", "narrate"), ("narrate", END)):
    _g.add_edge(a, b)
TRIAGE = _g.compile()


def triage(number: str, allowed: dict | None = None) -> dict:
    out = TRIAGE.invoke({"number": number, "allowed": allowed})
    out.pop("incident", None)
    return dict(out)


def merge(findings: list[dict], runbook: dict) -> dict:
    """Combine LOB findings and the runbook agent's diagnosis into one working hypothesis."""
    causes = sorted([f for f in findings if f.get("status") == "root_cause"], key=lambda f: -f.get("confidence", 0))
    ruled_out = [f for f in findings if f.get("status") == "ruled_out"]
    best = causes[0] if causes else None
    conf = max([best["confidence"]] if best else [0.0])
    if runbook.get("applies"):
        conf = min(0.97, max(conf, runbook.get("confidence", 0)) + 0.05)
    hypothesis = (best["hypothesis"] if best else runbook["diagnosis"] if runbook.get("applies")
                  else "Root cause not yet identified: no LOB agent found a cause and no runbook matched")
    evidence = (best.get("evidence", []) if best else []) + runbook.get("evidence", [])
    return {"hypothesis": hypothesis, "confidence": round(conf, 2), "evidence": evidence[:10],
            "ruled_out": [{"lob": f["lob"], "why": f["hypothesis"]} for f in ruled_out],
            "remediation": runbook.get("remediation", []) if runbook.get("applies") else [],
            "runbook": runbook.get("runbook_id")}
