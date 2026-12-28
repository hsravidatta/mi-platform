"""Governed tool plane (milestone 1): every agent tool call goes through `call()`, which checks the
policy (agent allow-list + tier), runs the tool and writes the audit ledger.

Milestone 3 moves these tools behind the ContextForge MCP gateway with OPA (docs/01 §3); names stay the same.
Write actions (tier >= 2) are NOT callable by agents: only the deterministic Executor runs them, after approval.
"""
from __future__ import annotations

import time
from typing import Any, Callable

from mi import db, knowledge
from mi.clients.lab import SapLab, SfdcLab
from mi.clients.observability import AppDynamics, Dynatrace, Splunk
from mi.config import settings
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
    if args.get("rule"):
        res = [a for a in res if (a.get("tags") or {}).get("rule") == args["rule"] and a.get("currentState") != "OK"]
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


def _changes_window(args: dict) -> dict:
    """Changes on any of the given CIs that were open, implemented or closed in the window before the incident."""
    cis = [c for c in args.get("cis", []) if c][:25]
    hours = int(args.get("hours", 72))
    if not cis:
        return {"changes": []}
    q = (f"cmdb_ciIN{','.join(cis)}^sys_updated_on>=javascript:gs.hoursAgoStart({hours})"
         if settings.itsm_adapter == "pdi" else f"cmdb_ciIN{','.join(cis)}")
    rows = _sn().query("change_request", q + "^ORDERBYDESCsys_updated_on", limit=50)
    if settings.itsm_adapter != "pdi":         # the emulator has no gs.hoursAgoStart: apply the window here
        import datetime as dt
        lim = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
        rows = [r for r in rows if max(str(r.get(k) or "") for k in ("end_date", "start_date", "sys_updated_on")) >= lim]
    return {"changes": [{"number": r.get("number"), "short_description": r.get("short_description"), "ci": r.get("cmdb_ci"),
                         "type": r.get("type"), "state": r.get("state"), "start": r.get("start_date"), "end": r.get("end_date"),
                         "created": r.get("sys_created_on"), "assignment_group": r.get("assignment_group")} for r in rows[:30]]}


def _problems_open(args: dict) -> dict:
    cis = [c for c in args.get("cis", []) if c][:25]
    svcs = [c for c in args.get("services", []) if c][:10]
    scope = "^OR".join([f"cmdb_ciIN{','.join(cis)}"] * bool(cis) + [f"business_serviceIN{','.join(svcs)}"] * bool(svcs))
    rows = _sn().query("problem", "stateNOT IN106,107" + (f"^{scope}" if scope else ""), limit=20)
    return {"problems": [{"number": r.get("number"), "short_description": r.get("short_description"), "ci": r.get("cmdb_ci"),
                          "state": r.get("state"), "known_error": str(r.get("known_error", "")).lower() == "true",
                          "workaround": r.get("workaround")} for r in rows]}


def _itom_alerts(args: dict) -> dict:
    cis = [c for c in args.get("cis", []) if c][:25]
    q = "state!=Closed" + (f"^cmdb_ciIN{','.join(cis)}^ORnodeIN{','.join(cis)}" if cis else "")
    rows = _sn().query("em_alert", q + "^ORDERBYDESCsys_updated_on", limit=50)
    return {"alerts": [{"number": r.get("number"), "source": r.get("source"), "node": r.get("node"), "ci": r.get("cmdb_ci"),
                        "type": r.get("type"), "severity": r.get("severity"), "state": r.get("state"),
                        "description": r.get("description")} for r in rows]}


def _splunk(args: dict) -> dict:
    parts = [f"index={settings.splunk_index}"]
    if args.get("host"):
        parts.append(f'host="{args["host"]}"')
    if args.get("app"):
        parts.append(f'app="{args["app"]}"')
    parts.append(args.get("terms", "error OR fail* OR timeout"))
    return {"query": " ".join(parts), "events": Splunk().search(" ".join(parts), f"-{int(args.get('minutes', 60))}m",
                                                                int(args.get("limit", 20)))}


