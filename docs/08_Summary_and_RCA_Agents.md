# 08 · Summary Agent and RCA Agent

| | |
|---|---|
| Version | 0.9 · 6 December 2026 (as-built notes below) · 0.5 |
| Read with | `01` §9 (agent roster), `02` (A11b, A19), `05` §4.14–4.15 (UI), `06` §3.1 (ServiceNow writes) |

How the work splits between the agents that "write things":

| Agent | Answers | When | Audience |
|---|---|---|---|
| **Summary agent** | *What is happening right now, and what's next?* | Continuously during the incident, and at closure | Everyone: execs, stakeholders, an incoming Incident Commander |
| **Comms agent** | *How do we tell each audience, on which channel, and when?* | On cadence and on demand | Teams, email (sends after approval) |
| **RCA agent** | *Why did it happen, and how do we stop it recurring?* | After resolution (preliminary → final) | Problem Management, LOB owners, auditors |
| **Scribe / PIR agent** | *What did we learn as an organisation?* | After the RCA is approved | ELT, process owners |

**Rule:** Comms never invents facts. It phrases the **latest Summary**. The PIR never re-derives cause. It builds on the **approved RCA**.

---

> **As built (v0.9).**
>
> **Summary agent** (`mi/agents/summary.py`): new version at declaration and every stage change; war-room decisions and
> customer-impact notes from the Scribe; it is now the **fact base** for the Comms agent and no longer posts by itself.
>
> **Comms agent** (`mi/agents/comms.py`, `CommsWorkflow` every 20 s): drafts the **initial notification** (due 15 min
> after declaration), then an update **every 30 min or at a milestone, whichever comes first** (cause identified,
> fix approved, fix applied, service recovering), and a **final update** at resolution. Each draft has a war-room text
> and an exec text (exec text optionally reworded by the model; numbers, names and times kept). The **MI owner**
> approves, edits or regenerates it; an edited draft is marked *stale* when a milestone happens instead of being
> overwritten; MIM managers can **Post update now**; an optional auto-post after N minutes. Posted to the war-room
> channel, the exec channel and the ServiceNow work notes; times in the configured time zone. Cadence is set on the
> Comms step in the Workflow editor.
>
> **Context agent** (`mi/agents/context.py`): the context pack (impact, changes with suspicious ones, problems, alerts,
> logs, history, KB) used by triage, LOB agents, comms and the RCA's **context section**.
>
> **RCA agent** (`mi/agents/rca.py`): runs at resolution — five whys (from the matching known error, otherwise a starter
> chain), contributing factors (suspicious changes from the context pack, SME hypotheses), ruled-out LOBs, what went
> well / to improve, approvals and waits, war-room contributions, timeline, preventive actions, root-cause statement from
> the human resolution note ("what fixed it?"); raises a ServiceNow problem and links the printable report
> `/reports/<INC>`. Every model call is metered (file 15 §5).
>
> Still the target: the preliminary → final RCA review flow, fishbone, problem tasks per CAPA, PIR agent and memory
> proposals.

## Part A — Summary agent (`agent-summary`)

### A1. Purpose
Maintains the **Major Incident Summary (MIS)**: one versioned, evidence-linked statement of the incident's current state, in several variants.

### A2. Inputs (read-only)
- **Incident state:** `MajorIncidentWorkflow` query; stage, approvals, actions.
- **Event log:** `mim.event` since the last version.
- **LOB lane findings** and the current root-cause hypothesis with its confidence.
- **Business impact signals:**
  - affected services (CMDB)
  - child incidents and user count (PDI)
  - order backlog (Salesforce)
  - SAP order failure rate (Prometheus)
- **Comms already sent**, so the summary stays consistent with what people were told.
- **Template:** TPL-MIS-001 (knowledge repo).

### A3. Triggers
| Trigger | Variant(s) produced |
|---|---|
| Stage change (DECLARED, root cause identified, MITIGATING, MONITORING, RESOLVED) | full + exec |
| Comms cadence tick (before the Comms agent drafts) | full + exec |
| On demand: MI Cockpit **Refresh now**, Teams `@MIM-Agent summary`, A2A `incident_summary` | requested variant |
| Shift handover (scheduled, or the "Handover" button) | handover |
| RESOLVED | closure |

