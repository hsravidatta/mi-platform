# 01 · Architecture and Requirements — AI-Led Major Incident Management (MIM) Prototype

| | |
|---|---|
| Version | **0.9 — as built, 6 Dec 2026** (status of every requirement in §13; what changed while building in "Changes in v0.9"). Earlier: **0.6** (models incl. Laya (file 10), resilience patterns (file 11), Entra ID + local sign-in, single-host deployment; earlier: Summary/RCA agents (08), final architecture (09), multi-incident and A2A (07), API reference (06)) |
| Date | December 2026 |
| Purpose | Blueprint for generating the code and application of an AI-agent-led Major Incident Management prototype for an executive leadership (ELT) demo |
| Blueprint set | `00_README_Blueprint.md` · **`01_Architecture_and_Requirements.md` (this file)** · `02_Technical_Flow.md` · `03_Synthetic_Data_Lab_and_Knowledge.md` · `04_Build_Sequence_and_Installation.md` · `05_MI_Cockpit_Spec.md` · `06_Integration_API_Reference.md` · `07_Multi_Incident_and_A2A.md` · `08_Summary_and_RCA_Agents.md` · `09_Final_Architecture.md` · `10_Models_and_AI_Stack.md` · `11_Resilience_Patterns.md` · `12_Configuration_Guide.md` · `13_Technology_Stack.md` · `14_Teams_Integrations_Agents_Workflow.md` · `15_Enterprise_Scale_and_UX.md` |

### Changes in v0.9 (as built, December 2026)
What the build delivered, and where it deliberately differs from this blueprint. Section 13 now carries a **Status**
column for every requirement (✅ built · ◐ built differently or in part · ○ planned).

- **Simpler identity, same outcome.** Sign-in is **Microsoft Entra ID (OIDC + PKCE) directly** or local accounts; no
  Keycloak. People, roles (MIM manager, LOB on-call lead, application engineer, Windows/Linux engineer, executive
  viewer) and the Entra group/app-role mapping are managed in **Admin**. Agents authenticate with a per-agent key.
- **Governed tool API instead of the MCP gateway + OPA.** Agents call platform tools through one API with a per-agent
  allow-list, executor-only write tools and a ledger of every call (`mi_tool_call`). ContextForge and OPA stay the target.
- **Everything configurable in the UI.** Admin → Integrations (configuration, test and health per product, with
  **aliases** such as "DSNow"/"IRIS" shown everywhere instead of the product name), Access, Agent registry, AI models,
  AI usage, Performance & scale, Network (proxy/CA), General & branding (**white-label logos** for dark and light mode).
  Secrets are encrypted in Postgres; `.env` gives first-run defaults only.
- **Reduced integration set** (all through APIs): ServiceNow **Major Incident, Change, Problem, ITOM (CMDB, Event
  Management) and AIOps**, **OpsRamp**, **Dynatrace**, **Splunk**, **AppDynamics**, **Microsoft Teams**.
  SolarWinds, CloudWatch and Azure Monitor reach the platform through Dynatrace and OpsRamp, so they have no connector.
- **Teams per MI.** ServiceNow creates one **war-room channel per MI with a scheduled meeting invite** (no separate
  bridge, no "meet now"); the MIM manager pastes the **executive channel** link. Posting and reading use each MIM
  manager's own delegated Microsoft Graph token (outbox + `TeamsSyncWorkflow`); webhooks are the fallback.
- **New agents:** **Context agent** (CMDB impact incl. sibling dependencies, changes in a 72 h window with suspicious
  ones flagged, problems, ITOM/OpsRamp/Dynatrace/AppDynamics/Splunk signals, history and KB) and **Comms agent**
  (initial notification at 15 min, then every 30 min or at milestones, whichever first; owner approves or edits;
  manual "Post update now"; final update). Agents live in an **agent registry**; the MI workflow is a **versioned
  definition** edited in the Workflow editor.
- **Ownership.** MIs have an owner (Take / Assign / Release); acting on an unowned MI (declare, approve, resolve, post an
  update) makes you its owner. Views: All active, My MIs, Unassigned, Needs a decision, Watched P2s, Child incidents,
  Resolved.
- **Enterprise scale and usability** (file 15): hundreds of running MIs, 50+ person war rooms, sortable server-side
  lists, stage × priority dashboard grid, focus mode, role-based welcome and help on every page.
- **AI usage metering:** requests, input/output tokens, latency and cost per model call, by MI, agent and model; users
  see their own MIs, admins everything. A LiteLLM emulator ships for the demo.
- **Not built yet:** Outlook mailbox, OpenBao, OTel/Grafana/Langfuse, Laya and local models, long-term memory in
  pgvector, eval harness, Copilot Studio, S2 (Internet) scenario. They remain the target in files 09–11.

### Changes in v0.3
- **Naming:** the UI is the **MI Cockpit**.
- **Agent framework:** confirmed **LangGraph** for every agent.
- **LLM access:** uses **your existing LiteLLM server**; no LiteLLM container in this stack.
- **Teams and Copilot:** your Copilot licence can be used to build a Copilot Studio agent that talks to our MI Commander over **A2A** (section 4, with licence and admin caveats).
- **Scenarios:** exactly three: **Email service down, Internet service down, ERP service down**.
- **Lab services:** these three services run as small **lab services on the same Linux host**. Faults, diagnostics and runbook-driven self-healing are real (file 03).
- **Knowledge repository:** synthetic Markdown docs (file 03).
- **Technical flow:** starts from a P1 in ServiceNow (file 02).
- **Build sequence:** step-by-step, with install and data-generation scripts (file 04).

### Carried over from v0.2
- A real ServiceNow PDI with Major Incident Management, reached through a self-hosted MCP server
- Production-grade "mini" components
- Short-term and long-term memory
- Manual-trigger matrix

---

## 0. Context and constraints

- **Goal.** Show that AI agents can act as the single IT MIM SPOC across the ERP, Security, Network and Cloud LOB teams. The agents detect, declare, mobilise, investigate, communicate, get approvals, resolve and write the PIR, with humans approving the risky steps.
- **Real where possible, synthetic where blocked.**
  - **ServiceNow:** a real PDI, which you administer yourself.
  - **OpsRamp:** OpsRamp-format alerts generated from **real monitoring of lab services** on the same host, plus synthetic noise.
  - **Outlook:** a synthetic mailbox with manual triggers.
  - **Teams:** the presenter's own login (Workflows webhook plus outgoing webhook), with an optional Copilot Studio front door over A2A.
  - **Managed services:** email, internet and ERP run as lab services on the same Linux host, so faults, diagnostics and self-healing are real.
- **No corporate admin.** No Entra app registrations, client IDs or admin consent.
- **Open source only** for every component we host.
- **Production-shaped.** Each production building block has a small, real counterpart, so the architecture conversation with ELT and architects matches what will be built in 2027.
- **Swap-ready.** Every external system sits behind an adapter interface, and agents only ever call tools through the MCP gateway.

### In scope
- Real ServiceNow PDI with Major Incident Management (MIM), seeded with synthetic CMDB, groups, users, changes and history
- Synthetic OpsRamp events and Outlook mail, with manual and scenario triggers
- Agent orchestration: Temporal for durability, LangGraph for reasoning
- Short-term and long-term agent memory
- MCP gateway, your existing LiteLLM server, identity, policy-as-code, secrets, guardrails
- Lab services (email, internet, ERP) with fault injection, diagnostics and runbook-driven self-healing
- Knowledge repository of synthetic Markdown docs: service guides, runbooks, known errors, past PIRs
- A2A endpoint for the MI Commander (Copilot Studio integration optional)
- Observability and evals
- Teams posting and @mention commands
- MI Cockpit web app

### Out of scope
- Remediation on real corporate infrastructure (runbooks act only on local lab services; no remote servers)
- Corporate SSO/Entra integration (Keycloak stands in)
- HA, multi-region, production security hardening, data residency
- Real paging/telephony

---

## 1. Production target vs prototype ("mini production") map