SAP, SF = SapLab, SfdcLab
def _runbook_search(a: dict) -> dict:
    import time as _t

    from mi import runbook_index
    t0 = _t.time()
    hits = runbook_index.search(a.get("q", ""), a.get("cis"), a.get("service"), a.get("hosts"), int(a.get("limit", 5)))
    return {"results": hits, "service": a.get("service"), "hosts": a.get("hosts"), "ms": round((_t.time() - t0) * 1000, 1)}


def _catalog_search(a: dict) -> dict:
    from mi import awx_catalog
    return {"results": awx_catalog.search(a.get("q", ""), a.get("action"), a.get("os"), a.get("service"), int(a.get("limit", 10)))}


def _catalog_propose(a: dict) -> dict:
    from mi import catalog_runbook
    doc, why = catalog_runbook.propose(a.get("incident") or "", a.get("service") or "", list(a.get("hosts") or []))
    return {"runbook_id": doc["id"] if doc else None, "why": why, "template": (doc or {}).get("awx_template")}


TOOLS: dict[str, tuple[int, Callable[[dict], Any], str]] = {
    # name: (tier, fn, description)   tier 0 = read-only
    "sn.incident.get": (0, lambda a: _sn().find_one("incident", f"number={a['number']}"), "Read an incident"),
    "sn.change.recent": (0, _recent_changes, "Recent changes on a CI"),
    "sn.cmdb.relationships": (0, _relationships, "CMDB relationships of a CI"),
    "sn.history.similar": (0, _similar, "Similar past major incidents and problems"),
    "opsramp.alerts": (0, _alerts, "OpsRamp alerts (alerts/search)"),
    "sn.change.window": (0, _changes_window, "Changes on given CIs in the hours before the incident"),
    "sn.problem.open": (0, _problems_open, "Open problems / known errors on CIs or services"),
    "sn.itom.alerts": (0, _itom_alerts, "ServiceNow ITOM Health (Event Management) alerts"),
    "dynatrace.problems": (0, lambda a: {"problems": Dynatrace().problems(int(a.get("minutes", 120)))},
                           "Dynatrace open problems with root-cause entity"),
    "appd.violations": (0, lambda a: {"violations": AppDynamics().violations(a.get("app"), int(a.get("minutes", 60)))},
                        "AppDynamics health-rule violations"),
    "splunk.search": (0, _splunk, "Splunk log search (errors on a host or app)"),
    "kb.search": (0, lambda a: {"results": knowledge.search(a["q"], a.get("type"))}, "Search the knowledge repo"),
    "runbook.search": (0, _runbook_search, "Indexed runbook search: incident CIs, service, hosts, then full text"),
    "awx.catalog.search": (0, _catalog_search, "Search the local AWX job template catalog (action, OS, service, text)"),
    "awx.catalog.propose": (0, _catalog_propose, "A runbook from the AWX catalog for '<service> down on <hosts>'"),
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
    "sfdc.lab.status": (0, lambda a: SF().get("/lab/status"), "Salesforce/CPI health"),
    "kb.ask": (0, lambda a: __import__("mi.knowledge_sources", fromlist=["x"]).search(str(a.get("q") or ""), a.get("top_k")),
               "Knowledge from the RAG agent (cited passages)"),
    "host.service.status": (0, lambda a: __import__("mi.remediation", fromlist=["x"]).service_status(
        list(a.get("hosts") or []), str(a.get("service") or "")),
        "Is a service running on these hosts? (read-only AWX 'Check service' job)"),
    "lab.linux.health": (0, lambda a: __import__("mi.remediation", fromlist=["x"]).lab_health(a.get("ci", "lab-orders-api")),
                         "Health of the hosts running a lab service (their health URLs)"),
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
    # host actions exist only through AWX (Admin → Remediation maps them to job templates)
    "linux.service.restart": (2, lambda a: {"ran": False, "error": "linux.service.restart runs only through AWX: map it "
                                                                    "in Admin → Remediation → Actions"}, "Restart a Linux service (AWX)"),
    "windows.service.restart": (2, lambda a: {"ran": False, "error": "windows.service.restart runs only through AWX: map "
                                                                      "it in Admin → Remediation → Actions"}, "Restart a Windows service (AWX)"),
    "cpi.messages.retry": (2, lambda a: SF().post(f"/api/v1/IntegrationRuntimeArtifacts('{a.get('iflow', 'SFDC_Order_to_S4')}')/restart"),
                           "Restart iFlow and reprocess failed messages"),
}

