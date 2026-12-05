"""Lab monitoring: evaluates alert rules on the lab services and raises/clears alerts through the
OpsRamp create-alert API (POST /api/v2/tenants/{t}/alert), exactly as a monitoring integration would.

Milestone 3 replaces this with Prometheus rules + Alertmanager + am-bridge; the OpsRamp API contract stays the same.
Run: python -m mi.lab.monitor
"""
from __future__ import annotations

import datetime as dt
import logging
import time

import httpx

from mi.clients.opsramp import OpsRamp
from mi.config import settings

log = logging.getLogger("mi.lab.monitor")

RULES = [
    # (rule, resource, app, lob, component, metric, check(sap, sfdc) -> (firing, value, description))
    ("SapSalesOrderApiErrorRateHigh", "sap-s4-prd", "SAP S/4HANA Order-to-Cash", "ERP", "API_SALES_ORDER_SRV", "odata.error.ratio",
     lambda s, f: (s["odata_success_ratio_60s"] < 0.8, round(1 - s["odata_success_ratio_60s"], 2),
                   f"OData error ratio {round((1 - s['odata_success_ratio_60s']) * 100)}% over 60s (threshold 20%)")),
    ("SapDialogWorkProcessesExhausted", "sap-s4-prd", "SAP S/4HANA Order-to-Cash", "ERP", "dialog-wp", "dialog.wp.busy.ratio",
     lambda s, f: (s["dialog_wp_busy_ratio"] >= 0.95, s["dialog_wp_busy_ratio"],
                   f"{s['dialog_wp_busy']}/20 dialog work processes busy")),
    ("SapEnqueueLockWaits", "sap-s4-db-prd", "SAP S/4HANA Order-to-Cash", "ERP", "enqueue", "enqueue.lock.waits",
     lambda s, f: (s["enqueue_lock_waits"] > 0, s["enqueue_lock_waits"], f"{s['enqueue_lock_waits']} dialog steps waiting on VBAK enqueue")),
    ("CpiOrderReplicationFailures", "cpi-iflow-sfdc-order-to-s4", "Salesforce → SAP Order Integration", "ERP", "SFDC_Order_to_S4",
     "cpi.failed.60s", lambda s, f: (f["failed_messages_60s"] > 5, f["failed_messages_60s"],
                                     f"{f['failed_messages_60s']} failed messages in 60s")),
    ("SalesforceOrderSyncBacklog", "sfdc-org-prod", "Salesforce Sales Cloud", "ERP", "Order sync", "sfdc.unsynced.orders",
     lambda s, f: (f["unsynced_orders"] > 30, f["unsynced_orders"], f"{f['unsynced_orders']} activated orders without SAP number")),
]


def _alert(rule: str, resource: str, app: str, lob: str, component: str, metric: str, value, desc: str, firing: bool) -> dict:
    return {
        "subject": f"{rule} on {resource}",
        "description": desc,
        "currentState": "CRITICAL" if firing else "OK",
        "alertType": "Monitoring",
        "app": app,
        "component": component,
        "metric": metric,
        "value": value,
        "problemArea": "Availability",
        "source": "lab-monitor",
        "resource": {"name": resource, "type": "Application"},
        "tags": {"rule": rule, "lob": lob, "service": app},
        "alertTime": dt.datetime.now(dt.timezone.utc).isoformat(),
    }


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    ops = OpsRamp()
    firing: set[str] = set()
    with httpx.Client(timeout=5) as http:
        while True:
            try:
                sap = http.get(f"{settings.lab_sap_url}/lab/status").json()
                sfdc = http.get(f"{settings.lab_sfdc_url}/lab/status").json()
                for rule, res, app, lob, comp, metric, check in RULES:
                    on, value, desc = check(sap, sfdc)
                    key = f"{rule}|{res}"
                    if on and key not in firing:
                        ops.create_alert(_alert(rule, res, app, lob, comp, metric, value, desc, True))
                        firing.add(key)
                        log.info("FIRING %s", key)
                    elif not on and key in firing:
                        ops.create_alert(_alert(rule, res, app, lob, comp, metric, value, desc, False))
                        firing.discard(key)
                        log.info("CLEARED %s", key)
            except Exception as exc:
                log.warning("monitor cycle failed: %s", exc)
            time.sleep(5)


if __name__ == "__main__":
    main()
