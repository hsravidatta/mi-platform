# 00 · AI-Led Major Incident Management Prototype: Blueprint Index

**Version 0.9 · 6 December 2026** · the code that implements it lives in this repository (`mi-platform`) and four LOB agent repositories (`mi-agent-erp`, `-network`, `-security`, `-cloud`)

This set of documents is a **blueprint for generating the code and the application** of an AI-agent-led Major Incident Management (MIM) prototype. The AI agents act as the single IT MIM SPOC across the ERP, Security, Network and Cloud teams. The audience for the finished prototype is the executive leadership team (ELT), as a live demo and walkthrough.

## Where the blueprint and the build stand (v0.9)
Every plan document now opens with an **"As built (v0.9)"** section (or a status column) that says what the code
does today, where it deliberately differs from the plan, and what is still the target:
`01` §13 (status of every requirement, plus FR-46…57 added while building) · `02` §0 (the flow as built) ·
`03` §0 (lab, scenarios, data, knowledge) · `04` §0 (install, services, status of build steps B00–B26) ·
`06` §0 (the integrations actually used and their endpoints) · `07` §0 (intake, ownership, views, A2A) ·
`08` (Summary, Comms, Context and RCA agents) · `09` §0 (consolidated architecture) · `10` §0 (models, AI usage) ·
`11` §1 (status of each resilience pattern) · `13` (technology, as built vs target) · `14`, `15` (built features).

## Files
| File | What it answers | Main readers |
|---|---|---|
| `00_README_Blueprint.md` | Index, key decisions, how to use the blueprint | Everyone |
| `01_Architecture_and_Requirements.md` | Architecture, components (production map in miniature), Teams/Copilot/A2A, ServiceNow PDI, memory, agents, Temporal, approvals, observability, requirements, risks, path to production | Architects, leads |
| `02_Technical_Flow.md` | Step-by-step flow from **a P1 raised in ServiceNow** to PIR (Path A), plus the event-led path (B), side flows, sequence diagram, first end-to-end slice | Engineers |
| `03_Synthetic_Data_Lab_and_Knowledge.md` | The three scenarios (Email, Internet, ERP), lab services on the same Linux host, fault injection, alert rules, ops/runbook action catalogue, synthetic ServiceNow data, **knowledge repository** (Markdown runbooks, known errors, PIRs…), Ansible automation, memory bootstrap | Engineers, demo designer |
| `04_Build_Sequence_and_Installation.md` | Host install, repo layout, install/preflight/bootstrap scripts, `.env`, Makefile, Compose profiles, **build steps B00–B22** with "done when" tests, test pyramid, demo-day sequence | Engineers, coding agent |
| `05_MI_Cockpit_Spec.md` | **MI Cockpit** screens, data contracts, acceptance criteria, and the ELT demo walkthrough | UI engineers, presenter |
| `06_Integration_API_Reference.md` | **Real endpoint names and auth** for ServiceNow, OpsRamp, SAP S/4HANA + Basis, SAP Integration Suite, Salesforce (+ Trust API), Teams, Graph mail, A2A, LiteLLM; connector profiles; API-based event ingestion; what the audience sees in the demo | Engineers, platform owners |
| `08_Summary_and_RCA_Agents.md` | **Summary agent** (Major Incident Summary) and **RCA agent** (preliminary and final RCA, CAPA): inputs, method, output schemas, workflows, ServiceNow writes, evals | Engineers, Problem Management |
| `09_Final_Architecture.md` | The **final architecture**: layers, all agents, data and control flows, production mapping; companion diagram page | Everyone |
| `10_Models_and_AI_Stack.md` | Model tiers and aliases (Laya for fast grounded decisions; Claude Haiku/Sonnet/Opus 5.5 via your LiteLLM; Qwen3 embeddings/reranker), routing per agent, Laya fine-tuning and calibration, **git-pulled pinned model weights** | Engineers, architects |
| `11_Resilience_Patterns.md` | Netflix/Uber-inspired stability: prioritised load shedding, adaptive concurrency, breakers, retry budgets, degradation ladder, automated chaos, canary/shadow, SLOs, dead man's switch | Engineers, SRE |
| `12_Configuration_Guide.md` | **What to configure** for real systems: ServiceNow PDI, Teams channels + war room, agents, on-call roster, landscape, LiteLLM, sign-in (local + Entra ID) | Whoever deploys it |
| `13_Technology_Stack.md` | **Every tool and technology** (front end, back end, data, agents, integrations, delivery, security), with purpose and as-built vs target | Everyone |
| `14_Teams_Integrations_Agents_Workflow.md` | **Teams per MI** (war-room channel + meeting from ServiceNow, exec channel from the MIM manager, permissions), the **integrations** (ServiceNow modules, OpsRamp, Dynatrace, Splunk, AppDynamics), the **Context** and **Comms** agents, the **agent registry**, the **workflow** and its update cadence, and **white-labelling** | Whoever deploys it, agent owners, MIM leads |
| `16_Remediation_AWX_and_Vault.md` | **Remediation through AWX** (job templates, four checks, dry run, canary/batches, verify, rollback), the **vault** (local, HashiCorp/OpenBao, Azure Key Vault), hosts and target groups (Lab/Real), real lab hosts next to the emulation, scenario S4 | Whoever deploys it, automation and security teams |
| `17_Landscape_Review_and_Design.md` | **Landscape review** (proposal, not built): findings against the current design, whether the menu is needed, options and a target *Service health* design with proposed requirements and open decisions | Product owner, MIM lead |
| `15_Enterprise_Scale_and_UX.md` | **Scale** (hundreds of MIs, 50+ person war rooms, sizing knobs, load test), **usability** (role welcome, help on every page, shortcuts, focus mode, sortable lists) and **AI usage metering** (requests, input/output tokens, cost by MI, agent, model) | Whoever sizes and runs it, MIM leads, admins |
| `07_Multi_Incident_and_A2A.md` | Managing **multiple concurrent P1/P2** incidents (sync, watch mode, Incident Coordinator, fairness) and **A2A without admin or client ID/secret** (API key, tunnels, Copilot Studio steps, admin-free showcase) | Architects, engineers |