| Building block | Production target (2027+) | Prototype mini version | License |
|---|---|---|---|
| ITSM | ServiceNow (corporate) | **ServiceNow PDI** (real) + mock fallback | — |
| ITSM tool interface | ServiceNow MCP (native or self-hosted) behind gateway | **Self-hosted ServiceNow MCP server** (FastMCP) behind gateway | MIT (ours) |
| Event source | OpsRamp (API pull or webhook) | **`mock-opsramp` implementing the real OpsRamp v2 API** (OAuth token, `alerts/search`, create alert), fed by lab monitoring; pulled by `OpsRampPollWorkflow` (file 06) | ours |
| Event bus | Amazon EventBridge + SQS FIFO | **NATS JetStream** (single node) | Apache-2.0 |
| Durable orchestration | Temporal (self-hosted on EKS or Temporal Cloud) | **Temporal OSS** server + UI | MIT |
| Agent runtime | AgentCore Runtime / EKS | Containerised **agent worker pool** (2+ replicas) | — |
| Agent framework | LangGraph | **LangGraph** (confirmed; all agents) | MIT |
| Tool gateway | AgentCore Gateway | **IBM ContextForge MCP Gateway** | Apache-2.0 |
| Identity (users and agents) | Entra ID + AgentCore Identity | **Keycloak** brokering **Entra ID** sign-in + local accounts for the MI Cockpit; client credentials for agents → gateway | Apache-2.0 |
| Fast decision model | — | **Laya** (Convai Innovations) via `mi-decide`, pinned Hugging Face revision | Apache-2.0 |
| Embeddings / reranker | Bedrock embeddings / OpenSearch | **Qwen3-Embedding-0.6B / Qwen3-Reranker-0.6B** (local) | Apache-2.0 |
| Resilience | Envoy / App Mesh policies, AWS FIS | Toxiproxy, OpenFeature + flagd, in-house breakers and adaptive limits | MIT / Apache-2.0 |
| Tool-call authorisation | AgentCore Policy | **Open Policy Agent (OPA)**, Rego policies by action tier | Apache-2.0 |
| Secrets | AWS Secrets Manager | **OpenBao** (dev mode) | MPL-2.0 |
| LLM access | Amazon Bedrock (via LiteLLM or direct) | **Your existing LiteLLM server** (external, OpenAI-compatible); not deployed in this stack | — |
| Guardrails | Bedrock Guardrails | **Microsoft Presidio** (PII) + schema validators + comms checker | MIT |
| Short-term memory | AgentCore Memory (STM) / ElastiCache | **Redis 8 Open Source** (checkpoints, hot context, sessions) | AGPLv3 option |
| Long-term memory | AgentCore Memory (LTM) / Aurora + pgvector | **PostgreSQL 16 + pgvector** (LangGraph `PostgresStore`) | PostgreSQL |
| System records | Aurora PostgreSQL | **PostgreSQL 16** | PostgreSQL |
| API edge | API Gateway / ALB | **Traefik** (TLS, routing) | MIT |
| Observability | CloudWatch / X-Ray | **OpenTelemetry Collector → Prometheus + Grafana + Jaeger + Loki** | Apache-2.0 / AGPLv3 (Grafana, Loki) |
| LLM tracing and evals | AgentCore Observability / Evaluations | **Langfuse** (self-hosted) + replay eval harness | MIT (core) |
| Collaboration | Teams bot (M365 Agents SDK) | Teams **Workflows webhook** (out) + **outgoing webhook** (in); **optional Copilot Studio agent** as the Teams front door | — |
| Agent interoperability | A2A between Microsoft agents and MI agents | **A2A server** (`a2a-sdk`) wrapping the MI Commander | Apache-2.0 |
| Services under incident | Real email, internet edge, ERP | **Lab services on the same Linux host**: mail relay + Mailpit; CoreDNS + Squid + internet simulator; ERP app + ERP DB + batch runner | Mixed OSS |
| Monitoring of services | OpsRamp | **Prometheus + blackbox/postgres exporters + Alertmanager → OpsRamp-format adapter** | Apache-2.0 |
| Runbook automation | Ansible Automation Platform / AWS SSM | **ansible-runner** playbooks against lab ops APIs (localhost only) | GPL-3.0 (Ansible) |
| Knowledge repository | Confluence / ServiceNow KB | **Git folder of Markdown docs**, indexed into pgvector and mirrored to PDI `kb_knowledge` | — |
| Email | Microsoft Graph Mail | Mock mailbox + manual `.eml` inject (+ optional Power Automate send) | ours |
| UI | MI Cockpit | **MI Cockpit** (Next.js) | MIT |

> **Redis license note.** Redis 8 Open Source is offered under AGPLv3 (OSI-approved), among other licenses. It's chosen here because `langgraph-checkpoint-redis` needs the JSON and Search capabilities Redis 8 ships. Valkey (BSD) is a drop-in for the plain cache, pub/sub and locks, but check its module compatibility before using it for LangGraph checkpoints.

---

## 2. Architecture

```
   Lab alerts + manual triggers                              ServiceNow PDI (real)
   (Cockpit Demo Panel, .eml drop, JSON upload)             MIM plugin · MIM Workbench
            │                                                   ▲            │ poll / optional push
            ▼                                                   │ Table API  ▼
┌───────────────────────┐   publish   ┌───────────────────┐    │   ┌──────────────────────┐
│ OpsRampPoll (API pull)│ ──────────▶ │  NATS JetStream   │    │   │ snow-sync (watcher)  │
│ mock-mail (inbox)     │             │  events.alerts    │◀───┼───│ PDI changes → events │
│ teams-ingress (HMAC)  │ ──────────▶ │  events.mail      │    │   └──────────────────────┘
└───────────────────────┘             │  events.chat      │    │
                                      │  events.itsm      │    │
                                      └────────┬──────────┘    │
                                               │ consumers     │
                                               ▼               │
                         ┌───────────────────────────────────┐ │
                         │ intake-router                      │ │
                         │ dedup (Redis) → signal-with-start │ │
                         └───────────────┬───────────────────┘ │
                                         ▼                     │
             ┌────────────────────────────────────────────────────────────┐
             │ Temporal OSS                                                │
             │ MajorIncidentWorkflow ─┬─ LOBInvestigation x4 ─┬─ Approval  │
             │                        ├─ CommsCadence         ├─ SLAWatch  │
             │                        └─ PIR → ActionTracking └─ MemoryConsolidation (cron)
             └───────────────────────────────┬────────────────────────────┘
                                             │ activities
                                             ▼
             ┌────────────────────────────────────────────────────────────┐
             │ Agent workers (LangGraph graphs)                            │
             │  short-term: Redis 8 (checkpoints, hot context, sessions)   │
             │  long-term : Postgres+pgvector (episodic/semantic/procedural)│
             │  LLM ──▶ your LiteLLM server (external, OpenAI-compatible)   │
             │  guardrails: Presidio + validators                          │
             └───────────────────────────────┬────────────────────────────┘
                                             │ MCP (OAuth client-credentials via Keycloak)
                                             ▼
             ┌────────────────────────────────────────────────────────────┐
             │ ContextForge MCP Gateway ──(authorise each call)──▶ OPA      │
             │   ├─ servicenow-mcp  ──────────────────────────────────────┘ (to PDI)
             │   ├─ opsramp-mcp (mock metrics/logs/alerts)
             │   ├─ mail-mcp (mock mailbox)
             │   ├─ teams-mcp (Workflows webhook poster)
             │   ├─ knowledge-mcp (runbooks, similar incidents via pgvector)
             │   └─ remediation-mcp ──▶ runbook executor (ansible-runner) ──▶ lab ops APIs
             └────────────────────────────────────────────────────────────┘

  Lab (same Linux host, compose profile "lab"):
     mail-relay · mailpit │ coredns · squid · internet-sim │ sap-s4 · sap-db · sap-batch · sap-basis · salesforce · cpi
        ▲ ops APIs (restart, purge, rollback, kill-session)      │ probes/metrics/logs
        │                                                         ▼
     runbook executor                       Prometheus + blackbox/postgres exporters → Alertmanager
                                                    → am-bridge → mock-opsramp API ← OpsRampPollWorkflow → NATS events.alerts
                                            promtail → Loki (lab logs, queried by opsramp-mcp)

  A2A: Copilot Studio agent in Teams ──A2A over tunnel──▶ mi-a2a server ──▶ Temporal queries/signals

  Cross-cutting: Traefik (edge) · Keycloak (identity) · OpenBao (secrets) ·
                 OTel → Prometheus/Grafana/Jaeger/Loki · Langfuse (LLM traces, evals)
  UI: MI Cockpit (Next.js) ◀── SSE via API (Redis pub/sub fan-out)
```

**Responsibilities:**
- **Temporal** owns *time and durability*: lifecycle, timers, cadences, SLAs, approvals, retries, crash survival.
- **LangGraph** owns *reasoning*.
- **Redis** is the fast, forgetful layer. **Postgres** is the durable, learning layer.
- **The MCP gateway plus OPA** is the single choke point where every agent tool call is authenticated, authorised by tier, rate-limited and audited. This is what makes autonomy controllable.

---

## 3. Component specification (mini production)

