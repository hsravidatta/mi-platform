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


SCENARIOS = {"S3": run_s3}
