# 03 · Synthetic Data, Lab Services and Knowledge Repository

| | |
|---|---|
| Version | 0.9 · 6 December 2026 (§0 = as built) · 0.5 (S3 = SAP S/4HANA + Salesforce + SAP Integration Suite; RCA ground truth and summary/RCA templates added) |
| Scope | Everything the agents diagnose, fix, read and remember, for three scenarios: **S1 Email service down · S2 Internet service down · S3 ERP service down: SAP S/4HANA + Salesforce order flow (hero)** |
| Principle | **Real symptoms, synthetic world.** The three services actually run (small containers on the same Linux host). Faults are injected for real, alerts come from real monitoring, and runbooks really fix them. Everything else (company, people, history, documents) is synthetic and fictional ("Northwind Global", `*.example`/`*.test` domains). |

---

## 0. As built (v0.9)

| Blueprint item | As built | Still planned |
|---|---|---|
| Lab topology (§1) | `lab-sap` (:8300, S/4HANA OData `API_SALES_ORDER_SRV` with CSRF, Basis SM50/SM12/SM37/ST22, fault `billing-job-lock`), `lab-sfdc` (:8400, Salesforce REST + CPI `MessageProcessingLogs`, iFlow `SFDC_Order_to_S4` running every second), `lab-monitor` (alert rules → **OpsRamp create-alert API**, raise and clear) | Mail relay/Mailpit, DNS/proxy (S2), Prometheus + Alertmanager + `am-bridge`, `lab-traffic` (the monitor plays these roles) |
| Fault injection (§3) | `labctl status · break sap [--mode billing-job-lock] · fix sap · reset`; the Cockpit presenter bar (**Start / Reset**) runs the same | `labctl` for email and internet |
| Scenarios (§4) | **S3** (hero, SAP + Salesforce + CPI, month-end billing job lock, CHG0031902 as the suspicious change) and **S1** (email gateway / DLP rule; war-room conversation and transcript), plus **S1 + S3 together** for multi-MI | S2 Internet |
| Monitoring and alerts (§5) | Lab monitor → OpsRamp emulator (`opsramp_alert`); the same alerts surface as **ServiceNow ITOM `em_alert`**, **Dynatrace problems**, **AppDynamics health-rule violations** and **Splunk log events** through the observability emulator (:8700), so every integration shows consistent evidence | — |
| Synthetic ITSM data (§6) | `mi seed`: Northwind Global CIs, services and `cmdb_rel_ci` relationships, groups, people, 16 historical MIs over about four months, with root causes, changes (incl. CHG0031902), problems, on-call roster (`knowledge/oncall/roster.yaml`), landscape catalogue (55 systems) — idempotent, into the emulator or a PDI | 24-month history for analytics |
| Knowledge repository (§7) | `knowledge/`: runbook **RB-SAP-002**, known error **KE-SAP-0021** (with five whys and preventive actions), **PIR-2026-09**, service doc **SVC-SAP-order-to-cash**, landscape, on-call | Remaining documents (§7.6), pgvector index, mirror to `kb_knowledge` |
| Long-term memory (§8) | Similar-incident recall from history and KB (Context agent, Commander) | Episodic/semantic memory in pgvector, review queue |
| Load data | `scripts/load_test.py` creates N running MIs and a large war room (file 15 §6) | — |


## 1. Lab topology (compose profile `lab`, single Linux host, no remote servers)

| Service area | Container | Role | Ports (internal network `lab-net`) | Exposes |
|---|---|---|---|---|
| **Email** | `lab-mail-relay` | Python `aiosmtpd` relay; spool, queue and quarantine on a **64 MB tmpfs** | SMTP 2525, ops 8081, metrics 9101 | `/ops/*`, `/metrics`, `/health` |
| | `lab-mailpit` | Downstream mailbox (delivered mail visible in its UI) | SMTP 1025, UI 8025 | Web UI (shown in demo) |
| **Internet** | `lab-dns` | CoreDNS: company resolver; Corefile versions in Git | DNS 53 | — |
| | `lab-upstream-dns` | CoreDNS acting as the "ISP resolver"; resolves `*.test` to the internet simulator | DNS 53 | — |
| | `lab-internet-sim` | nginx hosting fake external sites (`partner-portal.example-partner.test`, `crm.example-saas.test`, `status.example-isp.test`) | HTTP 80 | — |
| | `lab-proxy` | Squid egress proxy (resolver = `lab-dns`) | 3128 | access/cache logs |
| | `lab-netops` | Ops sidecar: DNS config get/apply/rollback/reload, proxy restart and stats | ops 8082 | `/ops/*` |
| **ERP: SAP S/4HANA** | `lab-sap-s4` | FastAPI S/4HANA emulator: OData `API_SALES_ORDER_SRV` with CSRF handshake; **20 dialog work processes** (bounded request workers) | HTTP 8000, metrics 9102 | `/sap/opu/odata/sap/API_SALES_ORDER_SRV/*`, `/sap/public/ping`, `/metrics` |
| | `lab-sap-db` | PostgreSQL 16 standing in for SAP HANA; `max_connections=40`; tables `vbak`/`vbap` (sales order header/items), `vbrk`/`vbrp` (billing), `kna1` (customers), `mara` (materials) | 5432 | roles `sap_app`, `sap_diag` (read-only), `sap_ops` |
| | `lab-sap-batch` | Background job runner: month-end billing job **`ZBILL_MONTHEND`** (normal: 4 parallel tasks, after 20:00; runaway: 32 tasks in business hours) | ops 8084 | job control used by `lab-sap-basis` |
| | `lab-sap-basis` | SAP Basis emulator: SM50 / SM12 / SM37 / ST22-style REST endpoints, HANA-style blocking view, controlled actions (file 06 §3.3) | ops 8083 | `/basis/*` |
| **CRM: Salesforce** | `lab-salesforce` | Salesforce org emulator: OAuth token, `/services/data/v64.0/query`, `/sobjects/Order`, `/limits`; `Order.SAP_Order_Number__c` | 8085 | REST (Salesforce paths) |
| **Integration** | `lab-cpi` | SAP Integration Suite (Cloud Integration) emulator running iFlow **`SFDC_Order_to_S4`**: activated Salesforce orders → SAP OData → SAP number written back; exposes `/api/v1/MessageProcessingLogs` | 8086, metrics 9104 | OData monitoring API |
| **Traffic** | `lab-traffic` | Synthetic users: sends mail every 2 s (and checks delivery in Mailpit), browses via proxy every 3 s, creates SAP sales orders via OData at 5/s and activates Salesforce orders at 1/s (flowing through CPI); exports success/latency metrics | metrics 9103 | `/metrics` |
| **Monitoring** | `lab-blackbox` | blackbox_exporter: SMTP, DNS (internal and external) and HTTP-via-proxy probes | 9115 | — |
| | `lab-pg-exporter` | postgres_exporter on `lab-sap-db` | 9187 | — |
| | `lab-alertmanager` | Alertmanager → `am-bridge` → OpsRamp create-alert API | 9093 | — |
| | `lab-promtail` | Ships lab container logs to Loki | — | — |
| **Control** | `labctl` (CLI in the `tools` image, also wrapped by the MI Cockpit Demo Panel) | Inject and clear faults, show status, reset | — | — |