| # | Component | Image / package | Prototype configuration | Why it matters in the demo |
|---|---|---|---|---|
| C1 | Edge proxy | `traefik` | TLS (self-signed or tunnel), routes `/`, `/api`, `/mcp`, `/auth` | One front door, like production |
| C2 | Identity | `quay.io/keycloak/keycloak` | Realm `mim`; roles `elt_viewer`, `mim_manager`, `lob_engineer`, `secops_lead`; client `mim-agents` (client credentials) per agent | Humans and agents both have identities |
| C3 | Secrets | `openbao/openbao` (dev) | PDI credentials, Teams URLs, HMAC, LLM keys; workers fetch at start | No secrets in code or images |
| C4 | Event bus | `nats` with JetStream | Streams `ALERTS`, `MAIL`, `CHAT`, `ITSM`; durable consumers; 7-day retention | Replays, back-pressure, decoupling |
| C5 | Durable orchestration | `temporalio/auto-setup`, `temporalio/ui` | Postgres persistence; namespace `mim` | Long-running, crash-proof work |
| C6 | Agent workers | `mim-worker` (Python 3.12) | 2 replicas; task queues `mim-orchestration`, `mim-agents` | Horizontal scale, chaos demo |
| C7 | LLM access | **Your existing LiteLLM server** (not deployed here) | On your server, configure model aliases `mi-reasoning`, `mi-fast`, `mi-embed`, one virtual key per agent with a budget, and fallbacks. Our `llm_client` adds record/replay | Cost control, model portability, per-agent spend |
| C8 | MCP gateway | `ghcr.io/ibm/mcp-context-forge` | Registers MCP servers M1–M6; virtual server per agent role (tool allow-lists); OAuth via Keycloak | Least-privilege tools per agent |
| C9 | Policy engine | `openpolicyagent/opa` | Rego: tier rules, change-window rules, Security need-to-know, approval-required checks | Governance shown as code |
| C10 | Guardrails | `presidio-analyzer`, `presidio-anonymizer` | PII scrub on outbound comms and memory writes; schema validators on agent outputs | Safe comms and memory |
| C11 | Short-term memory | `redis:8` | AOF on; `langgraph-checkpoint-redis` savers; key TTLs | Fast working memory |
| C12 | Long-term memory + records | `pgvector/pgvector:pg16` | Schemas `mim` (events, audit), `memory` (LangGraph store), `analytics` | Agents that learn across incidents |
| C13 | Observability | `otel/opentelemetry-collector`, `prom/prometheus`, `grafana/grafana`, `jaegertracing/all-in-one`, `grafana/loki` | Traces from API → Temporal → workers → MCP → PDI; dashboards provisioned | End-to-end trace of "how the agent decided" |
| C14 | LLM tracing and evals | `langfuse` (+ its ClickHouse/Redis/S3-compatible deps) | Trace per graph run, linked from the Cockpit; eval datasets | Explainability, quality gates |
| C15 | Tunnel | `cloudflared` | Exposes `/teams/outgoing` and (optional) PDI push webhook | Teams and PDI callbacks |
| C16 | UI | `mi-cockpit` (Next.js) | OIDC login via Keycloak | ELT-facing screen |
| C17 | Lab services | `lab-mail-relay` (Python aiosmtpd), `axllent/mailpit`, `coredns/coredns`, `ubuntu/squid`, `lab-internet-sim` (nginx), `lab-sap-s4` (OData emulator), `postgres:16` as `lab-sap-db`, `lab-sap-batch`, `lab-sap-basis`, `lab-salesforce`, `lab-cpi` | Each exposes an authenticated `/ops/*` API and a `/health` endpoint; labels `mi.lab=true` | Real symptoms, real fixes |
| C18 | Lab monitoring | `prom/blackbox-exporter`, `prometheuscommunity/postgres-exporter`, `prom/alertmanager`, `grafana/promtail`, `am-bridge` + `mock-opsramp` (ours) | Probes every 15 s; alert rules in Git; Alertmanager webhook → adapter → NATS | Real alerts in OpsRamp format |
| C19 | Runbook executor | `mi-executor` (Python + `ansible-runner`) | Runs playbooks from `knowledge/automation/` against lab ops APIs only; dry-run mode; output streamed to the MI Cockpit | Visible, auditable self-healing |
| C21 | Decision model service | `mi-decide` (Laya, `laya[serve]` + wrapper) | Typed fast decisions D1–D9 with calibrated thresholds and escalation (file 10) | ms-level grounded decisions without LLM calls |
| C22 | Retrieval models | `mi-embed` (Qwen3-Embedding-0.6B), `mi-rerank` (Qwen3-Reranker-0.6B) | Local, pinned via `models.lock.yaml` | Better grounding for KB, history and memory |
| C23 | Resilience | `toxiproxy`, `flagd` (OpenFeature), `mi_common/resilience`, outbox, watchdog | File 11 | Stays up when dependencies fail |
| C20 | A2A server | `mi-a2a` (Python `a2a-sdk`) | Agent card with skills `incident_status`, `incident_summary`, `ask`, `approve_action`; API-key auth; exposed through the tunnel | Copilot Studio / other agents can delegate to the MI Commander |

**MCP servers behind the gateway:**

| ID | MCP server | Backs onto | Example tools | Write tools (tier) |
|---|---|---|---|---|
| M1 | `servicenow-mcp` | **ServiceNow PDI** Table API | `get_incident`, `search_incidents`, `get_major_incident_candidates`, `get_ci`, `get_ci_relationships`, `get_recent_changes`, `get_oncall`, `search_kb` | `add_work_note` (T1), `propose_major_incident` (T2), `promote_major_incident` (T2, human only), `create_emergency_change` (T3), `resolve_incident` (T2), `attach_file` (T1), `update_problem` (T1), `create_problem_task` (T2) |
| M2 | `opsramp-mcp` | mock-opsramp API (`alerts/search`, `alerts/{id}`) + Prometheus (metrics) + Loki (logs) | `list_alerts`, `get_alert`, `query_metrics`, `search_logs` | — |
| M3 | `mail-mcp` | mock mailbox | `list_inbox`, `get_message` | `send_mail` (T2) |
| M4 | `teams-mcp` | Workflows webhook | — | `post_war_room` (T1), `post_exec_update` (T2), `post_approval_card` (T1) |
| M5 | `knowledge-mcp` | Postgres/pgvector | `similar_incidents`, `get_runbook`, `recall_memory` | `propose_memory` (T1, goes to review) |
| M6 | `remediation-mcp` | runbook executor → lab ops APIs | `list_runbooks`, `run_diagnostic` (read-only runbook steps), `dry_run_action` | `execute_runbook` (T2 or T3, per runbook front-matter) |

**Footprint.** The full stack is about 25 containers. Use Docker Compose **profiles**:
- `core`: Postgres, Redis, NATS, Temporal, API, workers, gateway, OPA, Keycloak, mocks, Cockpit. Fits a 16 GB laptop.
- `obs`: OTel, Prometheus, Grafana, Jaeger, Loki.
- `lab`: email, internet and ERP lab services plus exporters, Alertmanager and promtail (≈12 small containers). **Needed for the demo.**
- `llmops`: Langfuse.
- `full`: everything. Recommend **32 GB RAM / 8 vCPU** (a laptop or one cloud VM).

---

## 4. Microsoft Teams and Copilot without admin rights

### 4.1 Baseline (no admin, no extra licence): use first
- **Out:** Workflows app → template *"Post to a channel when a webhook request is received"* posts Adaptive Cards (no MessageCard). Use a **standard** channel. Don't use the legacy Office 365 "Incoming Webhook" connectors; Microsoft disabled them in May 2026.
- **In:** **Outgoing webhook** (Manage team → Apps → Create an outgoing webhook) sends HMAC-signed @mentions to `https://<tunnel>/teams/outgoing`. Keep the synchronous reply short, then post the full answer asynchronously.
- **Approvals:** card buttons use `Action.OpenUrl` to Cockpit deep links (signed, single-use tokens). You can also type `@MIM-Agent approve A-104`.
- **Not possible without admin:** Graph reads of channel messages, programmatic channel/meeting creation, `Action.Submit` bots. The channel is created manually.
- **Fallback:** `TEAMS_MODE=simulated|both` mirrors everything in the Cockpit Teams panel.
- Prove both mechanisms in your tenant in **week 1**.

### 4.2 Optional: Copilot Studio agent as the Teams front door, over A2A
Your Microsoft 365 Copilot licence opens a second path. Build a Copilot Studio agent ("MI Assistant") that people chat with in Teams, and have it **delegate to our MI Commander over A2A**.

**What Microsoft supports:**
- Copilot Studio can connect your agent to any other agent that supports the A2A protocol, and uses A2A to orchestrate with it when a user asks or a trigger fires. Setup: open the main agent's Agents page → **Add an agent** → **Connect to an external agent** → **Agent2Agent**.
- Microsoft's quickstart exposes the A2A agent through a public endpoint (Dev Tunnels or similar), which matches our tunnel setup.

**Direction matters.** Copilot Studio is the **caller**; our `mi-a2a` server (C20) is the **callee**. For real-time *push* from Teams into our system we still use the outgoing webhook (4.1). A2A is the conversational, Copilot-native layer on top.

**Our side (`mi-a2a`):**
- Agent card skills: `incident_status(inc?)`, `incident_summary(inc)`, `ask(inc, question)`, `list_pending_approvals(user)`, `approve_action(action_id, decision, reason)`.
- Each skill maps to a Temporal **query** (read) or **signal** (approve).
- `approve_action` re-checks the caller's identity against the MIM-Managers group in the PDI and goes through OPA, exactly like the other approval channels.
- Auth: API key (header) stored in OpenBao and entered in the Copilot Studio A2A connection.

**Licence and admin caveats (check in week 1; any could block this path):**
| Check | Why it matters |
|---|---|
| Can you open **copilotstudio.microsoft.com** and create an agent in an environment? | Microsoft's guidance says building, customising or publishing tenant-specific agents needs **Copilot Studio** licensing; without it, a user may have Copilot Chat but can't open Copilot Studio or publish tenant-scoped agents. Your M365 Copilot licence alone may only give you the lighter Agent Builder. |
| Can you publish to **Teams for yourself / a few named users**? | Org-wide availability goes to admins: makers submit an agent, and admins review and approve it in the Teams Admin Center or Microsoft 365 Admin Center. For a demo, sharing with specific users or using the test pane may be enough. |
| Does the Power Platform **DLP policy** allow the A2A / HTTP connection? | Tenants often restrict custom connectors and HTTP. |
| Is the tunnel host allowed outbound from Microsoft's cloud? | The A2A endpoint must be reachable from the internet. |

