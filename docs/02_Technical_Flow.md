# 02 · Technical Flow — from a P1 in ServiceNow to PIR

| | |
|---|---|
| Version | 0.9 · 6 December 2026 (§0 = the flow as built; §1–§5 = the blueprint flow, still the target) |
| Read with | `01_Architecture_and_Requirements.md` (components C1–C20, MCP servers M1–M6) |

There are two ways an incident enters the system. Any number of P1/P2 incidents can run at the same time: each gets its own workflow, and the **Incident Coordinator** links related ones (file 07, Part A). **Build Path A first.** It's the simplest end-to-end slice and starts exactly where you asked: a Priority 1 incident in ServiceNow. Path B (event-led) reuses everything from step A5 onwards.

---

## 0. As built (v0.9): a major incident from ServiceNow to RCA

| # | Component | What happens (as built) |
|---|---|---|
| 1 | ServiceNow (alias e.g. "DSNow") | A P1 is raised, or a MIM manager proposes/accepts a major incident in the MIM Workbench. ServiceNow creates the **war-room Teams channel with its scheduled meeting** and writes both links on the incident |
| 2 | `ITSMSyncWorkflow` (MI intake agent) | Reads incident changes every **5 s** (watermark on `sys_updated_on`) and **sweeps** every minute and at start-up for active P1s and MIs proposed/accepted (query in Admin → Integrations → ServiceNow) → NATS `events.itsm` |
| 2b | `OpsRampPollWorkflow` | Pulls `alerts/search` every 5 s → NATS `events.alerts`; correlated critical alerts can raise the P1 themselves (Path B) |
| 3 | Intake router | Dedup, then `MajorIncidentWorkflow(id="mi-<INC>")` — one durable workflow per MI; a P2/P3 on the same CI/service as a running MI is linked as a **child**; other P2s are **watched** |
| 4 | **Context agent** | Builds the MI's context pack: CMDB impact (with sibling dependencies), changes in 72 h with suspicious ones flagged (ended/started within 48 h, emergency), open problems, ITOM/OpsRamp/Dynatrace/AppDynamics/Splunk signals, similar MIs and KB. Refreshed every 10 min |
| 5 | MI Commander (triage) | Recommends declaring with evidence from the context pack → approval card in the Cockpit, Teams and ServiceNow |
| 6 | MIM manager | Approves the declaration (and becomes **owner** if nobody owns the MI) — or accepts it in ServiceNow |
| 7 | Workflow (declared) | War room opened with the on-call SMEs; **Summary v1**; **Comms agent** drafts the **initial notification** (due at 15 min) |
| 8 | LOB agents (A2A) + Runbook agent | ERP / Network / Security / Cloud investigate in parallel (context pack attached); the Runbook agent runs read-only diagnostics and proposes tiered steps |
| 9 | Approvals → Executor | Each step needs an approval of the right tier and domain; only the executor (or AWX) writes; change records are your process's — the platform links the ones it finds, read only |
| 10 | Comms agent | Next update every **30 min or at a milestone, whichever first**; the owner approves, edits or posts now; posts to the war-room channel, the exec channel and ServiceNow work notes |
| 11 | Resolve | Agents verify recovery, or the owner uses **Mark resolved** ("what fixed it?" → resolution note and RCA root cause). Resolution in ServiceNow with a valid close code; retry and direct-resolve fallback |
| 12 | RCA agent | RCA report (timeline, five whys, contributing factors, preventive actions, context section) and a ServiceNow problem; **final update** posted by the Comms agent |
| — | Throughout | Every step is an event (Postgres) streamed live to the Cockpit; AI calls are metered (file 15 §5); pollers self-heal |

## 1. Path A — human-led: P1 raised in ServiceNow (build this first)