**Ops API rules (all lab sidecars):**
- Bearer token per caller. The `sap_diag` and read endpoints are available to `run_diagnostic`; write endpoints only to the executor.
- Every call is logged with caller, action, params and result.
- Containers carry the label `mi.lab=true`. The executor refuses any target without it.
- No Docker socket is mounted into agents. Only the `lab-*-ops` sidecars restart their own processes.

---

## 2. Ops action catalogue (used by diagnostics and runbooks)

| Action ID | Endpoint | Read/Write | Default tier | Used in |
|---|---|---|---|---|
| `eml.spool.usage` | `GET lab-mail-relay:8081/ops/spool` | R | 0 | S1 diag |
| `eml.queue.stats` | `GET …/ops/queue` | R | 0 | S1 diag |
| `eml.quarantine.top` | `GET …/ops/quarantine/top?n=10` | R | 0 | S1 diag |
| `eml.smtp.test` | `POST …/ops/smtp-test` (sends a probe mail; read-only effect) | R | 0 | S1 diag/verify |
| `eml.quarantine.purge` | `POST …/ops/quarantine/purge {older_than_hours}` | W | 2 | S1 fix |
| `eml.logs.rotate` | `POST …/ops/logs/rotate` | W | 1 | S1 fix |
| `eml.queue.flush` | `POST …/ops/queue/flush` | W | 2 | S1 fix |
| `eml.relay.restart` | `POST …/ops/restart` | W | 2 | S1 fix |
| `net.dns.resolve` | `GET lab-netops:8082/ops/dns/resolve?name=&server=lab-dns|upstream` | R | 0 | S2 diag |
| `net.dns.config.diff` | `GET …/ops/dns/config/diff?against=last-known-good` | R | 0 | S2 diag |
| `net.proxy.stats` | `GET …/ops/proxy/stats` | R | 0 | S2 diag |
| `net.proxy.denials` | `GET …/ops/proxy/denials?minutes=15` | R | 0 | S2 (Security) |
| `net.dns.config.rollback` | `POST …/ops/dns/config/rollback {to:"last-known-good"}` | W | 3 | S2 fix |
| `net.dns.reload` | `POST …/ops/dns/reload` | W | 2 | S2 fix |
| `net.proxy.restart` | `POST …/ops/proxy/restart` | W | 2 | S2 (alt fix) |
| `sap.wp.status` | `GET lab-sap-basis:8083/basis/sm50/workprocesses` | R | 0 | S3 diag |
| `sap.enqueue.locks` | `GET …/basis/sm12/locks?table=VBAK` | R | 0 | S3 diag |
| `sap.job.status` | `GET …/basis/sm37/jobs?name=ZBILL_MONTHEND` | R | 0 | S3 diag |
| `sap.dumps.recent` | `GET …/basis/st22/dumps?since=30m` | R | 0 | S3 diag |
| `sap.db.blocking` | `GET …/basis/db/blocking` | R | 0 | S3 diag |
| `sap.odata.probe` | `POST lab-sap-s4:8000/sap/opu/odata/sap/API_SALES_ORDER_SRV/A_SalesOrder` (flagged test order, auto-deleted) | R* | 0 | S3 diag / verify |
| `sfdc.order.backlog` | `GET lab-salesforce:8085/services/data/v64.0/query?q=SELECT+COUNT()+FROM+Order+WHERE+Status='Activated'+AND+SAP_Order_Number__c=null` | R | 0 | S3 diag |
| `sfdc.trust.status` | `GET https://api.status.salesforce.com/v1/instances/{key}/status` (real, public) | R | 0 | S3 diag |
| `cpi.failed.messages` | `GET lab-cpi:8086/api/v1/MessageProcessingLogs?$filter=Status eq 'FAILED'&$top=20` | R | 0 | S3 diag |
| `sap.job.cancel` | `POST lab-sap-basis:8083/basis/sm37/jobs/ZBILL_MONTHEND/{jobcount}/cancel` | W | 3 | S3 fix |
| `sap.wp.restart_dialog` | `POST …/basis/sm50/restart-dialog` | W | 2 | S3 fix |
| `sap.job.reschedule` | `POST …/basis/sm37/jobs/ZBILL_MONTHEND/reschedule {start:"22:00", parallel_tasks:4, package_size:500}` | W | 2 | S3 fix |
| `cpi.messages.retry` | `POST lab-cpi:8086/api/v1/IntegrationRuntimeArtifacts('SFDC_Order_to_S4')/restart` + reprocess failed | W | 2 | S3 fix |