### A4. Output schema (Pydantic; stored in `mim.summary`)
```json
{
  "incident": "INC0012345", "version": 4, "variant": "full",
  "generated_at": "2026-12-08T09:41:00Z", "next_refresh_at": "2026-12-08T10:11:00Z",
  "headline": "SAP order entry down at month-end; cause identified (billing job), fix awaiting approval",
  "stage": "MITIGATING", "priority": 1,
  "business_impact": {
    "services": ["SAP S/4HANA Order-to-Cash", "Salesforce → SAP Order Integration"],
    "users_affected": 640, "orders_blocked": 412, "revenue_at_risk_eur": 1850000,
    "evidence": ["evt_…", "metric:sap:odata_success_ratio:2m"]
  },
  "timeline_key_events": [ { "ts": "09:02", "text": "ZBILL_MONTHEND started with 32 tasks", "evidence": ["evt_…"] } ],
  "current_understanding": { "text": "Billing job locks VBAK and exhausts dialog WPs", "confidence": 0.86, "evidence": ["evt_…","chg:CHG0031902"] },
  "actions_done": [ … ], "actions_in_flight": [ { "id": "A-004", "text": "Cancel ZBILL_MONTHEND", "status": "awaiting approval" } ],
  "decisions": [ … ], "next_steps": [ { "text": "…", "owner": "ERP-SAP-Basis" } ],
  "eta": { "range": "10:15–10:45", "confidence": "medium", "basis": "runbook RB-SAP-002 median 18 min" },
  "risks_escalations": [ "Month-end close if not restored by 18:00" ],
  "linked_records": ["INC…", "CHG0031902", "PRB0040012"],
  "changed_since_previous": [ "Root cause confidence 0.62 → 0.86", "A-004 requested" ]
}
```
**Variants:**
- **Exec:** ≤ 6 lines, business language, impact in users/orders/€, ETA range.
- **Handover:** open items, pending approvals, who's who.
- **Closure:** total impact, duration, resolution and the RCA due date.

### A5. Method (LangGraph `summary` graph)
1. **Collect** inputs (deterministic code, no LLM).
2. **Compute** the impact numbers (deterministic: counts and sums from PDI and Prometheus; the LLM never does the arithmetic).
3. **Draft** with `mi-fast` (exec) / `mi-reasoning` (full), with the template and a "cite event IDs for every statement" instruction.
4. **Ground check:** each statement must map to at least one cited event, metric or record. Uncited statements are dropped or rewritten as "unconfirmed".
5. **Diff** against the previous version → `changed_since_previous`.
6. **Persist:** `mim.summary` (new version). The PDI gets a work note with the exec variant, and an attachment `MI-Summary-v{n}.md` via the Attachment API. SSE event `summary_updated`.