## Key decisions
| # | Decision | Where |
|---|---|---|
| D1 | **LangGraph** for all agent reasoning; **Temporal OSS** for durable, long-running orchestration (timers, approvals, cadences, weeks-long PIR tracking) | 01 §2, §10 |
| D2 | **ServiceNow PDI** is the real ITSM (MIM plugin, MIM Workbench), reached through our own `servicenow-mcp` server behind the MCP gateway; mock fallback with an identical contract | 01 §5 |
| D3 | **Your existing LiteLLM server** for all model calls (aliases `mi-reasoning`, `mi-fast`, `mi-embed`; per-agent keys). No LiteLLM container in this stack; record/replay lives in our `llm_client` | 01 §3 (C7), 04 B09 |
| D4 | Teams with **no admin**: Workflows webhook (out), outgoing webhook (in), Cockpit deep-link approvals. **Optional** Copilot Studio agent → **A2A** → our MI Commander, only if your licence and tenant policy allow | 01 §4 |
| D5 | Production-grade components in miniature: NATS, ContextForge MCP gateway, OPA, Keycloak, OpenBao, Redis (short-term memory), Postgres + pgvector (long-term memory), Presidio, OTel/Prometheus/Grafana/Jaeger/Loki, Langfuse | 01 §1, §3 |
| D6 | Three scenarios (**Email, Internet, ERP**) running as **real lab services on the same Linux host**: real faults, real alerts, real runbook fixes; everything else synthetic and fictional ("Northwind Global") | 03 |
| D7 | Integrations that need corporate admin get **manual triggers** that feed the same intake path as the future integration | 01 §7 |
| D9 | **Multiple P1/P2** handled concurrently: workflow per incident, P2 watch mode, Incident Coordinator for child/merge/major-event | 07 Part A |
| D10 | **No flat files.** Every event source is ingested by API pull (watermark) or push; emulators implement the vendor's real endpoints, so go-live is a base-URL and credential change | 06 |
| D11 | ERP = **SAP S/4HANA** (+ SAP Integration Suite) and **Salesforce**. The hero scenario spans both (demo lab) | 03 §4, 06 §3.3–3.5 |
| D12 | A2A uses **API-key auth** (Copilot Studio supports None / API key / OAuth). No client ID/secret; approvals over A2A need a one-time code | 07 Part B |
| D13 | Dedicated **Summary agent** (single source of facts for all comms) and **RCA agent** (evidence-based, human-approved, written to ServiceNow Problem) | 08 |
| D14 | **Model tiers by alias**: Laya (local, Apache 2.0) for typed decisions D1–D9 with escalation; Claude Haiku 5.5 / Sonnet 5.5 / Opus 5.5 via your LiteLLM for language and reasoning; local Qwen3 embeddings/reranker | 10 |
| D15 | MI Cockpit sign-in: **Entra ID brokered by Keycloak** + local accounts (break-glass); Entra switchable by flag | 05 §2 |
| D16 | Resilience is a feature: shedding, adaptive limits, breakers, outbox, kill switches, automated chaos, reduced-intelligence mode | 11 |
| D17 | **Single Linux host** runs the entire prototype (cloud SaaS and your LiteLLM stay external) | 04 §1 |
| D18 | **MI Cockpit as a command centre**: dashboard of running MIs + one workspace per MI (stage stepper lives inside the MI), live action tracker after every click | 05 §0 |
| D19 | **War room per declared MI** in the Cockpit (and `@MI` from Teams); the **Scribe** agent tags decisions, actions, customer impact and hypotheses, which feed the Summary and RCA agents | 05 §0, 12 §2.4 |
| D20 | **Roles by approval tier × domain** (MIM manager, LOB on-call lead, Application engineer, Windows/Linux engineer, Executive viewer) in `config/access.yaml`; the same file maps **Entra ID** users, app roles and groups | 05 §0.2–0.3, 12 §8 |
| D21 | Prototype signs in to **Entra ID directly** (OIDC + PKCE); Keycloak brokering stays the target when other apps share the login | 05 §0.3 |
| D22 | Cockpit built as **one vanilla-JS page** served by the API (no build chain) for the prototype; Next.js is the target | 13 §1 |
| D23 | **Settings, users, roles and SSO are managed in the MI Cockpit (Admin)**, stored in Postgres (secrets encrypted), applied live; `.env` and `access.yaml` are only the initial values | 12 §9 |
| D24 | **Automatic integration health checks** in a durable Temporal workflow, with step-by-step diagnostics, alerts and a banner for everyone | 12 §9–10 |
| D25 | **Teams per MI through Microsoft Graph with the MIM manager's delegated token** (ServiceNow supplies the channel links; outbox + Temporal sync; posting needs only user consent, reading messages/transcripts needs admin consent; transcript upload as the no-consent path). Workflows webhooks become the fallback. Supersedes D4 for posting | 14 §1 |
| D26 | ~~SolarWinds Orion via SWIS REST~~ superseded by D31 | 14 §2 |
| D27 | **Agent registry**: investigating agents are data, not code: registered at runtime from their A2A card, hosted anywhere, each with triggers, a tool allow-list and its own keys | 14 §3 |
| D28 | **Versioned MI workflow definition**, editable by admin / `workflow_admin`; a running MI keeps its version; human approvals cannot be removed | 14 §4 |
| D29 | **MI intake agent** pulls ServiceNow (changes every 5 s + a sweep of open major incidents every minute and at start-up); MIM Workbench *accepted* starts an already-declared MI; pollers survive ServiceNow outages | 12 §1.1 |
| D30 | **Aliases** for integrations (e.g. ServiceNow = IRIS / DSNow) shown everywhere people read text | 12 §1.2 |
| D31 | **Integrations limited to ServiceNow (MIM, Change, Problem, ITOM), OpsRamp, Dynatrace, Splunk, AppDynamics and Teams**; SolarWinds, CloudWatch and Azure Monitor reach the platform through OpsRamp; SAP/Salesforce become a demo lab | 14 §2 |
| D32 | **Context agent** owns the CMDB/change/problem/alert lookups (one pack per MI, refreshed); intake only detects, the Commander only decides | 14 §3 |
| D33 | **Comms agent**: initial update ≤ 15 min, then every 30 min or milestone; the MI owner approves and may edit; manual push for MIM managers; no auto-posting by default | 14 §4.2 |
| D34 | **One war-room channel per MI with its scheduled meeting** (from ServiceNow); the exec channel is the MIM team's own | 14 §1 |
| D35 | **White-labelling**: product name and dark/light logos | 14 §5 |
| D8 | Separation of duties: no LLM agent executes changes; a deterministic **executor** runs approved runbooks after an OPA check and re-validation | 01 §9, 03 §7.7 |

