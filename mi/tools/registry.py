"""Governed tool plane (milestone 1): every agent tool call goes through `call()`, which checks the
policy (agent allow-list + tier), runs the tool and writes the audit ledger.

Milestone 3 moves these tools behind the ContextForge MCP gateway with OPA (docs/01 §3); names stay the same.
Write actions (tier >= 2) are NOT callable by agents: only the deterministic Executor runs them, after approval.
"""
from __future__ import annotations

import time
from typing import Any, Callable

from mi import db, knowledge
from mi.clients.lab import SapLab, SfdcLab, trust_status
from mi.clients.opsramp import OpsRamp
from mi.clients.servicenow import ServiceNow


class ToolDenied(Exception):
    pass


def _sn() -> ServiceNow:
    return ServiceNow()


def _alerts(args: dict) -> dict:
    minutes = int(args.get("minutes", 30))
    import datetime as dt
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S 0000")
    qs = f"startDate:{since}"
    if args.get("states"):
        qs += f"+states:{args['states']}"
    res = OpsRamp().search(qs)["results"]
    if args.get("lob"):
        res = [a for a in res if (a.get("tags") or {}).get("lob") == args["lob"]]
    return {"count": len(res), "alerts": [{"id": a["id"], "subject": a["subject"], "state": a["currentState"],
                                           "resource": (a.get("resource") or {}).get("name"), "app": a.get("app"),
                                           "lob": (a.get("tags") or {}).get("lob"), "description": a.get("description")}
                                          for a in res][:50]}


def _recent_changes(args: dict) -> dict:
    ci = args["ci"]
    rows = _sn().query("change_request", f"cmdb_ci={ci}^ORDERBYDESCsys_updated_on", limit=10)
    return {"ci": ci, "changes": [{"number": r.get("number"), "short_description": r.get("short_description"),
                                   "state": r.get("state"), "end_date": r.get("end_date")} for r in rows]}


def _relationships(args: dict) -> dict:
    ci = args["ci"]
    rows = _sn().query("cmdb_rel_ci", f"parent={ci}^ORchild={ci}", limit=50)
    return {"ci": ci, "relationships": [{"parent": r.get("parent"), "child": r.get("child"), "type": r.get("type")}
                                        for r in rows]}


def _similar(args: dict) -> dict:
    ci = args.get("ci", "")
    rows = _sn().query("incident", f"cmdb_ci={ci}^major_incident_state=accepted^active=false", limit=5)
    probs = _sn().query("problem", f"cmdb_ci={ci}^ORcmdb_ci=sap-job-zbill-monthend", limit=5)
    return {"incidents": [{"number": r.get("number"), "short_description": r.get("short_description"),
                           "close_notes": r.get("close_notes")} for r in rows],
            "problems": [{"number": p.get("number"), "short_description": p.get("short_description"),
                          "state": p.get("state"), "open_actions": p.get("u_open_actions")} for p in probs]}


def _sw():
    from mi.clients.solarwinds import SolarWinds
    return SolarWinds()