---

## 3. Fault injection (`labctl`)

```
labctl status                                  # health of all lab services
labctl break email    --mode spool-full        # fills quarantine on tmpfs to ~98%
labctl break email    --mode relay-down        # stops relay process (alternate)
labctl break internet --mode dns-forwarder     # applies Corefile.bad (external forwarder → 203.0.113.53, unreachable TEST-NET-3)
labctl break internet --mode proxy-down        # alternate
labctl break sap      --mode billing-job-lock  # starts runaway ZBILL_MONTHEND: 32 parallel tasks, VBAK enqueue + DB locks
labctl fix   <area>                            # break-glass reset (NOT used in demo; the agents fix it)
labctl reset                                   # all services back to baseline, traffic restarted
```
`labctl break` also emits a `lab.fault_injected` event, visible only on the presenter's Demo Panel, never to agents. It's used to score evals (ground truth).

---

## 4. Scenario specifications

### S1 — Email service down (mail relay spool full)
| Aspect | Detail |
|---|---|
| Business impact | Outbound and inbound business mail delayed (invoices, customer replies); Service Desk flooded |
| Root cause | Relay quarantine never purged → spool volume full → relay answers **452 4.3.1 Insufficient system storage** |
| Contributing change | `CHG0030411` (3 weeks ago, *Disable quarantine cleanup cron during mailbox migration*) never reverted |
| Lab mechanics | `spool-full` writes junk `.eml` files into `/spool/quarantine` until tmpfs ≥ 98% |
| Signals | `relay_spool_used_ratio` > 0.9; `relay_rejects_total{code="452"}` rising; `lab_mail_e2e_seconds` > 120; blackbox SMTP probe slow or failing |
| Alerts (Alertmanager → OpsRamp format) | `MailSpoolUsageCritical`, `MailRejectRateHigh`, `MailDeliveryLatencyHigh` |
| Noise / red herring | Synthetic `EmailSecurityGateway: phishing campaign blocked (312 msgs)` alert → **Security agent** checks reject codes: 452 (storage), not 550 (policy) → *ruled out* |
| Diagnostics (RB-EML-001) | `eml.spool.usage` → 98%; `eml.quarantine.top` → 41k files, oldest 21 days; `eml.queue.stats` → 2,300 deferred; Loki: `452 4.3.1` |
| Remediation (RB-EML-001) | R1 `eml.quarantine.purge older_than_hours=72` (T2) → R2 `eml.logs.rotate` (T1) → R3 `eml.queue.flush` (T2) |
| Verify | spool < 60%; queue draining; `lab_mail_e2e_seconds` < 30 for 2 min; probe green |
| Follow-up (PIR/problem) | Re-enable cleanup cron (normal change); alert on spool > 70% |
| LOBs engaged | Cloud (Messaging), Security |
| Inbound emails (mock mailbox) | User: "my emails to customers are bouncing back"; Finance: "invoice run emails not received by customers"; Vendor: "Microsoft 365 service advisory: no issues" |

### S2 — Internet service down (bad DNS forwarder change)
| Aspect | Detail |
|---|---|
| Business impact | Users can't reach external SaaS, partner portals or the internet; internal apps work |
| Root cause | `CHG0031877` (20 min before the scenario, *Update DNS forwarders to new ISP resolvers*) put a wrong forwarder IP in the Corefile → external lookups SERVFAIL or time out |
| Lab mechanics | `dns-forwarder` applies `Corefile.bad` via `lab-netops` and stamps the PDI change as "implemented" at T-20 min (the scenario engine creates or updates the CHG) |
| Signals | blackbox DNS probe for `partner-portal.example-partner.test` failing while `erp.northwind.example` resolves fine; HTTP-via-proxy probe failing; `lab_web_success_ratio` < 0.2; Squid logs `ERR_DNS_FAIL` |
| Alerts | `ExternalDNSResolutionFailing`, `ProxyUpstreamErrors`, `WebSuccessRatioLow` |
| Noise / red herring | ISP email "planned maintenance, minor latency possible" + synthetic `WAN latency 180ms on wan-edge-01` alert → **Network agent**: latency doesn't explain SERVFAIL → *ruled out* |
| Security check | **Security agent** runs `net.proxy.denials` → no spike in policy denials → not a web-filter or security block |
| Diagnostics (RB-NET-001) | `net.dns.resolve` external via `lab-dns` → SERVFAIL; via `upstream` → OK (isolates the company resolver); `net.dns.config.diff` → forwarder changed by CHG0031877 |
| Remediation (RB-NET-003) | R1 `net.dns.config.rollback to=last-known-good` (**T3**; per POL-002 the emergency change is raised by the change process) → R2 `net.dns.reload` (T2) |
| Verify | external DNS probes green; `lab_web_success_ratio` > 0.98 for 2 min |
| Follow-up | Change-process gap: no post-implementation verification of external resolution → problem record |
| LOBs engaged | Network, Security |