**Reading channel messages with Copilot/Power Automate:**
- The standard Teams connector has a **"When a new channel message is added"** trigger. You point it at a team and channel, and it fires on each new message, under your own connection.
- Forwarding those messages to our API needs an HTTP action, which is usually a **premium** connector, or a Copilot Studio agent flow. Treat it as **optional**. If it's available, it lets the MI agent read the *whole* war-room conversation, not just @mentions.
- If it's blocked, keep @mention-only (4.1).

**Decision:** build 4.1 first; the demo never depends on 4.2. If the week-1 checks pass, add 4.2 in build step B21 (file 04) as a "wow" moment: the CIO asks Copilot in Teams "What's the status of the ERP outage?" and gets the MI Commander's live answer.

---

## 5. ServiceNow PDI integration

### 5.1 What a PDI gives you
- A full ServiceNow instance where **you are the admin**, so plugin activation, users, roles, OAuth and scoped apps need no corporate admin.
- **Major Incident Management.** Any admin can activate the free plugin `com.snc.incident.mim`. It includes demo data and switches on the related plugins it depends on if they aren't already active. Those include **Incident Communications Management** (`com.snc.iam`) and **Incident Updates** (`com.snc.incident.updates`). Your demo can then show the real **MIM Workbench** and `major_incident_state` lifecycle (proposed → accepted/rejected).

### 5.2 Connecting by MCP: options
| Option | How | Verdict for prototype |
|---|---|---|
| **A. Self-hosted ServiceNow MCP server (recommended)** | Our own thin **FastMCP** server (`servicenow-mcp`, M1) over the PDI **Table API**, registered in ContextForge. You can borrow ideas from community servers such as `jschuller/mcp-server-servicenow` (MIT), but only expose the curated tool list in section 3. | **Use this.** Works on any release, full control of tools and tiers, no entitlement needed |
| B. Native **MCP Server Console** (Zurich+) | ServiceNow's own MCP server application. It ships with a preconfigured **Quickstart Server** for looking up and summarising incident and case records. | **Optional experiment.** It depends on Now Assist entitlements, and community reports say it often shows as "unavailable" on PDIs. If your PDI exposes it, register it in ContextForge alongside M1 to show "native vs custom". |
| C. Direct REST from agents | Agents call the Table API directly | Don't. It bypasses the gateway, OPA and audit. |

### 5.3 PDI setup checklist
1. Request a PDI on the **latest available release** at developer.servicenow.com.
2. Activate **`com.snc.incident.mim`** (System Definition → Plugins).
3. Create a **scoped app `x_mim_ai`** holding:
   - tables `x_mim_ai_action` (proposed actions and approvals) and `x_mim_ai_comms` (comms drafts and sends)
   - field `u_ai_assisted` on `incident`
   - a system property for the prototype's callback URL
4. Create the integration user **`svc.mim.agent`**:
   - roles: `itil`, the MIM manager role created by the plugin (check the exact role name in your release), and the scoped-app roles
   - mark it **web-service access only**
5. **Auth.** Start with basic auth for `svc.mim.agent`, stored in OpenBao. Stretch: OAuth (System OAuth → Application Registry) with a client-credentials or password grant, depending on what your release supports.
6. **PDI → prototype changes**, two modes:
   - **Polling (default):** the `snow-sync` service queries `incident` (and `x_mim_ai_action`) every 10 s with a `sys_updated_on` watermark. It publishes changes to NATS `events.itsm`. No inbound network needed.
   - **Push (stretch):** a business rule or flow on `incident` (`major_incident_state` changes, P1 creation, work notes) sends an outbound REST message to `https://<tunnel>/itsm/webhook`, signed with a shared secret.
7. **Seed synthetic data into the PDI** with `python -m synth seed --target pdi`. It's idempotent: records are tagged in `correlation_id` / `u_external_id`, and calls are rate-limited. It loads:
   - Northwind Global CMDB (≈150 CIs, ≈20 business services, `cmdb_rel_ci` relationships)
   - groups ERP-SAP-Basis, SecOps, Network-Ops, Cloud-Platform, Service-Desk, MIM-Managers; ≈60 users; on-call schedules
   - ≈250 changes; ≈300 historical incidents, of which ≈60 major
   - ≈50 KB/runbook articles

   The full 24-month analytics history (≈2,000 incidents) stays in local Postgres. That keeps the PDI light while the Cockpit still shows trends.

### 5.4 Demo moments only a real ServiceNow gives you
- The agent **proposes** a major incident (`major_incident_state=proposed`). A human **accepts it in the real MIM Workbench**, and the agent picks that up within seconds.
- The agent's work notes, timeline, emergency CHG and resolution appear **natively in ServiceNow** as the ELT watches.
- **Reverse flow:** an ITIL user raises a P1 by hand in ServiceNow and marks it major. The agent joins and takes over coordination.

### 5.5 PDI risks and mitigations
| Risk | Mitigation |
|---|---|
| **Hibernation and reclamation.** PDIs hibernate after **ten days of inactivity**, and since **July 11, 2026** ServiceNow reclaims inactive PDIs. A reclaimed instance is reset to its original state and given to another developer. | Log in at least every few days (calendar reminder). Keep **all PDI config in an update set / scoped app in Git**. `synth seed --target pdi` rebuilds data in about 15 min. Wake the PDI the day before and the morning of the demo. |
| **PDI platform outages.** In July 2026 an infrastructure issue took the Developer Site offline and made some PDIs appear offline. | `ITSM_ADAPTER=mock` fallback with the same seeded data and identical MCP tool contract. The demo runs either way. |
| Release differences (field or role names) | Generator and MCP read choice lists and roles at start-up; config file maps names per release |
| Performance and rate limits | Batch seeding; agent tool calls cached in Redis for 30 s for read-mostly queries (CMDB) |

---

## 6. Synthetic data design

### 6.1 Principles
- Realistic shapes (ServiceNow and OpsRamp field names and enums).
- Scenario-driven (versioned YAML) and seeded (`--seed`).
- Clearly fictional company **"Northwind Global"**, `example.com` addresses, no real employee names.

### 6.2 Data placement
| Data | System of record in prototype |
|---|---|
| Incidents, major incidents, changes, problems, CMDB, groups, users, on-call, KB | **ServiceNow PDI** (mock fallback has the same schema) |
| Proposed actions, approvals, comms | PDI scoped tables `x_mim_ai_*` (mirrored to Postgres for the Cockpit) |
| Alerts, metrics, logs | `mock-opsramp` (real OpsRamp v2 API paths, Postgres-backed), fed by Alertmanager via `am-bridge` + scenario noise; Prometheus; Loki |
| Mail | mock mailbox (Postgres) |
| Event log and audit | Postgres `mim.event`, `mim.audit` |
| Agent memory | Redis (short-term), Postgres/pgvector (long-term) |
| 24-month analytics history | Postgres `analytics` |

### 6.3 OpsRamp-format alerts (lab monitoring + synthetic noise)
An OpsRamp-like alert payload (e.g. `id, subject, description, currentState, eventType, resource{id,name,type}, component, metric, value, problemArea, app, source, tags, createdDate, repeatCount`), plus:
- alert storms from one root cause
- noise and a deliberate red herring
- clear events when mitigation succeeds
- metrics and logs come from Prometheus and Loki watching the real lab services (file 03)

### 6.4 Mock mailbox
Graph-like `message` objects. Inbound templates: user complaint, key-account escalation, vendor/ISP advisory, exec ETA request. Outbound: agent comms after approval.

### 6.5 Scenario library
| ID | Title | Primary LOB | Demonstrates |
|---|---|---|---|
| **S1** | **Email service down**: outbound/inbound mail stuck; the mail relay's queue volume is full | Cloud (Messaging), Security rules out | Real SMTP failures, Security agent rules out a spam/phishing block, runbook: purge quarantine + rotate logs + restart relay (T2) |
| **S2** | **Internet service down**: users can't reach external sites; a bad DNS forwarder change | Network, Security checks proxy | Failed-change correlation (CHG to CoreDNS config), red herring (ISP latency advisory email), runbook: roll back DNS config to last-known-good (T3, emergency CHG) |
| **S3 (hero)** | **ERP service down: SAP S/4HANA + Salesforce order flow.** Sales orders can't be saved in SAP at month-end and Salesforce orders stop syncing via CPI; billing job `ZBILL_MONTHEND` (changed yesterday) exhausts dialog work processes with VBAK locks | ERP (SAP Basis/SD, Salesforce/CPI), Cloud | Cross-system diagnosis (SM50/SM12/SM37, CPI logs, Salesforce Trust API), **memory recall** of last quarter's incident, **P2 child linking**, runbook: cancel job (T3) + restart dialog WPs (T2) + reschedule (T2) + replay CPI messages (T2) |

