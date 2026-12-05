---
id: PIR-2026-09-SAP-month-end-order-outage
type: pir
title: PIR – SAP order entry outage at September month-end (INC0009120)
services: [sap-order-to-cash]
cis: [sap-job-zbill-monthend, sap-s4-prd]
lob: ERP
owner_group: ERP-SAP-Basis
symptoms: ["sales orders cannot be saved", "dialog WPs busy", "VBAK locks"]
related: [KE-SAP-0021, RB-SAP-002]
last_reviewed: 2026-09-30
---
# PIR – SAP order entry outage at September month-end (INC0009120)

**Impact:** 72 minutes; ~540 sales users; 380 orders delayed.
**Root cause:** ZBILL_MONTHEND started in business hours with 16 parallel tasks and exhausted dialog work processes.

## Actions
| # | Action | Owner | Due | Status |
|---|---|---|---|---|
| 1 | Add SM50 dialog WP saturation alert | ERP-SAP-Basis | 2026-10-15 | Done |
| 2 | Cap ZBILL_MONTHEND at 8 parallel tasks and run only after 20:00 | ERP-SAP-Basis | 2026-09-26 | **Open – overdue** (PRB0040012) |
| 3 | Document the runbook RB-SAP-002 | ERP-SAP-Basis | 2026-10-01 | Done |