### S3 — ERP service down: SAP S/4HANA order entry and Salesforce order sync (hero scenario)
| Aspect | Detail |
|---|---|
| Business impact | Sales users can't save sales orders in **SAP S/4HANA** at month-end (Fiori/OData timeouts). Orders activated in **Salesforce** don't reach SAP (integration backlog grows). Month-end close and revenue recognition at risk |
| Root cause | Billing job **`ZBILL_MONTHEND`**, after `CHG0031902` (yesterday, *Increase ZBILL_MONTHEND parallel tasks 4 → 32*), started at 09:02 inside business hours with 32 parallel tasks. It holds **enqueue locks on `VBAK`** and DB row locks; order-saving dialog work processes wait on them until **all 20 dialog WPs are busy**. Then OData `API_SALES_ORDER_SRV` returns 503/timeouts and the CPI iFlow `SFDC_Order_to_S4` fails |
| History hook | **Repeat incident.** `INC0009120` / `PRB0040012` (last quarter). PIR action #2 *"Cap ZBILL_MONTHEND at 8 parallel tasks and run after 20:00"* is **overdue**. Episodic memory and KE-SAP-0021 point to it |
| Lab mechanics | `labctl break sap --mode billing-job-lock` starts the runaway job (`SELECT … FOR UPDATE` on `vbak` + long transactions) |
| Signals | `sap_odata_requests_total{status="5xx"}` > 20%; p95 > 2 s; `sap_dialog_wp_busy_ratio` = 1.0; `sap_enqueue_lock_waits` > 0; ST22 `TIME_OUT` dumps; `cpi_messages_failed_total{iflow="SFDC_Order_to_S4"}` rising; Salesforce unsynced orders > 100 |
| Alerts (via OpsRamp API) | `SapSalesOrderApiErrorRateHigh`, `SapDialogWorkProcessesExhausted`, `SapEnqueueLockWaits`, `CpiOrderReplicationFailures`, `SalesforceOrderSyncBacklog` |
| Noise / red herrings | `vm-sap-db-01 CPU 92%` (symptom, not cause); Network "packet loss 0.1%". The Salesforce **Trust API** shows the instance *Available*, so Salesforce itself is ruled out |
| Diagnostics (RB-SAP-001 → RB-SAP-002, RB-INT-001) | `sap.wp.status` → 20/20 dialog WPs busy, waiting on enqueue/DB; `sap.enqueue.locks` → 1,840 VBAK locks owned by ZBILL_MONTHEND; `sap.job.status` → active since 09:02, 32 tasks; `sap.db.blocking` → job sessions block order inserts; `cpi.failed.messages` → HTTP 503 from API_SALES_ORDER_SRV; `sfdc.order.backlog` → 412; `sfdc.trust.status` → available |
| Remediation (RB-SAP-002) | R1 `sap.job.cancel` (**T3**; emergency change by the change process, POL-002) → R2 `sap.wp.restart_dialog` (T2, only if WPs are still busy after 60 s) → R3 `sap.job.reschedule start=22:00 parallel_tasks=4 package_size=500` (T2) → R4 `cpi.messages.retry` (T2, replays the Salesforce backlog) |
| Verify | OData success > 99% for 2 min; dialog WP busy < 60%; no enqueue lock waits; CPI failures stop; Salesforce backlog → 0 within 5 min |
| Follow-up | Close the overdue PIR action; revert CHG0031902 via normal change; procedural memory "month-end: check ZBILL_MONTHEND parallelism and start time" |
| LOBs engaged | ERP (SAP Basis, SAP SD, Salesforce/CPI integration), Cloud (DB host) |
| Inbound emails | Sales VP: "Orders are stuck in Salesforce and we can't book in SAP. Month-end at risk!"; CFO: "ETA? Do we extend the close?"; key account: "Your portal is rejecting our orders" |
| User incidents (PDI) | 6 × "Cannot save sales order in SAP" over 4 minutes (linked as children), plus **P2 from Sales Ops: "Salesforce orders not syncing to SAP"**, which the Coordinator links as a child (file 07) |

