"""Seed synthetic Northwind Global ITSM data into ServiceNow (PDI or mock) through the Table API.

Idempotent: records are tagged with u_external_id = 'seed-...' and looked up before creation.
"""
from __future__ import annotations

import datetime as dt
import logging

from mi.clients.servicenow import ServiceNow

log = logging.getLogger("mi.seed")

CIS = [
    ("sap-s4-prd", "cmdb_ci_appl", "ERP-SAP-Basis"), ("sap-s4-db-prd", "cmdb_ci_db_instance", "ERP-SAP-Basis"),
    ("sap-job-zbill-monthend", "cmdb_ci_appl", "ERP-SAP-Basis"), ("vm-sap-db-01", "cmdb_ci_server", "Cloud-Platform"),
    ("vm-sap-app-01", "cmdb_ci_server", "Cloud-Platform"), ("cpi-iflow-sfdc-order-to-s4", "cmdb_ci_appl", "Integration-Ops"),
    ("sfdc-org-prod", "cmdb_ci_appl", "CRM-Salesforce"), ("dns-resolver-prod", "cmdb_ci_appl", "Network-Ops"),
    ("wan-edge-01", "cmdb_ci_netgear", "Network-Ops"),
    ("exo-tenant-prod", "cmdb_ci_appl", "Messaging"), ("mail-gw-01", "cmdb_ci_server", "Messaging"),
    ("lab-orders-api", "cmdb_ci_appl", "Linux-Platform"), ("lab-linux-1", "cmdb_ci_linux_server", "Linux-Platform"),
    ("lab-linux-2", "cmdb_ci_linux_server", "Linux-Platform"), ("win-app-01", "cmdb_ci_win_server", "Windows-Platform"),
]
SERVICES = ["SAP S/4HANA Order-to-Cash", "Salesforce Sales Cloud", "Salesforce → SAP Order Integration", "Corporate Email",
            "Lab Orders API"]
RELS = [
    ("SAP S/4HANA Order-to-Cash", "sap-s4-prd", "Depends on::Used by"),
    ("sap-s4-prd", "sap-s4-db-prd", "Depends on::Used by"),
    ("sap-s4-prd", "sap-job-zbill-monthend", "Depends on::Used by"),
    ("sap-s4-prd", "dns-resolver-prod", "Depends on::Used by"),
    ("sap-s4-db-prd", "vm-sap-db-01", "Runs on::Runs"),
    ("sap-s4-prd", "vm-sap-app-01", "Runs on::Runs"),
    ("Salesforce → SAP Order Integration", "cpi-iflow-sfdc-order-to-s4", "Depends on::Used by"),
    ("cpi-iflow-sfdc-order-to-s4", "sap-s4-prd", "Depends on::Used by"),
    ("cpi-iflow-sfdc-order-to-s4", "sfdc-org-prod", "Depends on::Used by"),
    ("Salesforce Sales Cloud", "sfdc-org-prod", "Depends on::Used by"),
    ("Corporate Email", "exo-tenant-prod", "Depends on::Used by"),
    ("exo-tenant-prod", "mail-gw-01", "Depends on::Used by"),
    ("Lab Orders API", "lab-orders-api", "Depends on::Used by"),
    ("lab-orders-api", "lab-linux-1", "Runs on::Runs"),
    ("lab-orders-api", "lab-linux-2", "Runs on::Runs"),
]


def _ensure(sn: ServiceNow, table: str, ext: str, data: dict) -> dict:
    found = sn.find_one(table, f"u_external_id={ext}")
    if found:
        return found
    return sn.create(table, {**data, "u_external_id": ext})


def seed() -> None:
    sn = ServiceNow()
    for name, cls, grp in CIS:
        _ensure(sn, "cmdb_ci", f"seed-ci-{name}", {"name": name, "sys_class_name": cls, "support_group": grp,
                                                   "operational_status": "1"})
    for name in SERVICES:
        _ensure(sn, "cmdb_ci_service", f"seed-svc-{name}", {"name": name, "busines_criticality": "1 - most critical"})
    for parent, child, typ in RELS:
        _ensure(sn, "cmdb_rel_ci", f"seed-rel-{parent}-{child}", {"parent": parent, "child": child, "type": typ})
    last_q = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=70)).strftime("%Y-%m-%d %H:%M:%S")
    _ensure(sn, "incident", "seed-inc-0009120", {
        "number": "INC0009120", "short_description": "SAP order entry outage at month-end (ZBILL_MONTHEND)",
        "impact": "1", "urgency": "1", "cmdb_ci": "sap-s4-prd", "business_service": "SAP S/4HANA Order-to-Cash",
        "major_incident_state": "accepted", "state": "7", "active": "false", "opened_at": last_q,
        "close_code": "Solved (Work Around)",
        "close_notes": "Cancelled ZBILL_MONTHEND (16 parallel tasks) and restarted dialog WPs. See PIR-2026-09."})
    _ensure(sn, "problem", "seed-prb-0040012", {
        "number": "PRB0040012", "short_description": "Month-end billing job exhausts SAP dialog work processes",
        "cmdb_ci": "sap-job-zbill-monthend", "state": "102",
        "u_open_actions": "PIR-2026-09 #2: cap ZBILL_MONTHEND at 8 parallel tasks and run after 20:00 — OVERDUE"})
    from mi import history
    log.info("seed complete (%s historical MIs added)", history.seed_history())
    try:
        from mi import remediation
        log.info("remediation defaults: %s", remediation.ensure_defaults())
    except Exception as exc:
        log.warning("remediation defaults not set: %s", exc)


def scenario_pre_state() -> None:
    """S3 pre-state: the change that raised ZBILL_MONTHEND parallelism yesterday."""
    sn = ServiceNow()
    yesterday = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=20)).strftime("%Y-%m-%d %H:%M:%S")
    chg = _ensure(sn, "change_request", "scn-s3-chg-0031902", {
        "number": "CHG0031902", "short_description": "Increase ZBILL_MONTHEND parallel tasks 4 -> 32",
        "cmdb_ci": "sap-job-zbill-monthend", "type": "normal", "state": "3", "end_date": yesterday,
        "assignment_group": "ERP-SAP-Basis"})
    if chg.get("end_date") != yesterday and chg.get("sys_id"):       # every run: "yesterday" relative to now
        try:
            sn.update("change_request", chg["sys_id"], {"end_date": yesterday})
        except Exception:
            pass
