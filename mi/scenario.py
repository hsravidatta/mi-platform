"""Scenario runner. Milestone 1 ships S3 (SAP S/4HANA + Salesforce order flow, month-end billing job lock).

Timeline (business time, compressed by DEMO_SPEED):
  +00:00  pre-state CHG0031902 + inject fault (labctl break sap)
  +01:00  noise alerts via the OpsRamp create-alert API (DB host CPU, WAN packet loss)
  +02:00  3 user incidents in ServiceNow ("cannot save sales order")
  +04:00  P2 from Sales Ops: "Salesforce orders not syncing to SAP"
  +05:00  3 more user incidents
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging

from mi import events, seed
from mi.clients.opsramp import OpsRamp
from mi.clients.servicenow import ServiceNow
from mi.config import settings
from mi.lab import labctl

log = logging.getLogger("mi.scenario")


def _noise(rule: str, resource: str, desc: str, lob: str, service: str, state: str = "WARNING") -> dict:
    return {"subject": f"{rule} on {resource}", "description": desc, "currentState": state, "alertType": "Monitoring",
            "app": service, "component": "host", "problemArea": "Performance", "source": "scenario-noise",
            "resource": {"name": resource, "type": "Server"}, "tags": {"rule": rule, "lob": lob, "service": service},
            "alertTime": dt.datetime.now(dt.timezone.utc).isoformat()}


def _user_incident(sn: ServiceNow, i: int) -> None:
    sn.create("incident", {"short_description": "Cannot save sales order in SAP (Fiori) – request times out",
                           "impact": "3", "urgency": "2", "cmdb_ci": "sap-s4-prd",
                           "business_service": "SAP S/4HANA Order-to-Cash", "caller_id": f"sales.user{i:02d}",
                           "u_external_id": f"demo-s3-user-{i}"})


async def run_s3() -> None:
    async def at(business_seconds: float) -> None:
        await asyncio.sleep(settings.demo_seconds(business_seconds))

    sn, ops = ServiceNow(), OpsRamp()
    events.emit(None, "presenter", "scenario", "Scenario S3 started: SAP order entry + Salesforce order sync (month-end)",
                actor_type="human")
    await asyncio.to_thread(seed.scenario_pre_state)
    await asyncio.to_thread(labctl.break_area, "sap", "billing-job-lock")
    await at(60)
    await asyncio.to_thread(ops.create_alert, _noise("HostCpuHigh", "vm-sap-db-01", "CPU 92% for 5 min", "Cloud",
                                                     "SAP S/4HANA Order-to-Cash", "CRITICAL"))
    await asyncio.to_thread(ops.create_alert, _noise("WanPacketLoss", "wan-edge-01", "Packet loss 0.1% on WAN edge",
                                                     "Network", "Corporate WAN"))
    await at(60)
    for i in range(1, 4):
        await asyncio.to_thread(_user_incident, sn, i)
    await at(120)
    await asyncio.to_thread(sn.create, "incident", {
        "short_description": "Salesforce orders not syncing to SAP (orders queued)", "impact": "2", "urgency": "1",
        "cmdb_ci": "cpi-iflow-sfdc-order-to-s4", "business_service": "Salesforce → SAP Order Integration",
        "caller_id": "rahul.iyer", "u_external_id": "demo-s3-p2-sfdc"})
    await at(60)
    for i in range(4, 7):
        await asyncio.to_thread(_user_incident, sn, i)
    events.emit(None, "presenter", "scenario", "Scenario S3 timeline complete", actor_type="human")
    await _chatter("SAP S/4HANA Order-to-Cash", S3_CHATTER)


# ---------------------------------------------------------------- synthetic SMEs in the war room
# (wait_s, author, team, text): posted once the MI is declared, as engineers would type them
S3_CHATTER = [
    (4, "Ravi Kumar", "ERP-SAP-Basis", "Seeing all 20 dialog WPs busy in SM50, most waiting on enqueue. SM12 shows ~1,800 VBAK locks."),
    (5, "Rahul Iyer", "CRM-Salesforce", "Salesforce side: 140 orders queued for sync and growing. Nothing lost, sales can keep entering orders."),
    (5, "Sofia Martins", "Finance-Apps", "Customer impact: EU sales cannot confirm orders, roughly 60 orders every 15 min. Billing must still finish tonight."),
    (6, "Ravi Kumar", "ERP-SAP-Basis", "Suspect ZBILL_MONTHEND. It was changed yesterday (CHG0031902) to 32 parallel tasks."),
    (5, "Arjun Mehta", "Network-Ops", "WAN packet loss alert is 0.1%, too small to matter. Nothing from the network side."),
    (6, "Priya Nair", "Major Incident Mgmt", "Decision: we cancel ZBILL_MONTHEND now and rerun it after 20:00 with 8 tasks. Finance agreed."),
    (4, "Rahul Iyer", "CRM-Salesforce", "@mi what are we waiting on?"),
    (20, "Anita Desai", "Integration-Ops", "I'll watch the CPI replay once SAP is back; failed messages will be reprocessed in order."),
]
S1_CHATTER = [
    (4, "Kavya Rao", "Messaging", "Seeing 18k messages queued outbound on mail-gw-01. Inbound mail is fine."),
    (5, "Meera Pillai", "Service Desk / Comms", "Customer impact: invoices emailed to customers are delayed; about 4,000 users have raised it."),
    (6, "Kavya Rao", "Messaging", "Suspect the DLP transport rule from this morning's change; looks like it loops on encrypted mail."),
    (5, "Lena Fischer", "SecOps", "Security is OK with rolling that DLP rule back for now. We'll review it tomorrow."),
    (4, "Priya Nair", "Major Incident Mgmt", "Decision: roll back the DLP transport rule now. Kavya to execute, Lena to review tomorrow."),
    (6, "Kavya Rao", "Messaging", "I'm rolling back the transport rule now."),
    (12, "Kavya Rao", "Messaging", "Queue draining: 2k left, delivery latency back under 1 min."),
    (4, "Meera Pillai", "Service Desk / Comms", "@mi summary"),
]


async def _chatter(service: str, lines: list[tuple]) -> None:
    from mi import db, warroom
    number = None
    for _ in range(900):       # wait (up to 30 min) for a human to declare the MI
        row = db.q1("SELECT number FROM mi_incident WHERE mode='mi' AND NOT historical AND (service=%s OR "
                    "impacted_services ? %s) AND declared_at IS NOT NULL ORDER BY created_at DESC LIMIT 1", (service, service))
        if row and warroom.is_open(row["number"]):
            number = row["number"]
            break
        await asyncio.sleep(2)
    if not number:
        return
    for wait, author, team, text in lines:
        await asyncio.sleep(wait)
        await asyncio.to_thread(warroom.post, number, author, "cockpit", text, team)


async def run_s1() -> None:
    """S1 Email: a human raises the P1 (no runbook matches): engineers fix it in the war room, MIM manager resolves."""
    sn, ops = ServiceNow(), OpsRamp()
    events.emit(None, "presenter", "scenario", "Scenario S1 started: outbound email delayed (Exchange / mail gateway)",
                actor_type="human")
    await asyncio.to_thread(ops.create_alert, _noise("MailQueueHigh", "mail-gw-01", "Outbound queue 18,000 messages",
                                                     "Messaging", "Corporate Email"))
    await asyncio.sleep(settings.demo_seconds(60))
    await asyncio.to_thread(sn.create, "incident", {
        "short_description": "Outbound email delayed 1h+ for all users (mail gateway queue growing)", "impact": "1",
        "urgency": "1", "cmdb_ci": "mail-gw-01", "business_service": "Corporate Email", "caller_id": "meera.pillai",
        "u_external_id": "demo-s1-p1"})
    await _chatter("Corporate Email", S1_CHATTER)


async def run_both() -> None:
    await asyncio.gather(run_s3(), _delayed(run_s1, 45))


async def _delayed(fn, seconds: float) -> None:
    await asyncio.sleep(seconds)
    await fn()


SCENARIOS = {"S3": run_s3, "S1": run_s1, "S1+S3": run_both}