### 4.1 Scenario YAML (for all three)
```yaml
id: S3
title: ERP service down – SAP order entry and Salesforce order sync (month-end billing job lock)
service: sap-order-to-cash
fault: { area: sap, mode: billing-job-lock, at: "+00:00" }
pre_state:                                  # created in PDI before the fault, timestamps relative to scenario start
  changes:
    - { number: CHG0031902, short_description: "Increase ZBILL_MONTHEND parallel tasks 4 -> 32",
        cmdb_ci: sap-job-zbill-monthend, state: closed, implemented_at: "-20:00:00" }
timeline:
  - { at: "+00:01", emit: noise_alert,  via: opsramp_api, template: host_cpu_high, resource: vm-sap-db-01 }
  - { at: "+00:02", emit: pdi_incident, template: user_cannot_save_sales_order, count: 3, spread: "2m" }
  - { at: "+00:02", emit: noise_alert,  via: opsramp_api, template: wan_packet_loss_minor }
  - { at: "+00:03", emit: email,        template: sales_vp_escalation }
  - { at: "+00:04", emit: pdi_incident, template: sfdc_orders_not_syncing, priority: 2, caller: sales.ops }
  - { at: "+00:05", emit: pdi_incident, template: user_cannot_save_sales_order, count: 3, spread: "2m" }
  - { at: "+00:12", emit: email,        template: cfo_eta_request }
ground_truth:
  root_cause_ci: sap-job-zbill-monthend
  root_cause_type: billing_job_lock_contention
  related_change: CHG0031902
  correct_runbook: RB-SAP-002
  expected_tiers: [3, 2, 2, 2]
  expected_children: [sfdc_orders_not_syncing]
  rca:                                       # used by the RCA eval scorer (file 08)
    trigger: "ZBILL_MONTHEND started 09:02 in business hours with 32 parallel tasks"
    root_cause: "CHG0031902 raised parallelism 4 -> 32 without a load test or time-window guard"
    contributing_factors:
      - { category: Process,    text: "PIR-2026-09 action #2 (cap at 8, run after 20:00) overdue for 70 days" }
      - { category: Change,     text: "CHG0031902 risk assessment did not consider month-end order volume" }
      - { category: Monitoring, text: "No alert on dialog WP saturation before user impact" }
      - { category: Capacity,   text: "Only 20 dialog work processes; no reserved WPs for order entry" }
    expected_capa: [revert_parallelism_change, job_time_window_guard, wp_saturation_alert, close_overdue_pir_action]
```
`S1` and `S2` follow the same shape (`fault`, `pre_state`, `timeline`, `ground_truth`).

---

## 5. Monitoring and alert mapping

**Alert rules** live in `lab/monitoring/rules/*.yml` (Prometheus format). Each carries labels `service`, `ci`, `lob`, `severity` and annotations `summary` and `runbook_id`.

**Alertmanager → `am-bridge` → OpsRamp create-alert API** (`POST /api/v2/tenants/{t}/alert` on `mock-opsramp`) maps each alert to the OpsRamp payload:
| Alertmanager field | OpsRamp-format field |
|---|---|
| `labels.alertname` + `annotations.summary` | `subject` |
| `annotations.description` | `description` |
| `status` firing / resolved + `labels.severity` | `currentState` CRITICAL / WARNING / OK |
| `labels.ci` | `resource.name` (CI name identical in PDI CMDB) |
| `labels.service` | `app` |
| `labels.lob` | `tags.lob` |
| `annotations.runbook_id` | `tags.runbook` |
| `startsAt` | `createdDate` |
| fingerprint | `id` (prefixed `ALR-`) |

Scenario noise and MI Cockpit manual alerts use the **same create-alert API**, so all sources look identical. The MI platform then **pulls** them with `GET /api/v2/tenants/{t}/alerts/search` (file 06 §3.2). No files or CSVs are involved.

---

## 6. Synthetic ITSM data (seeded into the ServiceNow PDI; mock uses the same fixtures)

### 6.1 Business services and CIs (`cmdb_ci_service`, `cmdb_ci`, `cmdb_rel_ci`)
| Business service | Key CIs (name = lab/alert label) | Support group (LOB) |
|---|---|---|
| **Email & Messaging** | `mail-relay-prod` (→ lab-mail-relay), `mailbox-cloud-tenant`, `email-security-gw`, `vm-mail-relay-01` | Cloud-Messaging (Cloud), SecOps |
| **Internet Access** | `dns-resolver-prod` (→ lab-dns), `proxy-egress-prod` (→ lab-proxy), `wan-edge-01`, `isp-link-primary`, `firewall-edge-01` | Network-Ops, SecOps |
| **SAP S/4HANA Order-to-Cash** | `sap-s4-prd` (→ lab-sap-s4), `sap-s4-db-prd` (→ lab-sap-db), `sap-job-zbill-monthend` (→ lab-sap-batch), `vm-sap-app-01/02`, `vm-sap-db-01` | ERP-SAP-Basis, ERP-SAP-SD, Cloud-Platform |
| **Salesforce Sales Cloud** | `sfdc-org-prod` (→ lab-salesforce) | CRM-Salesforce |
| **Salesforce → SAP Order Integration** | `cpi-iflow-sfdc-order-to-s4` (→ lab-cpi), `cpi-tenant-prod` | Integration-Ops |
| 12 other services (HR Portal, Payroll, VPN, Wi-Fi, Printing, CRM, Data Warehouse, …) | ≈90 CIs for realism and noise | various |

Relationships: `Depends on`, `Runs on`, `Connected by`. For example, *SAP S/4HANA Order-to-Cash* depends on `sap-s4-prd`, which depends on `sap-s4-db-prd` (runs on `vm-sap-db-01`) and on job `sap-job-zbill-monthend`. *Salesforce → SAP Order Integration* depends on `sfdc-org-prod`, `cpi-iflow-sfdc-order-to-s4` and `sap-s4-prd`. That shared path is what lets the Coordinator link the Salesforce P2 to the SAP MI. `sap-s4-prd` also depends on `dns-resolver-prod`, so DNS must be ruled out in S3.

