# 13 · Technology stack: what is used, and why

**Version 0.9 · 6 December 2026.** Two columns matter: **As built** is what the code in these repositories runs today;
**Target** is what the blueprint (files 01, 09–11) adds on the way to production. Everything is open source unless
marked. Everything runs on **one Linux host** except ServiceNow, Microsoft 365 and your LiteLLM server.

## 1. Front end (MI Cockpit)

| Technology | Status | Purpose |
|---|---|---|
| **HTML5 + CSS + vanilla JavaScript (ES2020)**, single file `mi/api/static/index.html` | As built | The whole Cockpit (dashboard, Incidents views, MI workspaces with focus mode, war room, landscape, agents, workflow editor, history, governance, Admin, AI usage). No build step, no npm, so it runs anywhere the API runs. Themed dialogs, dark/light/system theme, white-label logos, role-based welcome and per-page help |
| Hash routing (`#/mi/INC…/warroom`) | As built | Deep links from Teams cards, ServiceNow work notes and e-mails straight into an MI or its war room |
| **Server-Sent Events** (`EventSource` on `/stream`) | As built | Live push of every agent/human event and war-room message; auto-reconnect |
| Inline SVG charts | As built | MI-per-week trend, tokens per day (AI usage), stage × priority grid; hover tooltips (no chart library) |
| Server-rendered HTML (Python f-strings) | As built | Sign-in page, approval deep-link page, printable RCA report (`/reports/<INC>`, print to PDF) |
| Next.js + Auth.js, shadcn/ui | Target | Larger Cockpit with component library when the team grows (file 05 §4) |

## 2. Back end and orchestration

