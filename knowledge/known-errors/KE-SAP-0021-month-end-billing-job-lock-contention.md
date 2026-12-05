---
id: KE-SAP-0021
type: known_error
title: Month-end billing job ZBILL_MONTHEND exhausts dialog work processes
services: [sap-order-to-cash, salesforce-sap-order-integration]
cis: [sap-job-zbill-monthend, sap-s4-prd, sap-s4-db-prd]
lob: ERP
owner_group: ERP-SAP-Basis
symptoms: ["sales orders cannot be saved", "SM50 all dialog WPs busy", "SM12 many VBAK locks", "API_SALES_ORDER_SRV 503", "Salesforce orders not syncing"]
related: [RB-SAP-002, PIR-2026-09-SAP-month-end-order-outage]
last_reviewed: 2026-10-14
five_whys:
  - Sales users could not save orders and Salesforce orders stopped syncing, because SAP order entry returned 503.
  - SAP returned 503 because all 20 dialog work processes were busy waiting on enqueue locks.
  - The work processes waited because ZBILL_MONTHEND held thousands of VBAK locks while creating billing documents.
  - The job held that many locks because it ran in business hours with 32 parallel tasks.
  - It ran that way because a change raised its parallelism without a capacity review, and the earlier PIR action to cap and guard the job was still open.
preventive_actions:
  - { action: "Guard ZBILL_MONTHEND: block starts 08:00–20:00 (job class + start condition)", owner: ERP-SAP-Basis, due_days: 7 }
  - { action: "Cap ZBILL_MONTHEND at 8 parallel tasks; require CAB capacity review to raise it", owner: ERP-SAP-Basis, due_days: 7 }
  - { action: "Alert on dialog WP saturation > 80% for 3 min (OpsRamp rule) and page SAP Basis", owner: Monitoring, due_days: 14 }
  - { action: "Close overdue PRB0040012 action from PIR-2026-09 and add a recurrence check to month-end runbook", owner: Problem Mgmt, due_days: 5 }
---
# Month-end billing job ZBILL_MONTHEND exhausts dialog work processes

## Symptoms
Sales users can't save orders; OData `API_SALES_ORDER_SRV` returns 503; SM50 shows every dialog work process
busy and waiting on enqueue; SM12 shows thousands of VBAK lock entries owned by ZBILL_MONTHEND; the CPI
iFlow `SFDC_Order_to_S4` fails, so Salesforce orders pile up.

## Cause
ZBILL_MONTHEND locks sales documents while it creates billing documents. Run with more than 8 parallel
tasks, or inside business hours, it starves order entry.

## Workaround
Follow RB-SAP-002: cancel the job, restart dialog WPs if still saturated, reschedule after 20:00 with
at most 4–8 parallel tasks, replay failed CPI messages.

## Permanent fix
Guard the job: no start between 08:00 and 20:00; cap parallel tasks at 8; alert on dialog WP saturation.