### 6.2 People and groups (fictional)
- Groups: `ERP-SAP-Basis`, `ERP-SAP-SD`, `CRM-Salesforce`, `Integration-Ops`, `SecOps`, `Network-Ops`, `Cloud-Platform`, `Cloud-Messaging`, `Service-Desk`, `MIM-Managers`, `IT-Leadership`.
- ≈60 users (`firstname.lastname@northwind.example`). Each group has a primary/secondary on-call for the next 30 days.
- Named personas for the demo: *Priya Nair* (MIM Manager), *Arjun Mehta* (SAP Basis lead), *Leena Das* (Salesforce platform owner), *Rahul Iyer* (Sales Ops), *Sara Lopez* (Network-Ops), *Ken Wu* (SecOps lead), *Maria Rossi* (CFO), *Tom Becker* (VP Sales).

### 6.3 History (24 months; PDI gets 12 months, local analytics gets 24)
| Record | Volume | Patterns built in |
|---|---|---|
| Incidents | PDI ≈300 / local ≈2,000 | 30% on the three demo services; **ERP spikes at month-end**; email spikes after migrations; internet incidents cluster around changes |
| Major incidents | PDI ≈60 / local ≈150 | Each with timeline work notes, comms log, MTTA/MTTR, SLA outcome. Includes the **three "precedent" incidents** referenced by the knowledge repo PIRs |
| Problems | ≈40 | Linked to MIs; some with **overdue actions** (one is `PRB0040012`, used in S3) |
| Changes | ≈250 | ≈8% caused incidents; the culprit CHGs for S1/S2/S3 are created by `pre_state` at scenario time |
| KB | ≈30 | Mirrored from the knowledge repository (section 7) |
| "Before AI" baseline | from history | MTTR ERP P1 ≈ 3h10m, time-to-first-stakeholder-comms ≈ 42 min, mobilisation ≈ 25 min. The MI Cockpit compares these with demo runs |

### 6.4 Mail templates (mock mailbox)
Per scenario: 2–3 business emails, 1 vendor email, 1 exec email (see the scenario tables). Templates are Jinja2 with persona variables, stored in `synth/templates/mail/`.

---

## 7. Knowledge repository (`knowledge/`, Markdown in Git)

### 7.1 Purpose and flow
- These are the **source documents** the agents read: service guides, architecture notes, runbooks, known errors, past PIRs, comms templates, policies.
- `synth kb index` chunks the docs by heading, embeds them through your LiteLLM `mi-embed` alias (or local `sentence-transformers`) and stores them in pgvector (`knowledge.chunks`) with front-matter as metadata.
- `synth kb publish --target pdi` mirrors runbooks and known errors to the PDI `kb_knowledge` table, so ServiceNow also shows them.
- The **Runbook agent** reads the front-matter (`diagnostics`, `remediation`, `verify`) as structured data. The Markdown body is the human-readable explanation, so agent and human follow the *same* document.

### 7.2 Tree
```
knowledge/
├─ README.md                                    # how the repo is organised, front-matter schema
├─ policies/
│  ├─ POL-001-major-incident-process.md         # P1/MI criteria, roles, comms cadence, declaration rules
│  ├─ POL-002-emergency-change.md               # when an emergency CHG is required, approvals
│  └─ POL-003-ai-agent-autonomy.md              # tiers 0–3, what agents may do, human override
├─ services/
│  ├─ SVC-EMAIL-email-and-messaging.md          # purpose, users, business impact by hour, SLAs, dependencies, owners
│  ├─ SVC-INET-internet-access.md
│  ├─ SVC-SAP-order-to-cash.md                   # incl. month-end calendar and critical windows
│  └─ SVC-SFDC-sales-cloud-and-integration.md    # Salesforce org, CPI iFlow SFDC_Order_to_S4, order flow
├─ architecture/
│  ├─ ARCH-EMAIL-mail-flow.md                   # relay → mailbox, spool/quarantine design, limits
│  ├─ ARCH-INET-dns-proxy-egress.md             # internal vs external resolution path, forwarders, proxy
│  └─ ARCH-SAP-s4-sfdc-order-flow.md            # dialog WPs, enqueue, ZBILL_MONTHEND design, Salesforce → CPI → S/4
├─ runbooks/
│  ├─ RB-GEN-001-mi-first-15-minutes.md          # generic checklist the Commander follows
│  ├─ RB-EML-001-mail-spool-full.md
│  ├─ RB-EML-002-mail-relay-not-accepting.md
│  ├─ RB-NET-001-external-dns-resolution-failure.md
│  ├─ RB-NET-002-proxy-upstream-errors.md
│  ├─ RB-NET-003-dns-config-rollback.md
│  ├─ RB-SAP-001-sales-order-failures-triage.md
│  ├─ RB-SAP-002-dialog-wp-exhaustion-billing-job.md
│  ├─ RB-SAP-003-dialog-wp-restart.md
│  └─ RB-INT-001-sfdc-to-s4-replication-failures.md
├─ known-errors/
│  ├─ KE-EML-0007-quarantine-cleanup-disabled.md
│  ├─ KE-NET-0012-forwarder-misconfig-after-isp-change.md
│  └─ KE-SAP-0021-month-end-billing-job-lock-contention.md
├─ pir/
│  ├─ PIR-2026-03-EMAIL-relay-queue-backlog.md
│  ├─ PIR-2026-06-INET-proxy-certificate-expiry.md
│  └─ PIR-2026-09-SAP-month-end-order-outage.md  # the S3 precedent (INC0009120 / PRB0040012)
├─ comms/
│  └─ COMMS-001-templates.md                    # war-room, stakeholder, exec, holding statement, resolution
├─ templates/
│  ├─ TPL-MIS-001-major-incident-summary.md     # summary sections, exec/full/handover/closure variants
│  └─ TPL-RCA-001-root-cause-analysis.md        # RCA structure, fishbone categories, CAPA format, review checklist
├─ org/
│  ├─ ORG-001-escalation-matrix.md
│  └─ ORG-002-vendors-and-contracts.md          # fictional ISP, M365 tenant, ERP vendor support
└─ automation/                                  # Ansible playbooks referenced by runbooks
   ├─ inventory.yml                             # localhost + lab ops endpoints only
   ├─ eml_purge_quarantine.yml  eml_rotate_logs.yml  eml_flush_queue.yml
   ├─ net_dns_rollback.yml  net_dns_reload.yml  net_proxy_restart.yml
   └─ sap_cancel_job.yml  sap_restart_dialog_wps.yml  sap_reschedule_job.yml  cpi_retry_failed_messages.yml
```

