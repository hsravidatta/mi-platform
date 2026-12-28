"""Agent registry: every investigating agent the MI Commander can call over A2A, wherever it is hosted.

An entry says where the agent lives (A2A URL), how the platform authenticates to it (key sent as X-API-Key), how the
agent authenticates back to the governed tool API (its tool key), which read-only tools it may use, and when the
Commander should engage it (triggers). The four LOB agents are seeded on first start; more are registered in
Admin → Agents (or POST /api/admin/agents). Disabled agents are never called.
"""
from __future__ import annotations

import hmac
import re
import secrets
import time
from typing import Any

import httpx

from mi import db, runtime
from mi.config import settings

SQL = """
CREATE TABLE IF NOT EXISTS mi_agent (
  id TEXT PRIMARY KEY,                       -- short id, e.g. erp, network, messaging
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  functions JSONB NOT NULL DEFAULT '[]',     -- what it does, in plain words (shown on the Agents page)
  owner TEXT NOT NULL DEFAULT '',
  url TEXT NOT NULL,                         -- A2A base URL (agent card at /.well-known/agent-card.json)
  hosting TEXT NOT NULL DEFAULT 'external',  -- platform-repo | external
  repo TEXT,
  enabled BOOLEAN NOT NULL DEFAULT true,
  triggers JSONB NOT NULL DEFAULT '{}',      -- {keywords:[], services:[], on_every_p1:bool, always:bool}
  tools JSONB NOT NULL DEFAULT '[]',         -- read-only tools it may call through /tools/<name>
  timeout_s INT NOT NULL DEFAULT 90,
  a2a_key TEXT,                              -- encrypted: key the platform sends to the agent (X-API-Key)
  tool_key TEXT,                             -- encrypted: key the agent sends to the platform (X-Agent-Key)
  card JSONB,
  card_at TIMESTAMPTZ,
  created_by TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

SEED_VERSION = "0.10"   # bump when the built-in agents' tools or descriptions change: existing rows are updated once
SEED = {
    "erp": dict(name="ERP agent (SAP + Salesforce)", owner="ERP-SAP-Basis", repo="mi-agent-erp",
                description="Investigates SAP S/4HANA, SAP Integration Suite (CPI) and Salesforce order-flow problems.",
                functions=["Dynatrace problems and AppDynamics health-rule violations on SAP and Salesforce services",
                           "Splunk errors from the SAP application servers and the CPI iFlow",
                           "SAP work processes (SM50), enqueue locks (SM12), jobs (SM37), dumps (ST22) when SAP is reachable",
                           "CPI failed messages and the Salesforce order backlog",
                           "Recent ServiceNow changes on SAP CIs",
                           "Returns root cause / ruled out with evidence; proposes (never runs) remediation"],
                triggers={"keywords": ["sap", "s4", "erp", "sfdc", "salesforce", "cpi", "order"], "on_every_p1": False},
                tools=["dynatrace.problems", "appd.violations", "splunk.search", "sap.wp.status", "sap.enqueue.locks",
                       "sap.job.status", "sap.dumps.recent", "sap.db.blocking", "cpi.failed.messages", "sfdc.order.backlog",
                       "sn.change.recent"]),
    "network": dict(name="Network agent", owner="Network-Ops", repo="mi-agent-network",
                    description="Rules network causes in or out: WAN, DNS, proxy, firewall, switches and routers.",
                    functions=["Network device alerts in OpsRamp (where SolarWinds and cloud network data arrive)",
                               "ServiceNow ITOM Health alerts on network CIs",
                               "Dynatrace problems with a network root cause",
                               "Recent network changes and CMDB relationships",
                               "Says why a network signal is or isn't enough to explain the outage"],
                    triggers={"keywords": ["dns", "proxy", "wan", "firewall", "switch", "router", "vpn", "network",
                                           "internet"], "on_every_p1": True},
                    tools=["opsramp.alerts", "sn.itom.alerts", "dynatrace.problems", "sn.change.window",
                           "sn.cmdb.relationships"]),
    "security": dict(name="Security agent", owner="SecOps", repo="mi-agent-security",
                     description="Looks for security signals (EDR, proxy denials, IAM, phishing) and rules security in or out.",
                     functions=["Security alerts in OpsRamp and ServiceNow ITOM Health (EDR, IAM, proxy denials)",
                                "Splunk security-relevant errors (auth failures, denials) on the impacted hosts",
                                "Flags a possible security cause for the SecOps lead; otherwise rules security out"],
                     triggers={"keywords": ["security", "edr", "phish", "ransom", "iam", "login"], "on_every_p1": True},
                     tools=["opsramp.alerts", "sn.itom.alerts", "splunk.search", "sn.incident.get"]),
    "cloud": dict(name="Cloud agent", owner="Cloud-Platform", repo="mi-agent-cloud",
                  description="Checks hosts, VMs and platform capacity, and separates symptoms from causes.",
                  functions=["Host / VM CPU and memory: OpsRamp alerts (CloudWatch, Azure Monitor) and Dynatrace problems",
                             "AppDynamics node health on the impacted applications",
                             "Platform saturation as a symptom vs cause (e.g. SAP DB host CPU)", "Recent hosting changes"],
                  triggers={"keywords": ["vm-", "host", "aws", "azure", "k8s", "linux", "windows"], "on_every_p1": True},
                  tools=["opsramp.alerts", "dynatrace.problems", "appd.violations", "sap.wp.status", "sn.change.recent"]),
}


def init() -> None:
    db.q(SQL)
    for aid, d in SEED.items():
        url = settings.agent_urls.get(aid)
        if not url:
            continue
        key = settings.agent_keys.get(f"agent-{aid}")
        db.q("INSERT INTO mi_agent (id, name, description, functions, owner, url, hosting, repo, triggers, tools, "
             "a2a_key, tool_key, created_by) VALUES (%s,%s,%s,%s,%s,%s,'platform-repo',%s,%s,%s,%s,%s,'seed') "
             "ON CONFLICT (id) DO NOTHING",
             (aid, d["name"], d["description"], db.j(d["functions"]), d["owner"], url, d["repo"], db.j(d["triggers"]),
              db.j(d["tools"]), runtime.encrypt(settings.a2a_api_key) if settings.a2a_api_key else None,
              runtime.encrypt(key) if key else None))
    _upgrade_seeded()


def _upgrade_seeded() -> None:
    """Once per SEED_VERSION: built-in agents get the new descriptions and default tools (tools an admin added are
    kept), and tools that no longer exist are dropped from every agent."""
    from mi import tool_catalog
    tool_catalog.init()
    TOOLS = tool_catalog.all_names()
    if TOOLS is None:                         # catalog unreadable: never prune on a guess
        return
    for r in db.q("SELECT id, tools FROM mi_agent"):
        keep = [t for t in (r["tools"] or []) if t in TOOLS]
        if keep != (r["tools"] or []):
            db.q("UPDATE mi_agent SET tools=%s, updated_at=now() WHERE id=%s", (db.j(keep), r["id"]))
    done = db.q1("SELECT value FROM mi_setting WHERE key='agents.seed_version'")
    if done and str(done["value"]).strip('"') == SEED_VERSION:
        return
    for aid, d in SEED.items():
        row = db.q1("SELECT tools FROM mi_agent WHERE id=%s AND hosting='platform-repo'", (aid,))
        if row:
            tools = list(dict.fromkeys(d["tools"] + [t for t in (row["tools"] or []) if t in TOOLS]))
            db.q("UPDATE mi_agent SET description=%s, functions=%s, tools=%s, updated_at=now() WHERE id=%s",
                 (d["description"], db.j(d["functions"]), db.j(tools), aid))
    db.q("INSERT INTO mi_setting (key, value, updated_by) VALUES ('agents.seed_version', %s, 'upgrade') "
         "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value", (db.j(SEED_VERSION),))


_cache: dict = {"t": 0, "v": []}


def agents(include_disabled: bool = True) -> list[dict]:
    if time.time() - _cache["t"] > 5:
        try:
            _cache.update(t=time.time(), v=db.q("SELECT * FROM mi_agent ORDER BY hosting DESC, id"))
        except Exception:
            _cache.update(t=time.time(), v=[])
    rows = _cache["v"]
    return rows if include_disabled else [r for r in rows if r["enabled"]]


def get(aid: str) -> dict | None:
    return next((a for a in agents() if a["id"] == aid), None)


def invalidate() -> None:
    _cache["t"] = 0


def public(a: dict) -> dict:
    """Without secrets."""
    return {k: v for k, v in a.items() if k not in ("a2a_key", "tool_key")} | {
        "has_a2a_key": bool(a.get("a2a_key")), "has_tool_key": bool(a.get("tool_key"))}


def _dec(v: str | None) -> str:
    try:
        return runtime.decrypt(v) if v else ""
    except Exception:
        return ""


def a2a_key(a: dict) -> str:
    return _dec(a.get("a2a_key")) or settings.a2a_api_key


def agent_for_tool_key(key: str) -> dict | None:
    for a in agents(include_disabled=False):
        k = _dec(a.get("tool_key"))
        if k and hmac.compare_digest(k, key):
            return a
    return None


def new_key() -> str:
    return "mi-agent-" + secrets.token_urlsafe(24)


# ------------------------------------------------------------------ which agents to engage
def select(text: str, services: list[str], p1: bool, allowed: list[str] | None = None) -> list[dict]:
    """Agents whose triggers match the incident. `allowed`: ids enabled in the active workflow definition."""
    t = (text or "").lower()
    out = []
    for a in agents(include_disabled=False):
        if allowed is not None and a["id"] not in allowed:
            continue
        tr = a["triggers"] or {}
        why = []
        if tr.get("always"):
            why.append("always engaged")
        kws = [k for k in tr.get("keywords", []) if k and k.lower() in t]
        if kws:
            why.append("matched " + ", ".join(kws[:3]))
        svc = [s for s in tr.get("services", []) if s in (services or [])]
        if svc:
            why.append("service " + ", ".join(svc))
        if p1 and tr.get("on_every_p1"):
            why.append("rule-out on every P1")
        if why:
            out.append({"id": a["id"], "name": a["name"], "why": "; ".join(why), "matched": bool(kws or svc)})
    out.sort(key=lambda x: (not x["matched"], x["id"]))
    return out


# ------------------------------------------------------------------ A2A helpers
def fetch_card(url: str) -> dict:
    url = url.rstrip("/")
    r = httpx.get(f"{url}/.well-known/agent-card.json", timeout=8, verify=runtime.verify())
    r.raise_for_status()
    card = r.json()
    if not isinstance(card, dict) or "name" not in card:
        raise ValueError("not an A2A agent card (no 'name')")
    return card


def valid_id(aid: str) -> bool:
    return bool(re.match(r"^[a-z][a-z0-9_-]{1,30}$", aid or ""))


def tool_policy(agent_key_name: str) -> list[str] | None:
    """Allowed tools for 'agent-<id>' from the registry (None = not a registered agent)."""
    if not agent_key_name.startswith("agent-"):
        return None
    a = get(agent_key_name[len("agent-"):])
    return list(a["tools"]) if a else None


def describe_for_ui() -> list[dict]:
    return [public(a) for a in agents()]


def sample_context() -> dict[str, Any]:
    return {"number": "TEST0000001", "impacted_cis": [], "impacted_services": ["Connectivity test"],
            "symptoms": "Registry connectivity test from the MI Cockpit (no real incident)"}