READ = [n for n, (tier, _, _) in TOOLS.items() if tier == 0]
OBS = ["opsramp.alerts", "dynatrace.problems", "appd.violations", "splunk.search", "sn.itom.alerts"]
POLICY: dict[str, list[str]] = {
    "agent-commander": READ,
    "agent-context": READ,
    "agent-runbook": READ,
    "agent-summary": READ,
    "agent-comms": READ,
    "agent-rca": READ,
    "agent-scribe": READ,
    "agent-erp": [t for t in READ if t.split(".")[0] in ("sap", "sfdc", "cpi", "sn", "kb")] + OBS,
    "agent-network": OBS + ["sn.incident.get", "sn.change.recent", "sn.change.window", "sn.cmdb.relationships", "kb.search"],
    "agent-security": OBS + ["sn.incident.get", "kb.search"],
    "agent-cloud": OBS + ["sn.incident.get", "sn.change.recent", "sap.wp.status", "sap.lab.status", "kb.search"],
    "svc-executor": list(TOOLS),
}


def call(agent: str, tool: str, args: dict | None = None, incident: str | None = None) -> Any:
    """Built-in tools and catalog tools (Admin → Tools: HTTP and MCP, always read-only). Allowed when the tool is in
    the agent's allow-list, or granted to the agent for this incident by the workflow step it is running."""
    from mi import tool_catalog
    args = args or {}
    custom = None
    if tool in TOOLS:
        tier, fn = TOOLS[tool][0], TOOLS[tool][1]
    else:
        custom = tool_catalog.get(tool)
        if not custom or not custom["enabled"]:
            db.q("INSERT INTO mi_tool_call (agent, tool, tier, allowed, reason, latency_ms, incident) VALUES (%s,%s,0,false,%s,0,%s)",
                 (agent, tool[:120], "unknown or disabled tool", incident))
            raise ToolDenied(f"unknown tool {tool}")
        tier, fn = 0, (lambda a: tool_catalog.execute(tool, a))
    from mi.agents import registry as agent_registry
    policy = POLICY.get(agent)
    reg = agent_registry.tool_policy(agent)
    if reg is not None:                      # registered agents: their allow-list in Admin → Agents wins
        policy = reg
    if custom is not None and reg is None and agent != "svc-executor":
        policy = [t for t in (policy or []) if t in TOOLS]   # platform agents get catalog tools only by a grant
    grants = tool_catalog.granted(incident, agent) if tier == 0 and tool not in (policy or []) else {}
    allowed = (tool in (policy or []) or tool in grants) and (tier == 0 or agent == "svc-executor")
    reason = ("allow" if tool in (policy or []) else f"granted by step {grants[tool]}") if allowed else (
        "write actions are executor-only" if tier else "tool not in agent allow-list")
    started = time.time()
    preview = None
    try:
        if not allowed:
            raise ToolDenied(f"{agent} may not call {tool}: {reason}")
        try:
            out = fn(args)
        except tool_catalog.ToolError as exc:
            reason = f"allow; tool error: {exc}"[:200]
            raise
        try:                                   # a short preview for the live MI view (AG-UI tool calls)
            import json as _json
            preview = _json.dumps(out, default=str)[:300]
        except Exception:
            preview = None
        return out
    finally:
        db.q("INSERT INTO mi_tool_call (agent, tool, tier, allowed, reason, latency_ms, incident, args, result_preview) "
             "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
             (agent, tool, tier, allowed, reason, int((time.time() - started) * 1000), incident,
              db.j({k: v for k, v in (args or {}).items() if "secret" not in k.lower() and "password" not in k.lower()}),
              preview))
