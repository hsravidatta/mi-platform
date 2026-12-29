"""Intake router: NATS JetStream consumers → Temporal.

events.alerts : correlate OpsRamp alerts per service; when a service has >= 2 critical alerts in the window and no
                active MI, raise a P1 in ServiceNow (Path B). Forward alerts to the running MI workflow.
events.itsm   : route ServiceNow incidents (Path A). P1 → signal-with-start MajorIncidentWorkflow.
                P2/P3 related to an active MI (shared CI/service) → link as child (Incident Coordinator, light).
                P2 unrelated → watch mode. MIM Workbench 'accepted' → approval signal.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

import nats
import redis
from nats.js.api import StreamConfig
from temporalio.client import Client
from temporalio.service import RPCError

from mi import db, events
from mi.clients.servicenow import ServiceNow
from mi.config import settings
from mi.workflows import activities

log = logging.getLogger("mi.intake")
R = redis.Redis.from_url(settings.redis_url, decode_responses=True)
WINDOW = 300  # seconds of alert correlation


def _prio(v) -> int:
    s = str(v or "5").strip()
    return int(s[0]) if s[:1].isdigit() else 5


def _active_mis() -> list[dict]:
    return db.q("SELECT * FROM mi_incident WHERE mode='mi' AND stage NOT IN ('RESOLVED','REJECTED','WATCH')")


def _related_mi(inc: dict) -> dict | None:
    for mi in _active_mis():
        if mi["number"] == inc.get("number"):
            continue
        if inc.get("cmdb_ci") in (mi["impacted_cis"] or []) or inc.get("business_service") in (mi["impacted_services"] or []):
            return mi
    return None


async def on_alert(client: Client, a: dict) -> None:
    tags = a.get("tags") or {}
    service = tags.get("service") or a.get("app") or "unknown"
    resource = (a.get("resource") or {}).get("name", "")
    if a.get("currentState") != "CRITICAL":
        return
    now = time.time()
    key = f"corr:{service}"
    R.zadd(key, {f"{a['id']}|{resource}": now})
    R.zremrangebyscore(key, 0, now - WINDOW)
    R.expire(key, WINDOW * 2)
    # forward to a running MI for that service
    for mi in _active_mis():
        if service in (mi["impacted_services"] or []) or resource in (mi["impacted_cis"] or []):
            try:
                await client.get_workflow_handle(f"mi-{mi['number']}").signal("new_alert", a)
            except RPCError:
                pass
            return
    members = R.zrange(key, 0, -1)
    if len(members) < 2 or not R.set(f"corr:raised:{service}", "1", nx=True, ex=1800):
        return
    resources = sorted({m.split("|", 1)[1] for m in members})
    ci = next((r for r in resources if r.startswith("sap-s4")), resources[0])
    inc = ServiceNow().create("incident", {
        "short_description": f"{service}: {a.get('subject', '').split(' on ')[0]} and correlated alerts",
        "description": f"Raised by MI platform from {len(members)} correlated OpsRamp alerts: "
                       + ", ".join(m.split("|")[0] for m in members),
        "impact": "1", "urgency": "1", "cmdb_ci": ci, "business_service": service,
        "caller_id": "mi.platform", "assignment_group": "MIM-Managers", "category": "Software"})
    events.emit(inc["number"], "mi-intake", "incident_raised",
                f"P1 raised in ServiceNow from {len(members)} correlated alerts on {service}",
                evidence=[f"alert:{m.split('|')[0]}" for m in members[:6]], actor_type="system")


MI_STATES = ("proposed", "accepted")


def _mim_state(inc: dict) -> str:
    """MIM Workbench state (display value with sysparm_display_value=all: 'Accepted', 'Proposed', ...)."""
    return str(inc.get("major_incident_state") or "").strip().lower()


async def _start_mi(client: Client, inc: dict, declared_by: str | None = None) -> None:
    number = inc["number"]
    inp = {"number": number, "speed": settings.demo_speed}
    if declared_by:
        inp["declared_by"] = declared_by          # already a major incident in ServiceNow: no second declaration
    await client.start_workflow("MajorIncidentWorkflow", inp, id=f"mi-{number}", task_queue=settings.task_queue,
                                start_signal="itsm_change", start_signal_args=[inc])


async def on_itsm(client: Client, inc: dict) -> None:
    number = inc.get("number")
    if not number:
        return
    mis = _mim_state(inc)
    stamp = f"itsm:{number}:{inc.get('_raw_sys_updated_on') or inc.get('sys_updated_on')}:{mis}"
    if not R.set(stamp, "1", nx=True, ex=3600):
        return  # already processed this version
    active = str(inc.get("active", "true")).lower() in ("true", "1")
    prio = _prio(inc.get("priority"))
    row = db.q1("SELECT * FROM mi_incident WHERE number=%s", (number,))
    running = bool(row and row["mode"] == "mi" and row["stage"] not in ("RESOLVED", "REJECTED", "WATCH"))
    by = f"servicenow:{inc.get('sys_updated_by') or 'mim.manager'}"

    # MIM Workbench decisions on an MI the platform is already running → approval signal
    if running and mis in ("accepted", "rejected", "canceled", "cancelled"):
        try:
            await client.get_workflow_handle(f"appr-{number}-declare").signal(
                "decide", {"decision": "approve" if mis == "accepted" else "reject", "by": by})
        except RPCError:
            pass
    if running:
        try:                                        # keep the running MI's view of the record fresh
            await client.get_workflow_handle(f"mi-{number}").signal("itsm_change", inc)
        except RPCError:
            pass
        return
    if not active or (row and row["mode"] == "child"):
        return
    if inc.get("parent_incident"):
        return
    is_mi = prio == 1 or mis in MI_STATES
    related = _related_mi(inc)
    if related and (not is_mi or (row is None and mis != "accepted")):   # same CI/service as a running MI → child
        await asyncio.to_thread(activities.link_child, related["number"], inc)
        return
    if is_mi:
        if row and row["stage"] == "RESOLVED":
            return
        if row and row["stage"] in ("REJECTED", "WATCH") and mis != "accepted":
            return                                  # a human (or triage) already said no; only ServiceNow acceptance reopens it
        await _start_mi(client, inc, declared_by=by if mis == "accepted" else None)
        why = ("accepted as a major incident in ServiceNow" if mis == "accepted" else
               "proposed as a major incident in ServiceNow" if mis == "proposed" else "P1")
        events.emit(number, "mi-intake", "intake", f"Major incident picked up from ServiceNow ({why}): "
                    f"{inc.get('short_description')}", actor_type="system")
    elif prio == 2 and row is None:
        db.q("INSERT INTO mi_incident (number, sys_id, title, priority, mode, stage, service, ci) "
             "VALUES (%s,%s,%s,2,'watch','WATCH',%s,%s) ON CONFLICT DO NOTHING",
             (number, inc.get("sys_id"), inc.get("short_description"), inc.get("business_service"), inc.get("cmdb_ci")))
        events.emit(number, "mi-coordinator", "watch", f"P2 in watch mode: {inc.get('short_description')}", actor_type="system")


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    db.init_schema()
    from mi import runtime
    runtime.start_refresher()
    from mi import datastore, telemetry
    telemetry.setup("intake")
    datastore.listen_for_restart(settings.redis_url, "intake")
    telemetry.register_gauges(telemetry.platform_snapshot)     # one process reports platform gauges
    from mi import startup
    client = await startup.wait_async("Temporal", lambda: Client.connect(
        settings.temporal_host, namespace=settings.temporal_namespace, interceptors=telemetry.temporal_interceptors()))
    nc = await startup.wait_async("NATS", lambda: nats.connect(settings.nats_url))
    js = nc.jetstream()
    try:
        await js.add_stream(StreamConfig(name="MI", subjects=["events.>"], max_age=7 * 24 * 3600))
    except Exception:
        pass  # exists

    async def handler(msg, fn) -> None:
        try:
            await fn(client, json.loads(msg.data))
        except Exception as exc:
            log.exception("intake handler failed: %s", exc)
        await msg.ack()

    async def alerts_cb(msg) -> None:
        await handler(msg, on_alert)

    async def itsm_cb(msg) -> None:
        await handler(msg, on_itsm)

    # A durable push consumer takes one subscriber. If an older intake still holds it (a rolling update, or a pod
    # that has not stopped yet), wait for it to let go instead of exiting.
    await startup.wait_async("the intake-alerts consumer", lambda: js.subscribe(
        "events.alerts", durable="intake-alerts", cb=alerts_cb, manual_ack=True))
    await startup.wait_async("the intake-itsm consumer", lambda: js.subscribe(
        "events.itsm", durable="intake-itsm", cb=itsm_cb, manual_ack=True))
    log.info("intake router listening")
    while True:
        await asyncio.sleep(3600)


if __name__ == "__main__":
    asyncio.run(main())