## As built (v0.9) vs blueprint
| Area | Running today | Still blueprint (target) |
|---|---|---|
| Scenarios | S3 SAP + Salesforce (self-healing, end to end); S1 Email (human-led, war room, *Mark resolved*); S1+S3 together; load test (200 MIs) | Email and Internet labs with self-healing runbooks (S2) |
| Agents | MI intake, **Context**, Commander, Runbook, Summary, **Comms**, Scribe, RCA, Executor + 4 LOB agents over A2A in their own repos; agent registry; workflow editor | Chat responder, PIR agent, memory consolidation, Laya decisions |
| Integrations | ServiceNow (MIM, Change, Problem, ITOM/AIOps), OpsRamp, Dynatrace, AppDynamics, Splunk, Microsoft Teams (Graph, delegated), Entra ID, LiteLLM — each with config, test, health and alias | Outlook mailbox, Copilot Studio |
| Cockpit | Dashboard (stage × priority grid), Incidents views with ownership and sorting, MI workspace (focus mode, context, updates, AI usage), war room for 50+, approvals, landscape, agents, workflow, history, RCA reports, governance, My AI usage; role welcome and help | Runbook-runs, knowledge viewer, insights, memory review pages |
| Identity | Local accounts + Entra ID (OIDC + PKCE) with role mapping; 10 demo users across 5 roles; managed in Admin | Keycloak broker, TOTP, OpenBao |
| Operations | Admin: integrations, health, SSO, users, roles, agents, AI models, **AI usage**, **performance & scale**, network, branding, audit; automatic health checks | Grafana dashboards, paging integration |
| Platform | FastAPI (multi-process), Temporal, LangGraph, NATS, Postgres (pooled), Redis, nginx TLS, Compose | OPA, MCP gateway, OTel stack, Langfuse, chaos tooling, multi-host (Kubernetes) |