| # | Actor / component | What happens | Data / message |
|---|---|---|---|
| A1 | Service Desk user (PDI UI) | Creates an incident: *"Cannot save sales orders in SAP – all sales users"*. Sets **Impact = 1, Urgency = 1**; ServiceNow computes **Priority = 1 – Critical**. Sets CI `sap-s4-prd` and service *SAP S/4HANA Order-to-Cash* | `incident` record INC00xxxxx |
| A2 | (Optional) same user | Clicks **Propose Major Incident** (MIM plugin) → `major_incident_state = proposed` | — |
| A3 | `ITSMSyncWorkflow` (Temporal, polling the PDI every 10 s via `servicenow-mcp`) | Query: `active=true^priorityIN1,2^sys_updated_on>{watermark}` (plus any `major_incident_state` change). Finds the new P1 (and any P2) | Table API GET |
| A4 | `ITSMSyncWorkflow` → NATS | Publishes the canonical event `itsm.incident.p1_created` (or `itsm.mi.proposed`) to stream `ITSM` | event envelope (file 01, section 9) |
| A5 | `intake-router` (NATS consumer) | Dedup key in Redis `SETNX mi:dedup:{INC}` (TTL 24 h); **signal-with-start** `MajorIncidentWorkflow(id="mi-{INC}")`, signal `itsm_change` | Temporal |
| A6 | `MajorIncidentWorkflow` | State `DETECTED → QUALIFYING`. Starts activity `run_triage` | — |
| A7 | Triage graph (LangGraph, Commander) | Calls tools via ContextForge (each call authorised by OPA): `get_incident`, `get_ci_relationships` (impact walk: sap-s4-prd → sap-s4-db-prd → host; Salesforce → CPI iFlow → SAP), `list_alerts` (correlated lab alerts in window), `similar_incidents` (pgvector), `recall_memory`. Produces an MI recommendation with impacted services, evidence and confidence | Redis working memory `mi:inc:{INC}:ctx` updated |
| A8 | Workflow | If not yet proposed → starts **`ApprovalWorkflow`** (Tier 2: "Declare Major Incident") → posts approval card to Teams + MI Cockpit; tool `propose_major_incident` sets `major_incident_state=proposed` in the PDI | `x_mim_ai_action` A-001 |
| A9 | MIM Manager (human) | **Accepts** in the PDI **MIM Workbench**, *or* MI Cockpit, *or* Teams card / `@MIM-Agent approve A-001` | PDI `major_incident_state=accepted` |
| A10 | `ITSMSyncWorkflow` / API | Detects acceptance → signal `approval_decision` → `ApprovalWorkflow` completes → parent workflow `DECLARED` | — |
| A11 | Workflow: **mobilise** | (a) work note "MI declared" in PDI; (b) Teams war-room card (Workflows webhook); (c) child workflows start: `LOBInvestigationWorkflow` ×N (LOBs chosen by triage: ERP + Cloud), `CommsCadenceWorkflow`, `SLAWatchWorkflow`; (d) on-call engineers "paged" (simulated) | — |
| A11b | **Summary agent** | Writes **Major Incident Summary v1** (exec + full variants) from triage and declaration facts; attaches it to the PDI incident; the Comms agent uses it for the first stakeholder update. Refreshed on every stage change and cadence tick (file 08) | `mim.summary` v1, PDI attachment |
| A12 | LOB agents + **Runbook agent** (parallel) | Each LOB agent forms hypotheses from metrics (Prometheus), logs (Loki), recent changes (PDI). The Runbook agent finds the matching runbook/known error in the knowledge repo and runs its **read-only diagnostic steps** (`run_diagnostic`, Tier 0) against the lab, e.g. SM50 work processes, SM12 locks, SM37 job status | findings → signal `lob_finding` |
| A13 | Commander graph | Merges findings → root-cause hypothesis with evidence and confidence; picks remediation runbook(s) | timeline events |
| A14 | Workflow | For each proposed remediation → `ApprovalWorkflow` (Tier 2 or 3 per runbook front-matter). Change records are not raised by the platform; change numbers found in AWX jobs or the war room are linked (read only) | `x_mim_ai_action` A-00n |
| A15 | Approver (human) | Approves (MI Cockpit / Teams / PDI). Escalation timers run if nobody answers | signal `approval_decision` |
| A16 | Executor (non-LLM) | `revalidate_preconditions` → OPA check against the approval record → **ansible-runner** playbook → lab ops API (e.g. terminate blocking sessions, restart workers) → output streamed to the MI Cockpit | runbook run log |
| A17 | Verification | Executor runs the runbook's **verify** steps; Prometheus probes go green; Alertmanager sends *resolved* → adapter → NATS → signal `new_alert(cleared)` | — |
| A18 | Workflow | `MITIGATING → MONITORING` (monitoring window, demo-time scaled) → `RESOLVED`; `resolve_incident` in PDI with close code and notes; final comms (Teams + email) | PDI incident state 6 |
| A19 | `RCAWorkflow` + **RCA agent** | Final Major Incident Summary (closure variant) → **preliminary RCA**: evidence timeline, causal chain, 5-whys, contributing factors, recurrence check (finds overdue PRB0040012 action), CAPA → Problem Manager reviews in the MI Cockpit → **final RCA** written to the PDI `problem` (`cause_notes`, `fix_notes`, workaround) + `problem_task` per CAPA | `problem`, `problem_task` |
| A19b | `PIRWorkflow` (Scribe/PIR agent) | PIR assembled from the approved RCA + timeline + comms review → `ActionItemTrackingWorkflow` per action (runs for weeks) → **memory proposals** to the review queue | memory review |
| A20 | Throughout | `CommsCadenceWorkflow` posts updates on schedule; `SLAWatchWorkflow` raises warnings; every step is written to `mim.event`, streamed to the MI Cockpit over SSE, and mirrored as PDI work notes | — |