The full scenario definitions, lab fault mechanics, alert rules, synthetic records and knowledge docs are in **`03_Synthetic_Data_Lab_and_Knowledge.md`**.

### 6.6 Generator CLI
```
python -m synth seed --target pdi|mock --seed 42        # ITSM data into PDI (or mock)
python -m synth seed-analytics --history 24m            # local analytics history
python -m synth memory-bootstrap                        # long-term memory from history (episodic/semantic)
python -m synth scenario run S3 --speed 30           # S1 email | S2 internet | S3 erp
labctl break sap --mode billing-job-lock                   # inject the real fault (file 03)
python -m synth reset --keep-history                    # wipe live demo records in PDI + local
```

---

## 7. Manual-trigger matrix (integrations blocked by admin or licensing)

| Integration | Production mechanism (needs admin/licence) | Prototype trigger | Where it shows in the Cockpit |
|---|---|---|---|
| OpsRamp → MI | OpsRamp webhook / integration | **Real lab alerts** (Prometheus → Alertmanager → `am-bridge` → OpsRamp create-alert API) after `labctl break …`; plus **"Fire alert"** (calls the same API); the MI platform **pulls** `alerts/search` | Alert stream, War Room |
| Outlook inbound *(not built yet)* | Graph mail subscription on the shared MIM mailbox | **"Inject email"** (template picker), **drag-and-drop `.eml`**, or drop a file into `./inbox-drop/` | Mail tab, timeline |
| Outlook outbound | Graph `sendMail` | Mock outbox (always). **Optional** real send through your own Power Automate flow (webhook trigger → Outlook "Send an email (V2)") | Outbox |
| Teams channel and meeting creation | Graph with admin consent | **As built:** ServiceNow creates the war-room channel and its **scheduled meeting** per MI (fields `u_teams_warroom_url`, `u_teams_meeting_url`); the MIM manager pastes the exec channel link (or a default in Admin) | MI → Teams channels |
| Teams posts | Bot | **As built:** delegated Graph `ChannelMessage.Send` with the MIM manager's token (outbox); Workflows webhook as fallback | Teams mirror |
| Teams inbound | Bot | **Outgoing webhook** @mentions (automatic via tunnel) | Teams mirror |
| Paging / on-call acknowledgement | PagerDuty, ServiceNow On-Call notifications | **"Simulate acknowledge"** button per engaged engineer, or `@MIM-Agent ack` in Teams | LOB lanes |
| Remediation execution | Ansible Automation Platform / SSM on real servers | **Real runbooks on local lab services** (ansible-runner → lab ops APIs); the outcome is real | Action card result + lab health + live runbook output |
| Teams conversation (Copilot) | Teams bot with Graph | Optional Copilot Studio agent → A2A → `mi-a2a` (section 4.2) | Teams mirror |
| ServiceNow | Corporate instance | **Automatic** (real PDI); plus a **manual** path: a human creates or promotes an MI in PDI | Native ServiceNow + Cockpit |
| Bridge call | Teams meeting via Graph | **As built: no separate bridge.** The war-room channel's scheduled meeting is the bridge; the platform detects the invite in the channel | MI → Teams channels |

Every manual trigger goes through the **same intake path** (NATS → intake-router → Temporal) as a real integration would. The only thing that changes in 2027 is the source.

---

## 8. Memory architecture

### 8.1 Memory types
| Type | Purpose | Store | Lifetime | Written by |
|---|---|---|---|---|
| **Working (short-term)** | Current incident context: state summary, active hypotheses, last N events, tool-result cache | **Redis** hash `mim:inc:{INC}:ctx` | TTL = incident life + 24 h | All agents (automatic) |
| **Thread checkpoints** | LangGraph state per graph thread (`lob_agent`, `chat_responder`) | **Redis** via `langgraph-checkpoint-redis` (`AsyncRedisSaver`; `ShallowRedisSaver` keeps only the latest checkpoint per thread) | Hours to days | LangGraph runtime |
| **Conversation sessions** | Teams/Cockpit chat history per user per incident, summarised when long | **Redis** list + summary key | 7 days | chat_responder |
| **Episodic (long-term)** | "What happened before": past MIs, timeline digests, what worked or failed | **Postgres + pgvector** via LangGraph `PostgresStore`, namespace `("episodes", service)` | Permanent | PIR agent, after human review |
| **Semantic (long-term)** | Facts about the estate: "api-gw-eu1 certs come from vault path X", "EDI partner Y has a 15-min retry window" | `("facts", ci_or_service)` | Permanent, decays if unconfirmed | Agents propose → human approves |
| **Procedural (long-term)** | Learned playbooks and lessons: "for cert expiry, check rotation CHG first"; stakeholder preferences: "CFO wants ETA ranges" | `("playbooks", failure_mode)`, `("stakeholders", person)` | Permanent, versioned | PIR agent → MIM manager approves |

**Rule:** Temporal workflow state is the source of truth for incident progress. Redis holds disposable acceleration. Postgres holds what the organisation learns.

### 8.2 Governed memory writes
- Agents can only **propose** long-term memories (`knowledge-mcp.propose_memory`).
- Proposals go through **Presidio PII scrubbing**. Then the **Memory Review** queue in the Cockpit shows each one with provenance (incident, evidence IDs).
- A human approves, edits or rejects. Approved memories are embedded and stored with `source`, `approved_by`, `confidence` and `expires_at`.
- `MemoryConsolidationWorkflow` (Temporal cron, nightly) deduplicates, merges near-duplicates, decays stale unconfirmed facts and re-embeds after model changes.

### 8.3 Retrieval
- Hybrid search: pgvector cosine plus Postgres full-text, filtered by LOB/service/CI and recency.
- Results return with provenance, so agents cite memory IDs like any other evidence.
- The Cockpit shows a **"Memory used"** chip on any agent step that relied on long-term memory. For example, in S3 (ERP) the agent recalls last quarter's month-end ZBILL_MONTHEND lock incident and its fix.

---

## 9. Agent design

### 9.1 Agent roster
| Agent | Keycloak client / gateway virtual server *(as built: agent key + allow-list in the agent registry)* | Responsibilities | Allowed tools (via ContextForge + OPA; as built: governed tool API) |
|---|---|---|---|
| **MIM Commander** (SPOC) | `agent-commander` | Correlate, qualify, propose MI, mobilise, run the incident, handle human commands | M1 read + `add_work_note`, `propose_major_incident`, `resolve_incident`(T2); M4 war-room; M5 |
| ERP / Security / Network / Cloud agents | `agent-erp` / `agent-sec` / `agent-net` / `agent-cloud` | LOB diagnostics, hypotheses, proposed actions | M1 read, M2, M5 read, M6 `dry_run_action` only |
| **Context agent** *(v0.9, built)* | `agent-context` | One **context pack** per MI: CMDB impact (incl. sibling dependencies), changes (72 h, suspicious flagged), problems, ITOM/OpsRamp/Dynatrace/AppDynamics/Splunk signals, history and KB; refreshed every 10 min | read-only: ServiceNow tables, observability APIs |
| Comms agent *(built v0.9: cadence 15 min, then 30 min or milestone; owner approval)* | `agent-comms` | War-room, stakeholder and exec drafts; need-to-know enforcement | M3 `send_mail`(T2), M4 all, M1 `add_work_note` |
| **Summary agent** *(v0.5)* | `agent-summary` | Maintains the versioned **Major Incident Summary** (exec / full / handover variants). It's the single source of facts that Comms uses (file 08) | M1 read + `add_work_note`, `attach_file`; M5 read; incident state via MI API |
| **RCA agent** *(v0.5)* | `agent-rca` | Evidence-based **root cause analysis** after resolution: timeline reconstruction, causal chain, 5-whys, contributing factors, recurrence check, CAPA; writes the problem record for human sign-off (file 08) | M1 read + `update_problem`, `create_problem_task`; M2 read (metric/log windows); M5 read + `propose_memory` |
| Scribe / PIR agent | `agent-scribe` | Keeps the timeline; assembles the PIR from the **approved RCA**, impact, comms review, what went well or badly; memory proposals | M1 read/write problem, M5 `propose_memory` |
| Chat responder | `agent-chat` | Grounded Q&A in Teams/Cockpit | Read-only everything |
| **Runbook agent** | `agent-runbook` | Finds the matching runbook / known-error article; runs its **read-only diagnostic steps**; interprets the output; proposes the remediation runbook with parameters | M5 `get_runbook`, `similar_incidents`; M6 `list_runbooks`, `run_diagnostic`, `dry_run_action` |
| Executor (non-LLM) | `svc-executor` | Runs **approved** runbooks only (ansible-runner), after the OPA check and re-validation; posts verification results | M6 `execute_runbook`, M1 `create_emergency_change` |

**Separation of duties:** no LLM-driven agent can call `execute_action`. Only the deterministic executor can, and only with a valid approval record.