## How to generate the application with a coding agent
1. Put these six files in `docs/` of an empty repository and give the coding agent access to the repo.
2. For each step **B00 → B22** in file 04:
   - Prompt: *"Implement build step Bxx from docs/04_Build_Sequence_and_Installation.md. Follow the conventions in section 2 and the referenced sections of docs/01–03 and 05. Write tests for the 'done when' criteria. Do not implement later steps."*
   - Run the step's commands and the "done when" checks yourself (manual 🔶 steps in ServiceNow, Teams and Copilot Studio are yours).
   - Commit as `Bxx: <title>`.
3. Keep `docs/decisions.md` for anything you decide differently (e.g. Copilot Studio go/no-go in B04). Update the blueprint when a decision changes it.
4. First visible milestone: **B13**, a P1 in ServiceNow becomes a declared major incident with triage in the MI Cockpit and Teams (file 02 §5).

## What's real vs synthetic in the demo
| Real | Synthetic / simulated |
|---|---|
| — | SAP S/4HANA, SAP Basis, SAP Integration Suite, Salesforce org (emulators with real API paths) |
| ServiceNow PDI (records, MIM Workbench, KB) | Company, people, history, documents (fictional) |
| Teams channel posts (delegated Graph) and @mention commands | OpsRamp source (alerts are OpsRamp-format, generated by real lab monitoring) |
| Lab services, their faults, metrics, logs and runbook fixes | Outlook mailbox (mock; optional real send via your Power Automate) |
| Temporal durability, OPA decisions, memory, traces | Paging/on-call acknowledgements |