## 2. Path B — event-led: the fault creates the incident

| # | What happens |
|---|---|
| B1 | Presenter runs `labctl break sap --mode billing-job-lock` (or the MI Cockpit Demo Panel button). The runaway `ZBILL_MONTHEND` job starts holding VBAK enqueue locks and DB locks |
| B2 | Prometheus: SAP OData `API_SALES_ORDER_SRV` errors and latency rise, dialog WPs 20/20 busy, enqueue lock waits, CPI `SFDC_Order_to_S4` failures, Salesforce backlog. Alert rules fire in **Alertmanager** |
| B3 | Alertmanager → `am-bridge` → **OpsRamp create-alert API** (`POST /api/v2/tenants/{t}/alert` on `mock-opsramp`); the scenario engine adds noise alerts the same way. **`OpsRampPollWorkflow`** pulls `GET /api/v2/tenants/{t}/alerts/search` every 15 s → NATS `ALERTS` (file 06 §3.2) |
| B4 | `AlertCorrelationWorkflow` (per service, 2-minute window, demo-scaled) clusters alerts. Above the threshold it calls `servicenow-mcp.create_incident` (Impact 1/Urgency 1 → **P1**) with the alert cluster attached |
| B5 | Continues at **A3/A5**: the new P1 is picked up exactly like a human-raised one, so both paths converge on one code path |

## 3. Side flows (any time during the incident)
| Trigger | Path |
|---|---|
| `@MIM-Agent status` in Teams | Outgoing webhook → `/teams/outgoing` (HMAC) → NATS `CHAT` → Temporal **query** → reply via Workflows webhook |
| Copilot Studio "What's the ERP outage status?" (optional) | Copilot Studio → A2A → `mi-a2a` → Temporal query → A2A response |
| Exec email "ETA?" (manual inject) | Mail inject → NATS `MAIL` → signal `new_email` → Comms agent drafts a reply → approval → send |
| Human `takeover` / `pause` | MI Cockpit, Teams or A2A → signal `command` |
| Worker killed (chaos) | Temporal re-dispatches activities to the surviving worker; no lost state |
| PDI unreachable | `ITSMSyncWorkflow` retries with backoff; the operator flips `ITSM_ADAPTER=mock` |

## 4. Sequence diagram (Path A, condensed)

```mermaid
sequenceDiagram
    autonumber
    actor SD as Service Desk
    participant SN as ServiceNow PDI
    participant SY as ITSMSyncWorkflow
    participant NA as NATS
    participant IR as intake-router
    participant MI as MajorIncidentWorkflow
    participant AG as Agents (LangGraph)
    participant GW as MCP Gateway + OPA
    actor MM as MIM Manager
    participant EX as Executor (Ansible)
    participant LAB as Lab services

    SD->>SN: Create incident (Impact 1, Urgency 1 → P1)
    SY->>SN: Poll Table API (watermark)
    SY->>NA: itsm.incident.p1_created
    NA->>IR: deliver
    IR->>MI: signal-with-start mi-INC
    MI->>AG: run_triage
    AG->>GW: get_incident / get_ci_relationships / list_alerts / similar_incidents
    GW->>SN: Table API (allowed by OPA)
    AG-->>MI: MI recommendation + evidence
    MI->>GW: propose_major_incident (approved action A-001 pending)
    MM->>SN: Accept in MIM Workbench
    SY->>MI: signal approval_decision
    MI->>AG: LOB + Runbook agents (parallel)
    AG->>GW: run_diagnostic (read-only runbook steps)
    GW->>LAB: ops API (read)
    AG-->>MI: root cause + proposed runbook (T3)
    MI->>MM: approval card (Teams / Cockpit)
    MM-->>MI: approve
    MI->>EX: execute_runbook (after OPA + revalidation)
    EX->>LAB: remediate + verify
    LAB-->>NA: alerts resolved
    MI->>SN: resolve incident, work notes
    MI->>AG: Summary (closure) → RCA (preliminary → review → final) → PIR → problem tasks → memory proposals
```

## 5. Minimum end-to-end slice (first milestone)
Build only what's needed for **A1 → A11** with one LOB agent and no remediation:
1. PDI with the MIM plugin, `servicenow-mcp` (read + `add_work_note` + `propose_major_incident`)
2. `ITSMSyncWorkflow`, NATS, `intake-router`, `MajorIncidentWorkflow` (DETECTED → DECLARED)
3. Triage graph with your LiteLLM server
4. Teams Workflows card
5. A minimal MI Cockpit timeline (SSE)

**Done when:** creating a P1 in the PDI produces, within 60 seconds, a triage summary in the MI Cockpit and Teams, and a "Proposed" major incident in the MIM Workbench. Accepting it there flips the MI Cockpit to DECLARED. This is build step **B13** in file 04.
