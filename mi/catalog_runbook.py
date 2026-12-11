"""Runbooks the Runbook agent builds from the AWX catalog when no written runbook matches.

Only for the safe, generic case it can verify: a named service down on named hosts that are in Admin → Hosts and in
the target group of the mapped restart action, with a catalog template for that action (one made for the service
first). The proposal is the same as a written service runbook: read-only AWX check first (it must show the service
down), restart with approval (tier 2 unless the template's mi-tier label says otherwise), verification by the check.
It is marked as coming from the AWX catalog so the MIM manager knows no human wrote it; it can be saved as a runbook.
"""
from __future__ import annotations

import datetime as dt

from mi import db

SQL = """
CREATE TABLE IF NOT EXISTS mi_catalog_runbook (
  id TEXT PRIMARY KEY,
  incident TEXT,
  doc JSONB NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""
_ready = False


def _init() -> None:
    global _ready
    if not _ready:
        db.q(SQL)
        _ready = True


def get(rid: str) -> dict | None:
    _init()
    r = db.q1("SELECT doc FROM mi_catalog_runbook WHERE id=%s", (rid,))
    return r["doc"] if r else None


def propose(incident: str, service: str, hosts: list[str]) -> tuple[dict | None, str]:
    """A runbook for '<service> down on <hosts>' from the catalog, or (None, why not)."""
    from mi import awx_catalog, remediation
    if not service or not hosts:
        return None, "no service or host named in the incident"
    rows = {r["name"]: r for r in db.q("SELECT * FROM mi_rem_host WHERE name = ANY(%s)", (hosts,))}
    hosts = [h for h in hosts if h in rows]
    if not hosts:
        return None, "the hosts named are not in Admin → Hosts"
    oses = {rows[h]["os"] for h in hosts}
    if len(oses) > 1:
        return None, "hosts of different OS"
    os_ = oses.pop()
    action = "windows.service.restart" if os_ == "windows" else "linux.service.restart"
    amap = remediation.action(action)
    if not amap or not amap["enabled"]:
        return None, f"{action} is not mapped in Admin → Remediation → Action mapping"
    g = remediation.group(amap["target_group"]) or {}
    hosts = [h for h in hosts if h in (g.get("hosts") or [])]
    if not hosts:
        return None, f"the hosts are not in the target group '{amap['target_group']}' of {action}"
    tpl = awx_catalog.resolve(action, os_, service)
    if not tpl:
        return None, f"no AWX template for {action} ({os_}) in the catalog"
    tier = int(tpl["tier"]) if tpl.get("tier") in (2, 3) else 2
    hl = ", ".join(hosts)
    rid = f"AWX-{tpl['template_id']}-{service}-{'-'.join(sorted(hosts))}"[:120]
    doc = {
        "id": rid, "type": "runbook", "title": f"{service} down on {hl} (from the AWX catalog: {tpl['name']})",
        "source": "awx-catalog", "services": [service], "cis": [], "symptoms": [f"{service} down", f"{service} not running"],
        "min_positive": 1, "awx_template": tpl["name"], "generated_by": f"Runbook agent for {incident} (AWX catalog)",
        "last_reviewed": dt.date.today().isoformat(),
        "diagnostics": [{"id": "D1", "name": f"{service} running on {hl}", "action": "host.service.status",
                         "params": {"hosts": hosts, "service": service},
                         "interpret": f"{service} stopped or unreachable on a host => this applies"}],
        "remediation": [{"id": "R1", "name": f"Restart {service} on {hl} (AWX: {tpl['name']})", "action": action,
                         "params": {"service": service, "hosts": hosts}, "tier": tier,
                         "preconditions": [f"D1 shows {service} not running on at least one host"],
                         "rollback": amap.get("rollback_template") or "none (a restart has no rollback)"}],
        "verify": [{"name": f"{service} running on every host", "action": "host.service.status",
                    "params": {"hosts": hosts, "service": service}, "field": "not_running", "op": "==", "value": 0}],
        "body": f"No written runbook matched. The Runbook agent found '{tpl['name']}' (AWX template {tpl['template_id']}, "
                f"labels {', '.join(tpl.get('labels') or [])}) in the AWX catalog for {action} on {os_}"
                + (f", made for {service}" if service in (tpl.get("services") or []) else ", the generic one") + ".",
        "path": f"awx-catalog:{tpl['template_id']}",
    }
    _init()
    db.q("INSERT INTO mi_catalog_runbook (id, incident, doc) VALUES (%s,%s,%s) ON CONFLICT (id) DO UPDATE SET "
         "doc=EXCLUDED.doc, incident=EXCLUDED.incident", (rid, incident, db.j(doc)))
    return doc, f"from the AWX catalog: {tpl['name']}"
