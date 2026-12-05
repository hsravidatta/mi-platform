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