### 9.2 LangGraph graphs
- `triage`: dedup → cluster → service-impact walk (PDI `cmdb_rel_ci`) → MI recommendation → similar incidents (episodic memory)
- `lob_agent`: bounded ReAct loop with tool budget; heartbeats; returns hypotheses, evidence, proposed actions, confidence
- `commander`: next-step decision from an enum
- `comms`: template + facts → draft → guard (no unverified ETA or root-cause certainty; PII scrub; need-to-know)
- `summary`: incident state + event log → Major Incident Summary (exec/full/handover), with a "changed since last version" diff; every statement cites event IDs
- `rca`: evidence timeline → causal chain → 5-whys → contributing factors (fishbone) → recurrence → CAPA → confidence and open questions
- `pir`: PIR assembled from the approved RCA + timeline + comms review; action items; memory proposals
- `chat_responder`: grounded Q&A

All outputs are Pydantic-validated. Every claim cites evidence IDs (alert, log, CHG, memory).

### 9.3 OPA policy examples (Rego, illustrative)
```rego
package mim.tools

default allow := false

# Tier 0/1 tools allowed for the agent's role
allow if {
  input.tool.tier <= 1
  input.tool.name in data.roles[input.agent.role].tools
}

# Tier 2/3 require an approved action record that matches this exact call
allow if {
  input.tool.tier >= 2
  some a in data.approvals
  a.id == input.context.action_id
  a.status == "approved"
  a.tool == input.tool.name
  time.now_ns() < a.expires_ns
}

# Security need-to-know: only SecOps-cleared channels may receive IOC details
deny_reason["need_to_know"] if {
  input.tool.name == "post_exec_update"
  input.context.incident.category == "security"
  input.payload.contains_ioc
}
```

### 9.4 LLM modes
`live` | `record` | `replay`, the same as v0.1.
- Every LLM call goes through our `llm_client` wrapper: LangChain `ChatOpenAI` pointed at **your LiteLLM server's** OpenAI-compatible endpoint.
- The wrapper implements record/replay, keyed by a hash of model alias, messages and tool schema.
- Your LiteLLM server provides aliases, per-agent keys, budgets and fallbacks.
- The Cockpit badge shows the mode and the model alias.

---

## 10. Temporal design
Unchanged from v0.1 except for the additions below.

| Workflow | Purpose |
|---|---|
| `AlertCorrelationWorkflow` | Windowed correlation of alerts from NATS |
| **`MajorIncidentWorkflow`** | Incident lifecycle (signals: `new_alert`, `new_email`, `itsm_change`, `human_message`, `approval_decision`, `command`, `lob_finding`) |
| `LOBInvestigationWorkflow` | Per-LOB agent runs |
| `ApprovalWorkflow` | Waits with reminders and escalations; Tier 3 never auto-approved |
| `CommsCadenceWorkflow` | Scheduled updates (continue-as-new) |
| `SLAWatchWorkflow` | 50/75/90% SLA alerts |
| **Summary refresh** *(v0.5)* | Activity in `MajorIncidentWorkflow`: on each stage change, each comms cadence tick, on demand (MI Cockpit, Teams `@MIM-Agent summary`, A2A) and at shift handover |
| **`RCAWorkflow`** *(v0.5)* | Starts at RESOLVED: preliminary RCA (due resolve + 24 h, demo-scaled) → Problem Manager review (reminders and escalation) → final RCA (due in 5 business days) → triggers `PIRWorkflow` |
| `PIRWorkflow` → `ActionItemTrackingWorkflow` | Days → weeks |
| **`IncidentCoordinatorWorkflow`** *(v0.4)* | Singleton: registry of active P1/P2, relationship scoring, child/merge/major-event proposals (file 07) |
| **`IncidentWatchWorkflow`** *(v0.4)* | P2 watch mode; proposes upgrade to MI when criteria are met |
| **`OpsRampPollWorkflow`**, **`MailPollWorkflow`**, **`IntegrationPollWorkflow`** *(v0.4)* | API pollers with watermarks (file 06 §4) |
| **`ITSMSyncWorkflow`** *(new)* | Long-running poller for the PDI with watermark in workflow state; survives restarts without missing changes |
| **`MemoryConsolidationWorkflow`** *(new, cron)* | Nightly memory hygiene |
| **`PDIKeepAliveWorkflow`** *(new, cron)* | Daily light API activity plus a reminder to the owner to log in. API calls alone may not count as "login activity", so the human login is still needed. |

The patterns are the same as v0.1: signal-with-start, `wait_condition` with timeout, re-validation before execution, activity heartbeats, continue-as-new, idempotency keys. The demo clock and the chaos button are unchanged.

---

## 11. Human-in-the-loop and approvals
Tiers 0–3 are unchanged from v0.1. Additions:
- **Approvals are recorded in the PDI** (`x_mim_ai_action`), so ServiceNow is the audit system of record. The Cockpit, Teams and ServiceNow can each be used to decide, and all converge on the same Temporal signal.
- **MI declaration through the native MIM flow.** The agent sets `major_incident_state=proposed`. A human **accepts** in the Cockpit, in Teams, *or* in the ServiceNow MIM Workbench. `ITSMSyncWorkflow` detects the change and signals the incident workflow.
- **OPA is the final gate.** Even with a UI approval, the executor's call is re-checked by OPA against the approval record (tool, parameters hash, expiry).
- **Memory approvals** are a separate, lower-urgency queue (section 8.2).

---

## 12. Observability and evals
- **Tracing:** OpenTelemetry context flows API → NATS headers → Temporal (interceptors) → LangGraph → LiteLLM → ContextForge → MCP server → PDI call. In **Jaeger** you can open one trace for "why did the Cloud agent propose the cert deploy?"
- **Metrics (Prometheus/Grafana):** MTTA/MTTR per scenario run, approvals latency, tool-call counts and denials (OPA), LLM tokens/cost/latency per agent (LiteLLM), workflow counts and timers (Temporal), PDI API latency and errors.
- **Logs (Loki):** structured JSON with `incident`, `workflow_id`, `agent`, `trace_id`.
- **Langfuse:** a trace per graph run; prompts versioned; datasets built from scenario ground truth.
- **Eval harness (`make eval`):** replays S1–S3 plus 20 historical MIs. Scores:
  - root-cause accuracy
  - time to correct hypothesis
  - false actions proposed
  - comms factuality (LLM-as-judge plus rules)
  - policy violations attempted (must be 0 executed)

  Run it before every rehearsal. A regression blocks the demo build.

---

## 13. Requirements

