---
id: RB-SAP-002
type: runbook
title: SAP dialog work-process exhaustion caused by billing job ZBILL_MONTHEND
services: [sap-order-to-cash, salesforce-sap-order-integration]
cis: [sap-s4-prd, sap-s4-db-prd, sap-job-zbill-monthend, cpi-iflow-sfdc-order-to-s4]
lob: ERP
owner_group: ERP-SAP-Basis
symptoms: ["sales orders cannot be saved", "API_SALES_ORDER_SRV 503/timeout", "SM50 all dialog WPs busy",
           "SM12 many VBAK locks", "CPI SFDC_Order_to_S4 failing", "Salesforce orders not syncing"]
related: [KE-SAP-0021, PIR-2026-09-SAP-month-end-order-outage, RB-SAP-003, RB-INT-001]
last_reviewed: 2026-10-14
diagnostics:
  - id: D1
    name: Dialog work processes (SM50)
    action: sap.wp.status
    interpret: "busy dialog WPs == total and most in status 'waiting for enqueue/DB' => resource starvation, not an app bug"
  - id: D2
    name: Enqueue locks on VBAK (SM12)
    action: sap.enqueue.locks
    params: { table: VBAK }
    interpret: "> 500 entries owned by one job/user is abnormal; note the owner"
  - id: D3
    name: Billing job status (SM37)
    action: sap.job.status
    params: { name: ZBILL_MONTHEND }
    interpret: "running in 08:00–20:00 or parallel_tasks > 8 violates KE-SAP-0021"
  - id: D4
    name: DB blocking
    action: sap.db.blocking
    interpret: "blockers = ZBILL_MONTHEND sessions, waiters = dialog order inserts => confirms this runbook"
  - id: D5
    name: Integration impact
    action: cpi.failed.messages
    interpret: "SFDC_Order_to_S4 failures with HTTP 503 from API_SALES_ORDER_SRV => Salesforce impact is downstream"
remediation:
  - id: R1
    name: Cancel billing job ZBILL_MONTHEND (SM37)
    automation: sap_cancel_job.yml
    action: sap.job.cancel
    params: { jobname: ZBILL_MONTHEND }
    tier: 3
    preconditions: ["D3 shows job active", "D2 owner == ZBILL_MONTHEND"]
    rollback: "Job is restartable; reschedule via R3 (posting is package-based and idempotent)"
  - id: R2
    name: Restart stuck dialog work processes (SM50)
    automation: sap_restart_dialog_wps.yml
    action: sap.wp.restart_dialog
    tier: 2
    preconditions: ["R1 done", "dialog WPs still > 90% busy after 60 s"]
    rollback: "n/a"
  - id: R3
    name: Reschedule ZBILL_MONTHEND off-peak with lower parallelism
    automation: sap_reschedule_job.yml
    action: sap.job.reschedule
    params: { start: "22:00", parallel_tasks: 4, package_size: 500 }
    tier: 2
  - id: R4
    name: Replay failed Salesforce → SAP orders (CPI)
    automation: cpi_retry_failed_messages.yml
    action: cpi.messages.retry
    params: { iflow: SFDC_Order_to_S4 }
    tier: 2
    preconditions: ["OData probe succeeds"]
verify:      # evaluated by the Executor (milestone 3 adds PromQL checks)
  - { name: SAP order success,     action: sap.lab.status,  field: odata_success_ratio_60s, op: ">=", value: 0.95 }
  - { name: Dialog WP utilisation, action: sap.lab.status,  field: dialog_wp_busy_ratio,    op: "<",  value: 0.6 }
  - { name: Enqueue lock waits,    action: sap.lab.status,  field: enqueue_lock_waits,      op: "==", value: 0 }
  - { name: Salesforce backlog,    action: sfdc.lab.status, field: unsynced_orders,         op: "<",  value: 15 }
---

# SAP dialog work-process exhaustion caused by billing job ZBILL_MONTHEND

## When to use
Users can't save sales orders (VA01/Fiori), `API_SALES_ORDER_SRV` returns 503 or times out, SM50 shows all
dialog work processes busy, and Salesforce orders stop syncing through CPI. Most common at **month-end**.

## Background
ZBILL_MONTHEND creates billing documents and locks sales documents (VBAK) while it works. With more than 8
parallel tasks, or when started in business hours, its locks make order-saving dialog steps wait until every
dialog WP is occupied. See KE-SAP-0021 and PIR-2026-09.

## Diagnose
1. **D1 – SM50.** Are all dialog WPs busy and waiting on enqueue/DB?
2. **D2 – SM12.** Who owns the VBAK lock entries?
3. **D3 – SM37.** Is ZBILL_MONTHEND active, since when, with how many parallel tasks? Any recent change (CHG) to it?
4. **D4 – DB blocking.** Confirm the job's sessions block order inserts.
5. **D5 – CPI.** Confirm that Salesforce order sync failures are caused by SAP (HTTP 503), not by Salesforce.
   Optionally check the Salesforce Trust status for the org's instance.

## Fix
1. **R1 – Cancel ZBILL_MONTHEND** (Tier 3, emergency change). Locks are released when the job ends.
2. **R2 – Restart dialog WPs** (Tier 2) only if they're still saturated after 60 s.
3. **R3 – Reschedule the job** to 22:00 with 4 parallel tasks and package size 500 (Tier 2).
4. **R4 – Replay the failed CPI messages** so Salesforce orders reach SAP (Tier 2).

Never delete SM12 lock entries by hand during this runbook. Cancelling the owner releases them consistently.

## Verify
SAP order success > 99%, dialog WPs < 60% busy, no lock waits, Salesforce backlog cleared.

## Communicate
Use COMMS-001 "SAP order entry degradation" template. Tell Finance billing completes overnight; month-end close
isn't affected if ZBILL_MONTHEND finishes before 06:00. Tell Sales Ops the Salesforce orders are being replayed.

## Follow-up
Update the problem record; check that PIR-2026-09 action #2 is implemented; revert CHG0031902 through a normal change.