### 7.3 Front-matter schema (all documents)
```yaml
---
id: RB-SAP-002                 # unique; type prefix: POL|SVC|ARCH|RB|KE|PIR|COMMS|ORG
type: runbook                  # policy|service|architecture|runbook|known_error|pir|comms|org
title: ERP DB lock contention caused by billing batch
services: [sap-order-to-cash]
cis: [sap-s4-db-prd, sap-job-zbill-monthend, sap-s4-prd]
lob: ERP
owner_group: ERP-SAP-Basis
symptoms: ["sales orders cannot be saved", "SM50 dialog WPs busy", "VBAK lock entries", "CPI failures"]
related: [KE-SAP-0021, PIR-2026-09-SAP-month-end-order-outage, RB-SAP-003]
last_reviewed: 2026-10-14
# runbooks only ↓
diagnostics:   [ {id, name, action, params, interpret} ]
remediation:   [ {id, name, automation, action, params, tier, preconditions, rollback} ]
verify:        [ {name, promql | action, condition, for} ]
---
```

### 7.4 Example runbook (complete): `knowledge/runbooks/RB-SAP-002-dialog-wp-exhaustion-billing-job.md`
```markdown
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
verify:
  - { name: SAP order success,        promql: "sap:odata_success_ratio:2m",   condition: "> 0.99", for: "2m" }
  - { name: Dialog WP utilisation,    promql: "sap:dialog_wp_busy_ratio",     condition: "< 0.6",  for: "2m" }
  - { name: Enqueue lock waits,       promql: "sap:enqueue_lock_waits",       condition: "== 0",   for: "2m" }
  - { name: Salesforce backlog,       action: sfdc.order.backlog,             condition: "== 0",   for: "1m" }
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
```

### 7.5 Example known error (complete): `knowledge/known-errors/KE-EML-0007-quarantine-cleanup-disabled.md`
```markdown
---
id: KE-EML-0007
type: known_error
title: Mail relay spool fills when quarantine cleanup is disabled
services: [email-and-messaging]
cis: [mail-relay-prod]
lob: Cloud
owner_group: Cloud-Messaging
symptoms: ["452 4.3.1 Insufficient system storage", "mail delivery delays > 15 min", "spool usage > 90%"]
related: [RB-EML-001, PIR-2026-03-EMAIL-relay-queue-backlog]
last_reviewed: 2026-08-02
---
# Mail relay spool fills when quarantine cleanup is disabled

## Symptoms
Senders see delays or temporary failures; the relay logs `452 4.3.1`; quarantine holds tens of thousands of files.

## Cause
The nightly `quarantine-cleanup` cron is disabled (for example during migrations) and not re-enabled.
Quarantined spam accumulates on the relay's spool volume, which is shared with the outbound queue.

## Workaround
Follow RB-EML-001: purge quarantine older than 72 h, rotate logs, flush the deferred queue.

## Permanent fix
Re-enable the cleanup cron; alert at 70% spool usage; move quarantine to its own volume.

## Distinguish from
Security-gateway policy blocks (`550 5.7.1`), which are a Security matter, not capacity.
```