### 13.1 Functional requirements
| ID | Requirement | Priority | Status (v0.9) |
|---|---|---|---|
| FR-01 | Seed synthetic ITSM data into the **ServiceNow PDI** (idempotent) and into the mock (same schema) | Must | ✅ emulator + PDI mode |
| FR-02 | Activate and use the PDI **MIM plugin**: propose/accept/reject via `major_incident_state` | Must | ✅ proposed/accepted sweep |
| FR-03 | `servicenow-mcp` server with curated, tiered tools; registered in ContextForge | Must | ◐ governed tool API, not MCP |
| FR-04 | `ITSMSyncWorkflow` polls PDI changes into NATS (push webhook optional) | Must | ✅ 5 s watermark + 1 min sweep |
| FR-05 | Lab monitoring → OpsRamp-format alerts, plus scenario noise and manual alert triggers (UI, JSON upload, API) | Must | ◐ lab monitor → OpsRamp; demo scenarios |
| FR-06 | Mock mailbox with manual inject and `.eml` drop; optional real send via Power Automate | Must / Could | ○ |
| FR-07 | NATS JetStream intake with dedup and signal-with-start to Temporal | Must | ✅ |
| FR-08 | Correlation → MI proposal with evidence and impacted services (from PDI CMDB) | Must | ✅ Commander + Context agent |
| FR-09 | Parallel LOB agents; hypotheses, evidence, proposed actions | Must | ✅ 4 A2A agents |
| FR-10 | Similar-incident and memory recall shown with provenance | Must | ◐ similar incidents + KB; memory store planned |
| FR-11 | Tiered approvals via Cockpit, Teams and ServiceNow; durable SLA escalation | Must | ✅ Cockpit, Teams, ServiceNow; escalation ladder |
| FR-12 | OPA authorisation on every MCP tool call; denials visible in the Cockpit | Must | ◐ allow-list + ledger; OPA planned |
| FR-13 | Deterministic executor; re-validation (change records: the customer's process, read only — FR-76) | Must | ✅ |
| FR-14 | Comms cadence (war-room auto; stakeholder/exec approval); Presidio PII scrub | Must | ◐ Comms agent built; Presidio planned |
| FR-15 | Teams Workflows posting and outgoing-webhook commands; simulated mirror | Must | ✅ Graph (delegated) + webhook fallback |
| FR-16 | Human override: pause/resume/takeover/handback | Must | ◐ pause/resume, manual resolve |
| FR-17 | PIR draft, problem record in PDI, action-item tracking (weeks) | Must | ◐ RCA + problem; action tracking planned |
| FR-18 | Short-term memory in Redis; long-term episodic/semantic/procedural in Postgres/pgvector | Must | ◐ short-term only |
| FR-19 | Memory review queue and nightly consolidation | Should | ○ |
| FR-20 | Use the existing LiteLLM server through its OpenAI-compatible API; per-agent virtual keys; live/record/replay in `llm_client` | Must | ✅ + usage metering; virtual keys planned |
| FR-21 | Keycloak login for the Cockpit with role-based views; agent identities as clients | Should | ◐ Entra/local direct, roles in Admin |
| FR-22 | OpenBao for all secrets | Should | ◐ Fernet-encrypted settings in Postgres |
| FR-23 | End-to-end OTel tracing; Grafana dashboards; Langfuse traces | Should | ◐ **OTLP traces, metrics, logs export** (Admin → Telemetry); Grafana/Langfuse planned |
| FR-24 | Eval harness with regression gate | Should | ○ unit tests only |
| FR-25 | Chaos control (kill worker; kill NATS consumer; PDI offline → mock failover) | Should | ◐ kill worker; self-healing pollers |
| FR-26 | `ITSM_ADAPTER=pdi|mock` switch without code changes | Must |
| FR-27 | Lab services for Email, Internet, ERP with `labctl break|fix|status` fault injection | Must |
| FR-28 | Knowledge repository (Markdown) indexed into pgvector and mirrored to PDI `kb_knowledge` | Must | ◐ Markdown repo; pgvector index planned |
| FR-29 | Runbook agent runs read-only diagnostic steps and proposes remediation runbooks; executor runs approved runbooks and verifies recovery | Must | ✅ |
| FR-30 | `mi-a2a` A2A server exposing status/summary/ask/approve skills | Should | ◐ LOB A2A servers; `mi-a2a` planned |
| FR-31 | Copilot Studio agent connected over A2A (if licence and policy allow) | Could | ○ |
| FR-32 | Sync and manage **multiple concurrent P1/P2** incidents; P2 watch mode with MI-upgrade proposal | Must | ✅ views, ownership, scale |
| FR-33 | Incident Coordinator: link children, propose merges, detect major events | Must | ◐ child linking; merges planned |
| FR-34 | All event sources ingested by **API** (pull with watermark, or push); emulators implement real vendor endpoints (file 06) | Must | ✅ |
| FR-35 | SAP S/4HANA, SAP Basis, SAP Integration Suite and Salesforce emulators; real Salesforce Trust API call | Must | ✅ |
| FR-37 | **Summary agent**: versioned Major Incident Summary (exec/full/handover), refreshed on stage change, cadence and demand; stored in Postgres and attached to the PDI incident | Must | ✅ |
| FR-38 | Comms agent drafts only from the latest approved summary facts | Must | ✅ from summary + context pack |
| FR-39 | **RCA agent**: preliminary and final RCA with evidence timeline, causal chain, 5-whys, fishbone factors, recurrence check, CAPA with owners and due dates; written to the PDI problem + problem tasks after human approval | Must | ◐ report, 5 whys, CAPA, problem |
| FR-40 | RCA quality is scored by evals against scenario ground truth (trigger, root cause, contributing factors) | Should | ○ |
| FR-41 | MI Cockpit sign-in with **Microsoft Entra ID** (via Keycloak broker) and **local accounts** as alternative/break-glass | Must | ✅ (no Keycloak broker) |
| FR-42 | Local **Laya** decision service for D1–D9 with calibration, thresholds, escalation ladder and shadow mode; weights git-pulled at pinned revisions | Should | ○ |
| FR-43 | Model aliases (`mi-decide`, `mi-fast`, `mi-reasoning`, `mi-deep`, `mi-embed`, `mi-rerank`) resolved by config only | Must | ◐ `mi-fast`, `mi-reasoning` |
| FR-44 | Resilience patterns R1–R17 and chaos experiments CX1–CX10 (file 11) | Must | ◐ see file 11 status |
| FR-45 | Whole prototype deployable on one Linux host (Compose profiles) | Must | ✅ |
| FR-36 | A2A with API-key auth (no client ID/secret), approval step-up code, admin-free A2A showcase (`sap-basis-agent`) | Should | ✅ |
| FR-46 | Admin: per-integration configuration, connection test with step diagnostics, automatic health checks and alerts; integration **aliases** used on every screen and message | Must | ✅ |
| FR-47 | MI **ownership** (take, assign, release, auto-own on action) and views All / Mine / Unassigned / Decision / Watch / Children / Resolved, server-side search, filters, paging and sorting | Must | ✅ |
| FR-48 | **Context agent**: per-MI context pack (impact, changes, problems, alerts, logs, history) used by triage, LOB agents, comms and RCA | Must | ✅ |
| FR-49 | **Comms agent**: initial update at 15 min, then every 30 min or milestone; owner approves/edits; manual push to war-room and exec channels; final update | Must | ✅ |
| FR-50 | Teams war-room channel + scheduled meeting created by ServiceNow per MI; exec channel pasted by the MIM manager | Must | ✅ |
| FR-51 | **Agent registry** (A2A discovery, keys, allow-lists) and versioned **workflow definition** editor | Should | ✅ |
| FR-52 | **White-labelling**: product name and logos (dark and light) | Should | ✅ |
| FR-53 | Profile: photo from Microsoft 365 or upload, theme (dark/light/system) | Should | ✅ |
| FR-54 | **AI usage metering**: requests, input/output tokens, latency, cost by MI, agent, model, day; user and admin views | Must | ✅ |
| FR-55 | Enterprise scale: 500 running MIs, 50+ person war rooms, live controls in Admin → Performance & scale | Must | ✅ (file 15) |
| FR-56 | Usability: role-based welcome, help on every page, focus mode, keyboard shortcuts | Should | ✅ |
| FR-58 | Share the RCA report by e-mail to registered people, allowed domains only (SMTP or Graph) | Must | ✅ |
| FR-59 | Responsive Cockpit (phone, tablet) | Should | ✅ |
| FR-60 | Managed Postgres / Redis connection configurable and testable in Admin | Should | ✅ |
| FR-62 | MIM Manager can mark an MI resolved at any point after declaration (agents stopped, pending approvals withdrawn, override recorded); when the agents' fix does not verify, the MI waits for people instead of auto-resolving | Must | ✅ |
| FR-63 | War-room Action agent: reads every war-room message (Cockpit and Teams) and proposes resolve / Monitoring / remediation / update / bring in a team; the owner confirms | Should | ✅ |
| FR-64 | Regulated impersonation ("act as another user"): off by default, admin-only, consent / notify / none, time-boxed, decisions off unless allowed, every action recorded with the impersonator | Should | ✅ |
| FR-65 | Fishbone (Ishikawa) diagram in the RCA report, built from records only | Should | ✅ |
| FR-66 | RCA written to the ServiceNow problem the MI process opened (or a new one, by setting): cause and fix notes, report attached, re-upload on demand | Must | ✅ |
| FR-67 | Dry run (check mode) before approval, canary host, batches, verification and rollback for AWX steps; Real hosts only with a master switch and the target group's consent | Must | ✅ |
| FR-68 | Lab hosts (emulated and real SSH containers) side by side with the emulation; scenario S4 on Linux hosts | Should | ✅ |
| FR-69 | MI ownership changes hands by handover, request with the owner's consent, take-over after no answer (MIM manager) or any time (admin), reassign with a reason; every change logged | Must | ✅ |
| FR-70 | Test a Lab host from Admin (connection, dry run, for real) outside an MI; Lab hosts exempt from the CMDB check when the CMDB names none | Should | ✅ |
| FR-71 | @mentions with a people picker in war-room chat and update editors; notification to the person mentioned | Should | ✅ |
| FR-72 | Runbooks written in the Cockpit (service runbook builder: symptoms, AWX check, AWX restart, verification), live without a restart; test incident from the runbook | Should | ✅ |
| FR-73 | Lab/dev runbooks kept in a **separate Git repository**: pull at start-up, on demand and on a push webhook (GitHub HMAC / GitLab token); runbooks written in the Cockpit committed to the branch or pushed to a review branch; emulator = local repository seeded with the samples | Should | ✅ (docs/16 §7) |
| FR-74 | Knowledge from the customer's **RAG agent** only (A2A `message/send` or REST), cited; the RAG agent ingests every documentation source (Confluence, SharePoint, wikis…) and applies document permissions — the platform connects to no documentation system directly; used by the Context agent, `@mi` questions in the war room and the RCA (*Knowledge consulted*); emulated, live or off | Should | ✅ (docs/16 §8) |
| FR-75 | **AWX job results** (template, hosts, phase, status, time, per-host result, output) shown on the MI (*Remediation jobs*), written as work notes to the incident, and listed in the RCA (*Remediation executed*) | Must | ✅ |
| FR-76 | **Change records are read, never raised**: change control is the customer's ServiceNow process (and AWX's); change numbers found in AWX jobs (extra vars, output) or the war room, or linked by hand, are read from ServiceNow and shown on the MI, its timeline and the RCA | Must | ✅ (docs/16 §9) |
| FR-87 | **Local AWX catalog and runbook index**: job template metadata (labels, survey, project revision) kept locally by webhook, activity stream and a periodic full pass; the Runbook agent searches runbooks and templates by structured fields then full text (milliseconds at thousands), proposes a catalog template when no runbook fits, and planning picks the service-specific template before the generic one | Should | ✅ (docs/16 §11) |
| FR-88 | **Message templates** for the war room and the executive channel (declared, update, resolved, RCA draft): fixed wording with placeholders filled from computed facts, no AI unless switched on; edited, previewed against a real MI, switched off or reset in Admin | Must | ✅ (docs/14 §4.2) |
| FR-61 | Remediation through the customer's AWX (Linux SSH, Windows WinRM), keys from a vault, targets limited by CMDB + Admin target groups + AWX inventory + mapped job templates | Must | ✅ (docs/16) |
| FR-57 | Horizontal scale-out across hosts (Temporal cluster, Postgres HA, NATS cluster, Kubernetes) | Could | ○ (file 15 §scale-out) |