| Technology | Status | Purpose |
|---|---|---|
| **Python 3.12** | As built | One language for API, agents, workflows, emulators and lab |
| **FastAPI** + **Uvicorn** (`API_WORKERS` processes) | As built | MI API: Cockpit read models, approvals, war room, governed tool API for agents, Teams outgoing webhook, report pages, SSE |
| Starlette `SessionMiddleware` + **itsdangerous** | As built | Signed session cookie after local or Entra ID sign-in |
| **cryptography (Fernet)** | As built | Encrypts secrets saved in Admin (ServiceNow password, client secrets, webhook URLs) at rest in Postgres |
| **hashlib.scrypt** (Python standard library) | As built | Hashes local Cockpit passwords |
| **certifi** + custom CA bundle | As built | Trust store for outbound TLS, extended with a corporate CA pasted in Admin → Network |
| **PyJWT[crypto]** | As built | Validates Microsoft Entra ID ID tokens (RS256 via the tenant's JWKS, audience, issuer, nonce) |
| **Temporal OSS** (server via `temporal` CLI dev server; **temporalio** Python SDK) | As built | Durable workflows: one `MajorIncidentWorkflow` per MI, `ApprovalWorkflow` with escalation ladder, ITSM/OpsRamp pollers with watermarks (self-healing), `HealthCheckWorkflow` (integration health every 60 s), `CommsWorkflow` (update cadence every 20 s, parallel per MI), `TeamsSyncWorkflow` (outbox); survives worker crashes (`make chaos-worker`) |
| **LangGraph** | As built | Agent reasoning graphs: Commander triage, Runbook agent, each LOB agent (`gather → analyze → narrate`) |
| **langchain-openai** → **your LiteLLM** server | As built (optional) | OpenAI-compatible calls by alias (`mi-fast`, `mi-reasoning`); modes rules / live / record / replay |
| **NATS JetStream** (`nats-py`) | As built | Event bus between pollers and intake (`events.alerts`, `events.itsm`), durable consumers |
| **httpx** | As built | All outbound HTTP (ServiceNow, OpsRamp, SAP/SFDC lab, A2A, Teams, Entra), logged to `mi_api_call` |
| **psycopg 3** + **psycopg_pool** | As built | Postgres access through a per-process pool (`PG_POOL_MAX`); advisory lock around schema init so replicas start safely |
| **redis-py** | As built | Pub/sub fan-out to the Cockpit, correlation windows, dedup keys |
| **PyYAML** | As built | Knowledge front matter, landscape, on-call roster, `config/access.yaml` |
| **prometheus-client** | As built | `/metrics` on the lab services (monitor → OpsRamp alerts) |
| **pytest** | As built | Unit tests (49): query parser, Scribe tagging, landscape, role matrix, Entra mapping and token validation, LOB rules, intake sweep, context and comms cadence, Teams/agents/workflow, AI usage metering, LiteLLM emulator, list sorting |
| OPA, ContextForge MCP gateway, OpenBao, Presidio | Target | Policy as code, MCP tool gateway, secrets, PII redaction (file 01 §3) |

## 3. Data and state

| Technology | Status | Purpose |
|---|---|---|
| **PostgreSQL 16 + pgvector** (image `pgvector/pgvector:pg16`, `max_connections` 300) | As built | Event log, MIs with owners, approvals, summaries (versioned), comms drafts (`mi_comms`), context packs (`mi_context`), war-room members/messages, RCA reports, settings (secrets encrypted), users/roles, agent registry, workflow definitions, brand assets, tool-call, API-call and **AI-usage** (`mi_llm_call`) ledgers, emulator storage. pgvector is ready for long-term memory |
| **Redis 8** | As built | Short-term state: live event channel, alert correlation, dedup |
| Temporal persistence (SQLite file in dev server; Postgres in target) | As built / Target | Workflow history and timers |
| **Markdown + YAML front matter in Git** (`knowledge/`) | As built | Runbooks, known errors (with five whys and preventive actions), PIRs, service docs, on-call roster, landscape |

## 4. Agents (12)

| Agent | Where | Built with | Purpose |
|---|---|---|---|
| MI intake agent | `ITSMSyncWorkflow` + `mi/intake/router.py` | Temporal + NATS | Watches ServiceNow (5 s + sweep), starts MI / watch / child workflows |
| Context agent | `mi/agents/context.py` | Python | Context pack per MI: impact, changes (suspicious flagged), problems, alerts, logs, history, KB |
| Comms agent | `mi/agents/comms.py` + `CommsWorkflow` | Python + optional LLM wording | Initial update at 15 min, then 30 min or milestone; owner approves/edits; posts to war-room, exec channel, ServiceNow |
| MI Commander | `mi/agents/commander.py` | LangGraph | Single MI SPOC: triage, impact (CMDB), propose/declare, merge findings, drive remediation |
| Runbook agent | `mi/agents/runbook.py` | LangGraph | Find runbook (scoped to the incident's CIs), run read-only diagnostics, propose tiered steps |
| Summary agent | `mi/agents/summary.py` | Python + optional LLM wording | Versioned MI summary: the fact base for the Comms agent |
| War-room Scribe | `mi/agents/scribe.py` | Rules + optional LLM tags | Tags SME messages (decision, action, impact, hypothesis, observation, question); answers `@mi` |
| RCA agent | `mi/agents/rca.py` | Python + optional LLM narrative | Post-incident report, five whys, preventive actions, ServiceNow problem |
| Executor | `mi/workflows/activities.py` | Deterministic code | Only writer: runs approved steps; checks approval ID and tier |
| ERP / Network / Security / Cloud agents | separate repos `mi-agent-*` | LangGraph + FastAPI (A2A server) | LOB investigation over **A2A** (agent card + JSON-RPC `message/send`, API key); read-only tools via the governed tool API |

## 5. Integrations (same API paths as the real products)

| System | Interface | Status |
|---|---|---|
| ServiceNow | Table API (`/api/now/table/…`), Change API (`/api/sn_chg_rest/change/emergency`), Basic auth | Emulator as built; PDI by `.env` switch |
| OpsRamp | OAuth2 client credentials, `alerts/search`, create alert | Emulator as built |
| SAP S/4HANA | OData `API_SALES_ORDER_SRV` (CSRF), Basis SM50/SM12/SM37/ST22 equivalents | Lab emulator |
| SAP Integration Suite (CPI) | `MessageProcessingLogs`, iFlow restart | Lab emulator |
| Salesforce | REST (orders), Trust API (real, public) | Lab emulator + real Trust API |
| Microsoft Teams | **Microsoft Graph, delegated** (MIM manager's token, OAuth code + PKCE, refresh token encrypted): channel messages out (`ChannelMessage.Send`), channel messages in (`ChannelMessage.Read.All`), meeting transcripts (`OnlineMeetingTranscript.Read.All`); outbox + `TeamsSyncWorkflow` (Temporal). Profile photo: `GET /me/photo/$value` (User.Read). Fallback: Workflows webhook (cards out), outgoing webhook with HMAC (`@MI` in) | As built; Graph emulator on :8600. Posting needs no admin; reading needs admin consent (docs/14 §1.2) |
| Dynatrace | Environment API v2: `GET /api/v2/problems`, `/api/v2/entities` with `Authorization: Api-Token` | As built; emulator on :8700/dynatrace |
| AppDynamics | Controller REST: OAuth `POST /controller/api/oauth/access_token` (client credentials), `GET /controller/rest/applications/{app}/problems/healthrule-violations` | As built; emulator on :8700/appd |
| Splunk | REST API (8089): `POST /services/search/jobs` with `exec_mode=oneshot&output_mode=json`, Bearer token | As built; emulator on :8700/splunk |
| ServiceNow ITOM / Change / Problem | Table API on `em_alert`, `cmdb_rel_ci`, `change_request`, `problem` (same integration user) | As built; emulated tables |
| Microsoft Entra ID | OpenID Connect authorization code + PKCE (`login.microsoftonline.com/{tenant}/v2.0`) | As built (needs an app registration) |
| LiteLLM | OpenAI-compatible `/v1/chat/completions`, `/v1/models`; every call metered | Yours, or the bundled **emulator** on :8800 |
| A2A | Agent card `/.well-known/agent-card.json`, JSON-RPC `message/send`, `X-API-Key` | As built between Commander and LOB agents; agents registered at runtime in the **agent registry** (`mi_agent`), each with its own tool key and allow-list |
| Workflow definition | Versioned JSON (`mi_workflow_def`), loaded by `MajorIncidentWorkflow` at start (`load_workflow_def` activity) | As built; editable by admin / `workflow_admin` |

## 6. Platform, delivery and tooling

| Technology | Status | Purpose |
|---|---|---|
| **Docker Engine + Compose v2** | As built | One `docker compose up` for 21 services; profiles (`mock-itsm`); worker replicas; process sizes from `.env` (file 15) |
| **nginx 1.27** | As built | TLS reverse proxy (443, 80→443), SSE-safe proxying, security headers |
| **OpenSSL** | As built | Self-signed certificate with SANs (`scripts/gen_cert.sh`) |
| **GNU Make** + Bash scripts | As built | `install → bootstrap → preflight → up → demo`, `users`, `certs`, `native-up` |
| **Git submodules** | As built | Four LOB agent repos pinned by the platform; each LOB owns its repo (CODEOWNERS) |
| GitHub | As built | Hosting the five repositories |
| Native mode (`scripts/dev_native.sh`) | As built | Same stack without Docker: system Postgres/Redis, `nats-server`, `temporal` CLI |
| `scripts/load_test.py` | As built | N synthetic running MIs and a large war room, timings of every Cockpit endpoint |
| Kubernetes + Helm, Temporal cluster, Postgres HA + PgBouncer, NATS cluster | Target | Scale across hosts (file 15 §7) |
| **OpenTelemetry SDK** + OTLP exporters (HTTP, gRPC), instrumentation for FastAPI, httpx, psycopg, Redis, Temporal (`temporalio.contrib.opentelemetry`), logging | As built | The platform's own traces, metrics and logs to any OTLP backend, configured live in Admin (docs/12 §12) |
| **aiosmtpd** (mail emulator), `smtplib` / Graph `sendMail` | As built | Sharing RCA reports by e-mail, allowed domains only |
| Grafana, Jaeger, Loki, Langfuse | Target | Dashboards and LLM observability on top of the OTLP export |
| Toxiproxy, OpenFeature/flagd | Target | Chaos experiments and kill switches (file 11) |
| Local models: Laya, Qwen3 embeddings/reranker (Hugging Face, pinned) | Target | Fast grounded decisions and retrieval on the host (file 10; `make models`) |

## 7. Security controls in the build

| Control | How |
|---|---|
| AI usage | Every model call recorded with MI, agent, model and tokens; users see only their MIs, admins everything |
| Sign-in | Local accounts (scrypt-hashed passwords in Postgres) or Entra ID (OIDC + PKCE); people, roles and mapping managed in Admin |
| Admin | Separate admin flag; last enabled admin can't be removed; every change and connection test in an audit log; host CLI break-glass (`mi admin`) |
| Settings secrets | Encrypted at rest (Fernet), shown masked, write-only in the UI |
| Integration monitoring | Automatic health checks, down/recovered events, banner for all users, Teams alert |
| Authorisation | Role → approval tier + domain (application / infrastructure / network / security / MI), checked in the API and shown in the UI |
| Agent least privilege | Per-agent tool allow-list; write tools executor-only; every call logged (`mi_tool_call`) |
| Agent identity | `X-Agent-Key` per LOB agent; `X-API-Key` on A2A |
| Teams webhook | HMAC-SHA256 verification of every inbound message |
| Secrets | Generated into the git-ignored `.env`; no secrets in any repository |
| Transport | nginx TLS; Cockpit port 8000 bound to localhost by default |