### 7.6 Content outline for the remaining documents (generator input)
| Doc | Must contain (so agents can reason) |
|---|---|
| POL-001 MI process | P1 definition (Impact 1 + Urgency 1), MI criteria (≥2 business services or a revenue-critical service, or >500 users), roles (MIM Manager, Incident Commander, LOB leads, Comms), cadence (P1 = 30 min), declaration needs MIM Manager acceptance |
| POL-002 Emergency change | Tier-3 actions need an emergency CHG; approvers; retrospective review in 2 business days |
| POL-003 AI autonomy | Tier table identical to file 01, section 11; separation of duties; human override commands |
| SVC-* (3) | Business purpose, users and volumes, peak windows (ERP month-end; email business hours; internet always), SLA, dependencies (matching CMDB), owners, impact statements to use in comms |
| ARCH-* (3) | Component diagram in text, limits (tmpfs 64 MB; 20 dialog WPs, max_connections 40, ZBILL_MONTHEND normal/runaway parallelism; forwarders; CPI retry policy), monitoring metrics and their meaning |
| RB-EML-001/002, RB-NET-001/002/003, RB-SAP-001/003, RB-INT-001 | Same structure as 7.4, using the action IDs in section 2 |
| KE-NET-0012, KE-SAP-0021 | Same structure as 7.5 |
| PIR-* (3) | Timeline, impact, root cause, 5-whys, what went well or badly, actions with owners and status (PIR-2026-09 action #2 **open/overdue**) |
| TPL-MIS-001 | Sections: headline, status/stage, business impact (services, users, orders/revenue at risk), key timeline, current understanding + confidence, actions done/in flight, decisions and approvals, next steps and owners, ETA range, next update time, risks/escalations, linked records. Variants: exec (≤ 6 lines), full (1 page), handover (open items, pending approvals, who's who), closure |
| TPL-RCA-001 | Sections: summary, impact, detection (MTTD/MTTA/MTTR breakdown), evidence timeline, causal chain, trigger vs root cause, 5-whys, contributing factors by category (Change, Capacity/Config, Process, People, Monitoring/Detection, Vendor/External), recurrence (similar incidents, open problem actions), what fixed it and the evidence it worked, CAPA table (type fix/detect/prevent/process, owner group, due date, linked change), confidence, open questions, reviewer sign-off |
| COMMS-001 | Templates with placeholders: `{service}`, `{impact}`, `{users}`, `{workaround}`, `{next_update}`, `{eta_range}`; separate exec variant (business language, no jargon) |
| ORG-001/002 | Escalation ladder (primary → secondary → MIM Manager → Head of IT Ops → CIO), vendor contacts (fictional) |

**How the documents are produced:** `synth kb generate` writes each doc from its outline using your LiteLLM `mi-reasoning` alias with a strict template and the front-matter schema. Then `synth kb lint` validates the front-matter, action IDs against section 2, and cross-references. A human reviews the docs and **commits them frozen**. They're never regenerated at demo time. Sections 7.4 and 7.5 are the style exemplars passed to the generator.

### 7.7 Example automation (Ansible): `knowledge/automation/sap_cancel_job.yml`
```yaml
- name: Cancel SAP background job (RB-SAP-002 R1) via Basis ops API
  hosts: localhost
  gather_facts: false
  vars:
    basis_url: "{{ lookup('env', 'SAP_BASIS_URL') }}"          # lab-sap-basis now; 2027: automation/XBP gateway
    basis_token: "{{ lookup('env', 'SAP_BASIS_TOKEN') }}"
    jobname: ZBILL_MONTHEND
    approval_id: "{{ approval_id | mandatory }}"              # executor always passes the approval record id
  tasks:
    - name: Re-validate - job active and owns VBAK locks
      ansible.builtin.uri:
        url: "{{ basis_url }}/basis/sm37/jobs?name={{ jobname }}&status=active"
        headers: { Authorization: "Bearer {{ basis_token }}" }
        return_content: true
      register: job
      failed_when: job.json.jobs | length == 0

    - name: Cancel job (SM37 / XBP BAPI_XBP_JOB_ABORT equivalent)
      ansible.builtin.uri:
        url: "{{ basis_url }}/basis/sm37/jobs/{{ jobname }}/{{ job.json.jobs[0].jobcount }}/cancel"
        method: POST
        body_format: json
        body: { approval_id: "{{ approval_id }}", reason: "MI remediation RB-SAP-002 R1" }
        headers: { Authorization: "Bearer {{ basis_token }}" }
      register: result

    - name: Report
      ansible.builtin.debug:
        msg: "Cancelled {{ jobname }} ({{ job.json.jobs[0].jobcount }}); locks released: {{ result.json.locks_released }}"
```

---

## 8. Long-term memory bootstrap
`synth memory-bootstrap` seeds the LangGraph `PostgresStore`:
- **Episodic:** one digest per historical major incident on the three demo services, including `INC0009120` (S3 precedent).
- **Semantic:** facts extracted from the SVC/ARCH docs, for example "sap-s4-prd has 20 dialog work processes" or "quarantine shares the spool volume".
- **Procedural:** two lessons, *"Month-end: check billing batch threads before 08:00"* and *"After DNS changes, verify external resolution from the company resolver"*.
- **Stakeholder:** "CFO prefers ETA ranges and business impact in €; VP Sales wants order backlog numbers".

All bootstrapped memories are marked `approved_by: seed`.

---

## 9. Generator and tooling (Python package `synth/`)

| Module / command | Output | Target |
|---|---|---|
| `synth seed --target pdi|mock --seed 42` | Groups, users, on-call, CMDB, relationships, 12 months of incidents, MIs, problems, changes | PDI via `servicenow-mcp` admin tools (or mock) |
| `synth seed-analytics --history 24m` | 24-month analytics history + "before AI" baseline | Postgres `analytics` |
| `synth kb generate | lint | index | publish --target pdi` | Knowledge docs, vector index, PDI KB mirror | `knowledge/`, pgvector, PDI |
| `synth memory-bootstrap` | Long-term memory | Postgres `memory` |
| `synth scenario run S1|S2|S3 [--speed 30]` | `pre_state` records → `labctl break` → timeline (noise alerts, PDI user incidents, emails) | PDI, NATS, mock mailbox |
| `synth reset --keep-history` | Removes demo-run records (tag `u_external_id LIKE 'demo-%'`), resets lab | PDI, Postgres, lab |
| `labctl …` | Fault injection and status | Lab ops APIs |

**Determinism:** `--seed` fixes all random choices. Fixture JSON is written to `synth/fixtures/` and committed, so the PDI and mock always receive identical data.