SAP, SF = SapLab, SfdcLab
TOOLS: dict[str, tuple[int, Callable[[dict], Any], str]] = {
    "solarwinds.nodes": (0, lambda a: {"nodes": _sw().nodes(bool(a.get("only_problems", True)), a.get("name"))},
                         "SolarWinds: network devices and their status (down, warning, loss, response)"),
    "solarwinds.interfaces": (0, lambda a: {"interfaces": _sw().interfaces(a.get("node"), a.get("busy_pct"))},
                              "SolarWinds: interface status and utilisation"),
    "solarwinds.alerts": (0, lambda a: {"alerts": _sw().alerts()}, "SolarWinds: active alerts"),
    # name: (tier, fn, description)   tier 0 = read-only
    "sn.incident.get": (0, lambda a: _sn().find_one("incident", f"number={a['number']}"), "Read an incident"),
    "sn.change.recent": (0, _recent_changes, "Recent changes on a CI"),
    "sn.cmdb.relationships": (0, _relationships, "CMDB relationships of a CI"),
    "sn.history.similar": (0, _similar, "Similar past major incidents and problems"),
    "opsramp.alerts": (0, _alerts, "OpsRamp alerts (alerts/search)"),
    "kb.search": (0, lambda a: {"results": knowledge.search(a["q"], a.get("type"))}, "Search the knowledge repo"),
    "kb.get": (0, lambda a: {k: v for k, v in (knowledge.get(a["id"]) or {}).items()}, "Get a knowledge doc"),
    "sap.wp.status": (0, lambda a: SAP().get("/basis/sm50/workprocesses"), "SM50 work processes"),
    "sap.enqueue.locks": (0, lambda a: SAP().get("/basis/sm12/locks", table=a.get("table", "VBAK")), "SM12 locks"),
    "sap.job.status": (0, lambda a: SAP().get("/basis/sm37/jobs", name=a.get("name", "ZBILL_MONTHEND")), "SM37 jobs"),
    "sap.dumps.recent": (0, lambda a: SAP().get("/basis/st22/dumps"), "ST22 short dumps"),
    "sap.db.blocking": (0, lambda a: SAP().get("/basis/db/blocking"), "DB blocking sessions"),
    "sap.lab.status": (0, lambda a: SAP().get("/lab/status"), "SAP service health"),
    "sfdc.order.backlog": (0, lambda a: SF().get("/services/data/v64.0/query",
                                                q="SELECT COUNT() FROM Order WHERE Status='Activated' AND SAP_Order_Number__c=null"),
                           "Salesforce orders not yet in SAP"),
    "sfdc.trust.status": (0, lambda a: trust_status(), "Salesforce Trust status (real public API when configured)"),
    "sfdc.lab.status": (0, lambda a: SF().get("/lab/status"), "Salesforce/CPI health"),
    "cpi.failed.messages": (0, lambda a: SF().get("/api/v1/MessageProcessingLogs", **{"$filter": "Status eq 'FAILED'",
                                                                                     "$top": str(a.get("top", 5))}),
                            "CPI failed message processing logs"),
    # ---- write actions: Executor only (never exposed to agents)
    "sap.job.cancel": (3, lambda a: SAP().post(f"/basis/sm37/jobs/{a.get('jobname', 'ZBILL_MONTHEND')}/"
                                               f"{a.get('jobcount', '09020001')}/cancel", {"approval_id": a.get("approval_id")}),
                       "Cancel SAP background job (SM37)"),
    "sap.wp.restart_dialog": (2, lambda a: SAP().post("/basis/sm50/restart-dialog"), "Restart dialog WPs"),
    "sap.job.reschedule": (2, lambda a: SAP().post(f"/basis/sm37/jobs/{a.get('jobname', 'ZBILL_MONTHEND')}/reschedule",
                                                   {k: a[k] for k in ("start", "parallel_tasks", "package_size") if k in a}),
                           "Reschedule SAP job"),
    "cpi.messages.retry": (2, lambda a: SF().post(f"/api/v1/IntegrationRuntimeArtifacts('{a.get('iflow', 'SFDC_Order_to_S4')}')/restart"),
                           "Restart iFlow and reprocess failed messages"),
}

READ = [n for n, (tier, _, _) in TOOLS.items() if tier == 0]
POLICY: dict[str, list[str]] = {
    "agent-commander": READ,
    "agent-runbook": READ,
    "agent-summary": READ,
    "agent-rca": READ,
    "agent-scribe": READ,
    "agent-network": ["opsramp.alerts", "solarwinds.nodes", "solarwinds.interfaces", "solarwinds.alerts",
                      "sn.change.recent", "sn.cmdb.relationships"],
    "agent-erp": [t for t in READ if t.split(".")[0] in ("sap", "sfdc", "cpi", "sn", "opsramp", "kb")],
    "agent-network": ["opsramp.alerts", "sn.incident.get", "sn.change.recent", "sn.cmdb.relationships", "kb.search"],
    "agent-security": ["opsramp.alerts", "sn.incident.get", "kb.search"],
    "agent-cloud": ["opsramp.alerts", "sn.incident.get", "sn.change.recent", "sap.wp.status", "sap.lab.status", "kb.search"],
    "svc-executor": list(TOOLS),
}


def call(agent: str, tool: str, args: dict | None = None, incident: str | None = None) -> Any:
    args = args or {}
    if tool not in TOOLS:
        raise ToolDenied(f"unknown tool {tool}")
    tier = TOOLS[tool][0]
    from mi.agents import registry as agent_registry
    policy = POLICY.get(agent)
    reg = agent_registry.tool_policy(agent)
    if reg is not None:                      # registered agents: their allow-list in Admin → Agents wins
        policy = reg
    allowed = tool in (policy or []) and (tier == 0 or agent == "svc-executor")
    reason = "allow" if allowed else ("write actions are executor-only" if tier else "tool not in agent allow-list")
    started = time.time()
    try:
        if not allowed:
            raise ToolDenied(f"{agent} may not call {tool}: {reason}")
        return TOOLS[tool][1](args)
    finally:
        db.q("INSERT INTO mi_tool_call (agent, tool, tier, allowed, reason, latency_ms, incident) VALUES (%s,%s,%s,%s,%s,%s,%s)",
             (agent, tool, tier, allowed, reason, int((time.time() - started) * 1000), incident))