### A6. Guardrails
- No ETA without a basis (runbook history or the executor's progress); otherwise "ETA under assessment".
- Security need-to-know: no indicators of compromise in exec or stakeholder variants.
- Presidio PII scrub before anything leaves the platform.
- The Summary agent doesn't send messages. Only the Comms agent sends, after approval where required.

---

## Part B — RCA agent (`agent-rca`)

### B1. Purpose
Produces an **evidence-based root cause analysis**. The work runs in two passes:
- **Preliminary RCA**, due by resolution + 24 h (demo-scaled to minutes).
- **Final RCA**, due within 5 business days, after Problem Manager review.

The result is written to the ServiceNow **problem** record, with **problem tasks** for each corrective or preventive action (CAPA).

> Distinct from the Commander's *working diagnosis* during the incident, which aims at **restoring service fast**. The RCA agent works after the fact, with full evidence, and aims at **preventing recurrence**.

### B2. Inputs (read-only)
| Input | Source / tool |
|---|---|
| Complete event log, approvals, runbook executions and their verify results | `mim.event`, executor records |
| Alerts with first-seen/clear times | OpsRamp API (`alerts/search`, by incident window) |
| Metrics windows (e.g. dialog WP busy ratio, OData error rate, from T-2 h to resolution + 1 h) | Prometheus via `opsramp-mcp.query_metrics` |
| Logs around the trigger | Loki via `opsramp-mcp.search_logs` |
| Changes on the affected CIs (last 14 days), including CHG0031902 | ServiceNow `change_request` |
| CMDB dependency graph | ServiceNow `cmdb_rel_ci` |
| Similar past incidents, problems, overdue PIR actions | pgvector history + ServiceNow `problem`, `problem_task` |
| Known errors, architecture and runbooks | Knowledge repo (KE-*, ARCH-*, RB-*) |
| Comms timeline (detection-to-communication delays) | `x_mim_ai_comms` |

### B3. Method (LangGraph `rca` graph, each node writes structured output)
1. **Evidence timeline.** Merge and order all evidence. Mark **first symptom**, **detection** (first alert), **user impact start**, **MI declared**, **mitigation started**, **service restored**. Compute MTTD, MTTA, MTTR and their gaps.
2. **Trigger identification.** The event that started the failure: the earliest anomaly in the causal window, cross-checked with changes and jobs (S3: ZBILL_MONTHEND start at 09:02 with 32 tasks).
3. **Causal chain.** Trigger → mechanism → symptom → impact, each link backed by evidence. For S3: job with 32 tasks → VBAK enqueue + DB locks → dialog WPs wait → 20/20 busy → OData 503 → CPI failures → Salesforce backlog.
4. **Fix validation (counterfactual check).** Did the remediation target the claimed cause, and did the metrics recover *because of it*? Compare the verify metrics before and after each action. If recovery came before the action, the cause is downgraded.
5. **5-whys.** From the impact down to a root cause the organisation can control (S3 ends at: the change raised parallelism without a load test or time-window guard).
6. **Contributing factors (fishbone).** Categories: **Change**, **Capacity/Config**, **Process**, **People**, **Monitoring/Detection**, **Vendor/External**. Each factor has evidence.
7. **Recurrence check.** Similar incidents (pgvector) and open or overdue problem actions. S3 finds PRB0040012 action #2 overdue, so the RCA flags a **repeat incident** with a process failure.
8. **CAPA.** Corrective and preventive actions, each with type (fix / detect / prevent / process), owner group (from the CMDB support group), due date (by tier) and a link to a change where needed. Duplicates of existing open actions are merged.
9. **Confidence and open questions.** A score per claim plus an overall score; open questions for human follow-up (e.g. "confirm CHG0031902 risk assessment with CAB").
10. **Self-review.** A second pass with `mi-reasoning` acting as a critic against the RCA review checklist (TPL-RCA-001): unsupported claims, blame language, missing categories, untestable actions.

### B4. Output schema (stored in `mim.rca`; rendered with TPL-RCA-001)
```json
{
  "incident": "INC0012345", "problem": "PRB0041377", "stage": "preliminary",
  "summary": "…",
  "impact": { "duration_min": 58, "users": 640, "orders_delayed": 412 },
  "detection": { "mttd_min": 3, "mtta_min": 2, "mttr_min": 58, "gaps": ["No WP-saturation alert before user impact"] },
  "timeline": [ { "ts": "09:02:11", "kind": "job_start", "text": "ZBILL_MONTHEND started, 32 tasks", "evidence": ["log:…"] } ],
  "trigger": { "text": "…", "evidence": [...] },
  "causal_chain": [ { "from": "…", "to": "…", "evidence": [...] } ],
  "root_cause": { "text": "CHG0031902 raised parallelism 4→32 without load test or time-window guard", "confidence": 0.84, "evidence": ["chg:CHG0031902", "…"] },
  "five_whys": [ "…", "…", "…", "…", "…" ],
  "contributing_factors": [ { "category": "Process", "text": "PIR-2026-09 action #2 overdue 70 days", "evidence": ["prb:PRB0040012"] } ],
  "fix_validation": { "action": "A-004 cancel job", "metric": "sap:dialog_wp_busy_ratio", "before": 1.0, "after": 0.31, "verdict": "consistent" },
  "recurrence": { "is_repeat": true, "similar": ["INC0009120"], "open_actions": ["PRB0040012#2"] },
  "capa": [ { "id": "CA-1", "type": "prevent", "text": "Guard: ZBILL_MONTHEND may not start 08:00–20:00", "owner_group": "ERP-SAP-Basis", "due": "2026-12-15", "change": null } ],
  "open_questions": [ "…" ],
  "review": { "status": "pending", "reviewer": null }
}
```

### B5. Workflow (`RCAWorkflow`, Temporal, long-running)
```
RESOLVED ──▶ start RCAWorkflow(mi-{INC}-rca)
   ├─ activity: build_preliminary_rca (rca graph)           due: resolve + 24 h (demo-scaled)
   ├─ wait_condition(review_decision, timeout=…)            reminders → escalate to Problem Manager lead
   │     request_changes → re-run affected nodes with reviewer notes
   ├─ on approve_preliminary: PATCH problem (cause_notes, workaround), POST problem_task per CAPA
   ├─ durable timer until final due (5 business days) or early "finalise"
   ├─ activity: build_final_rca (adds any new evidence, CAPA status)
   ├─ wait_condition(approve_final)
   └─ on approve_final: PATCH problem (fix_notes, known_error=true if applicable), attach RCA doc,
                        start PIRWorkflow, send memory proposals (lessons → procedural/semantic memory)
```

### B6. Guardrails
- **Nothing is written to ServiceNow before human approval.** The Problem Manager role (Keycloak `mim_manager` or a dedicated `problem_manager`) approves.
- **Blameless language.** The self-review rejects person-blaming phrasing; factors describe systems and processes.
- Every claim cites evidence; claims below 0.5 confidence go into *open questions*, not findings.
- CAPA owners come from CMDB support groups only (no invented names).

### B5a. Known errors
A known error feeds the five whys only when it is about this system: its CIs or services intersect the MI's
impact, or — for an incident without a CI — one of them is named in the incident. Shared words alone (e.g.
"orders … down") no longer pull another system's known error into the RCA. The cause statement drops the
"(n/m diagnostics positive)" suffix.

### B6a. Fishbone diagram
The report has a **Fishbone (contributing factors by category)** section after the five whys: an inline SVG (prints and
e-mails with the report) with the effect at the head and six bones — Change & release, Technology & capacity,
Process & runbooks, People & knowledge, Monitoring & detection, Vendors & external. Each bone lists up to three facts
taken **only from records** (changes, capacity metrics, runbook match and approvals, war-room roster, alerts and
detection time, vendor CIs); a bone with nothing on record says *none recorded* rather than guessing.

### B6b. Upload to the ServiceNow problem record
When the RCA is drafted, `upload_rca` finds the MI's problem — `incident.problem_id`, then a problem whose
`first_reported_by_task` is the incident, then the platform's external id — and, per Admin → ServiceNow:

| Setting | Values | Default |
|---|---|---|
| `rca_problem_mode` | `existing_or_create` · `existing_only` · `create` · `off` | existing_or_create |
| `rca_problem_fields` | write `cause_notes` (statement + five whys), `fix_notes`, work note with preventive actions | on |
| `rca_problem_attach` | attach `RCA-<INC>.html` (an older copy is replaced) | on |

A problem the platform opens is linked back through `incident.problem_id`. The outcome shows on the Report tab
(pill + **Upload to problem** button for a manual re-upload) and in the timeline (`rca_uploaded` / `rca_upload_failed`).
The ServiceNow emulator opens a problem when an MI is accepted (`SN_PROBLEM_AUTOCREATE`, default on), as many
instances do through a business rule, and implements the Attachment API.

### B7. Evaluation
The scorer (`evals/scorers/rca.py`) compares output against the scenario `ground_truth.rca` (file 03):
- trigger matched
- root cause matched (semantic similarity ≥ 0.8 + key entities, e.g. `CHG0031902`)
- contributing factors recall (≥ 3 of 4)
- CAPA covers `expected_capa`
- zero uncited claims
- zero blame phrases

The step B20 gate requires all of these for S1–S3.

---

## Part C — Changes to other components
| Component | Change |
|---|---|
| Comms agent | Reads `mim.summary` (latest, approved facts) and never queries raw state for facts |
| Scribe / PIR agent | Builds the PIR from the **approved RCA**; adds "what went well / badly", the comms review and organisational learnings |
| `servicenow-mcp` | New tools `attach_file` (T1), `update_problem` (T1, only with an RCA approval id), `create_problem_task` (T2) |
| OPA | `update_problem` / `create_problem_task` require `context.rca_approval_id` with status approved |
| Memory | Approved RCA lessons → procedural memory (playbooks) and semantic memory (estate facts), through the memory review queue |
| MI Cockpit | Summary panel (05 §4.14), RCA workbench (05 §4.15) |
| A2A | `incident_summary` skill returns the latest exec/full summary; new read skill `get_rca(inc)` |
| Keycloak | Optional role `problem_manager` |