### 13.2 Non-functional requirements
| ID | Requirement |
|---|---|
| NFR-01 | `make up PROFILE=core` on a 16 GB laptop; `PROFILE=full` on 32 GB / 8 vCPU |
| NFR-02 | The hero scenario (S3 ERP) end-to-end ≤ 12 min wall-clock at demo speed, with PDI in the loop |
| NFR-03 | Cockpit updates ≤ 1 s from event write; PDI-originated changes ≤ 12 s (polling) |
| NFR-04 | Fully offline-capable demo: `LLM_MODE=replay`, `ITSM_ADAPTER=mock`, `TEAMS_MODE=simulated` |
| NFR-05 | No real personal or company data anywhere, including the PDI |
| NFR-06 | Secrets only in OpenBao (or `.env` in `core` profile); nothing committed |
| NFR-07 | Every external dependency behind an adapter and an MCP server |
| NFR-08 | Full demo reset ≤ 60 s (PDI live records deleted by `correlation_id` tag) |
| NFR-09 | 100% of Tier-2/3 tool executions have a matching approval record and OPA allow decision |

---

## 14. Repository layout and runtime
The authoritative repository layout, Compose profiles, environment variables, installation scripts and Makefile targets are in **`04_Build_Sequence_and_Installation.md`**.

---

## 15. Build plan
Build in the **step sequence B00–B22** in `04_Build_Sequence_and_Installation.md`. Each step has its files, commands and a "done when" test. Indicative timing for 2–3 engineers is about **8 weeks**:

| Weeks | Steps |
|---|---|
| 1 | B00–B04: install, platform core, PDI setup, Teams and Copilot checks |
| 2 | B05–B08: lab services, monitoring → alerts, knowledge repo, synthetic data |
| 3–4 | B09–B14: MCP servers, gateway + OPA, intake, workflows, agents, memory |
| 5 | B15–B17: approvals, executor and runbooks, comms |
| 6–7 | B18–B20: MI Cockpit, observability, PIR + long-running jobs |
| 8 | B21–B22: A2A / Copilot (optional), evals, rehearsal hardening |

---

## 16. Demo-readiness checklist
- [ ] PDI awake, logged in the same morning; MIM Workbench open in a tab as `mim.manager`
- [ ] `make eval` green; replay cassettes recorded for S1–S3
- [ ] `make demo-reset && make demo SCENARIO=S3` clean three times in a row, with PDI in the loop
- [ ] Failover drill: PDI unreachable → `ITSM_ADAPTER=mock` in < 1 min
- [ ] Teams tested on the demo network; `TEAMS_MODE=both`
- [ ] Grafana and Jaeger tabs pre-opened on the demo dashboards
- [ ] All names fictional; no real data in PDI
- [ ] Backup recording ready

---

## 17. Risks and mitigations
| Risk | Mitigation |
|---|---|
| PDI hibernation, reclamation or outage | Section 5.5: Git-versioned config, idempotent reseed, mock failover, login routine |
| Tenant blocks Teams Workflows or outgoing webhooks | Week-1 proof; simulated mode |
| Stack too heavy for the laptop | Compose profiles; run `full` on a cloud VM; `core` is enough for the hero demo |
| LLM variance or latency | LiteLLM replay; structured, short outputs |
| "It's all scripted" perception | Real ServiceNow, real Teams, real durability (chaos), live-mode Q&A run |
| Over-trust in autonomy | OPA gate, separation of duties (executor), visible approvals and denials |
| AGPL components (Redis 8, Grafana, Loki) in later production use | Fine for an internal prototype; production can use managed services (ElastiCache/MemoryDB, CloudWatch, Amazon Managed Grafana) or Valkey |

---

## 18. Path to production (2027)
1. **ServiceNow:** point `servicenow-mcp` at the corporate instance (same tools). Port the `x_mim_ai` update set. Evaluate the native MCP Server Console if Now Assist is licensed.
2. **OpsRamp:** replace the manual triggers with an OpsRamp webhook into NATS → EventBridge.
3. **Teams:** register a proper bot (M365 Agents SDK) with admin consent: `Action.Submit` approvals, Graph channel and meeting creation. Publish the Copilot Studio MI Assistant org-wide (admin approval) with A2A to the MI Commander.
4. **Mail:** Graph on a shared MIM mailbox.
5. **AWS:**
   - workers → AgentCore Runtime (or EKS)
   - ContextForge → AgentCore Gateway (or keep ContextForge on EKS)
   - Keycloak → Entra ID + AgentCore Identity
   - OPA → AgentCore Policy (or keep OPA)
   - Redis → ElastiCache/MemoryDB; Postgres → Aurora PostgreSQL + pgvector
   - NATS → EventBridge/SQS
   - LLM access: keep your LiteLLM server (pointing at Bedrock) or call Bedrock directly
   - OTel → CloudWatch / X-Ray
   - Temporal stays (self-hosted on EKS or Temporal Cloud)

---

## Appendix A — Adaptive Card approval (Workflows webhook)
*(Same as v0.1.)* `Action.OpenUrl` buttons for Approve, Reject and Open in Cockpit, with signed single-use tokens.

## Appendix B — Outgoing webhook HMAC verification (FastAPI)
```python
import base64, hashlib, hmac
from fastapi import FastAPI, Request, HTTPException

app = FastAPI()
SECRET = base64.b64decode(get_secret("teams/outgoing_hmac"))   # from OpenBao

@app.post("/teams/outgoing")
async def teams_outgoing(request: Request):
    body = await request.body()
    sig = request.headers.get("authorization", "").removeprefix("HMAC ").strip()
    expected = base64.b64encode(hmac.new(SECRET, body, hashlib.sha256).digest()).decode()
    if not hmac.compare_digest(sig, expected):
        raise HTTPException(status_code=401)
    msg = await request.json()
    await nats.publish("events.chat", build_chat_event(msg))    # same intake path as everything else
    return {"type": "message", "text": "On it — working on that now."}
```

## Appendix C — `servicenow-mcp` tool sketch (FastMCP)
```python
from fastmcp import FastMCP
import httpx

mcp = FastMCP("servicenow-mcp")
snow = httpx.AsyncClient(base_url=SNOW_URL, auth=(SNOW_USER, SNOW_PASSWORD),
                         headers={"Accept": "application/json"}, timeout=20)

@mcp.tool(annotations={"tier": 0})
async def get_major_incident_candidates(limit: int = 10) -> list[dict]:
    """Open P1/P2 incidents proposed or accepted as major incidents."""
    q = "active=true^priority<=2^major_incident_stateINproposed,accepted"
    r = await snow.get("/api/now/table/incident",
                       params={"sysparm_query": q, "sysparm_limit": limit,
                               "sysparm_fields": "number,short_description,priority,major_incident_state,cmdb_ci,business_service,assignment_group,opened_at"})
    r.raise_for_status()
    return r.json()["result"]

@mcp.tool(annotations={"tier": 1})
async def add_work_note(incident_sys_id: str, note: str, evidence_refs: list[str]) -> dict:
    """Append an AI work note with evidence references."""
    body = {"work_notes": f"[MIM-AI] {note}\nEvidence: {', '.join(evidence_refs)}"}
    r = await snow.patch(f"/api/now/table/incident/{incident_sys_id}", json=body)
    r.raise_for_status()
    return {"ok": True}

@mcp.tool(annotations={"tier": 2})
async def propose_major_incident(incident_sys_id: str, justification: str, action_id: str) -> dict:
    """Set major_incident_state=proposed (OPA requires an approved action_id at the gateway)."""
    r = await snow.patch(f"/api/now/table/incident/{incident_sys_id}",
                         json={"major_incident_state": "proposed",
                               "work_notes": f"[MIM-AI] Proposed as Major Incident: {justification}"})
    r.raise_for_status()
    return {"ok": True}
```

## Appendix D — Memory usage sketch (LangGraph)
```python
from langgraph.checkpoint.redis.aio import AsyncRedisSaver
from langgraph.store.postgres.aio import AsyncPostgresStore

async with AsyncRedisSaver.from_conn_string(REDIS_URL) as checkpointer, \
           AsyncPostgresStore.from_conn_string(PG_URL, index={"dims": 384, "embed": embed_fn}) as store:
    graph = lob_agent_builder.compile(checkpointer=checkpointer, store=store)
    # inside a node:
    #   past = await store.asearch(("episodes", service), query=symptom_summary, limit=3)
    #   facts = await store.asearch(("facts", ci_name), query="certificate", limit=5)
    # long-term writes go through knowledge-mcp.propose_memory → human review, never store.aput() directly
```
