# 06 · Integration and API Reference (real endpoint names)

| | |
|---|---|
| Version | 0.9 · 6 December 2026 (§0 = as built: the integrations the platform actually uses, their endpoints and where they are configured) · 0.4 |
| Purpose | Every external system the MI platform talks to, with the **real product API endpoints and auth**, what the prototype calls today (real system or an emulator that implements the **same paths and payloads**), and the env vars to switch to the real tenant. **No CSV or flat-file ingestion anywhere**: events arrive by **API pull** (polling) or **API push** (webhooks). |
| Read with | `01` (components), `02` (flow), `03` (lab and scenarios), `07` (multi-incident and A2A) |

> **Verify before production.** Endpoint paths below come from vendor documentation at the time of writing. API versions (e.g. Salesforce `vXX.X`), tenant hostnames and SAP function modules must be confirmed with each platform owner when you connect to real tenants in 2027.

---

## 0. As built (v0.9)

**The integration set was reduced** to the systems an enterprise MI process actually needs; other monitoring sources
(SolarWinds, AWS CloudWatch, Azure Monitor) feed **Dynatrace** and **OpsRamp**, so they need no connector. Every
integration is configured, tested and health-checked in **Admin → Integrations** (one tab per product, Configuration +
Test & health), can carry an **alias** (e.g. ServiceNow → "DSNow" or "IRIS") that is used on every screen and message,
and is logged call by call (`mi_api_call`). Emulators implement the same paths, so going live is a base URL and
credentials in Admin.

| Integration (Admin tab) | Real API used by the platform | Auth | Used by | Emulator |
|---|---|---|---|---|
| **ServiceNow — Major Incident** | Table API `incident` (watermark on `sys_updated_on`, MIM `major_incident_state` proposed/accepted sweep), work notes, resolve with close code from `sys_choice`, fields `u_teams_warroom_url`, `u_teams_meeting_url` | Basic (integration user) | intake, Commander, Comms, resolve | `mock-servicenow` :8100 (autocreates war-room + meeting) |
| **ServiceNow — Change** | `change_request` (72 h window), Change API `POST /api/sn_chg_rest/change/emergency` for Tier 3 | same | Context agent, executor | same |
| **ServiceNow — Problem** | `problem` (`stateNOT IN106,107` = open), RCA problem record | same | Context agent, RCA agent | same |
| **ServiceNow — ITOM / AIOps** | `cmdb_ci*`, `cmdb_rel_ci` (impact walk incl. sibling dependencies), Event Management `em_alert`, `kb_knowledge` | same | Context agent, Commander | same (`em_alert` derived from OpsRamp alerts) |
| **OpsRamp** | `POST {base}/tenancy/auth/oauth/token` (client credentials), `GET /api/v2/tenants/{t}/alerts/search` every 5 s, `POST /api/v2/tenants/{t}/alert` | OAuth 2.0 | `OpsRampPollWorkflow`, lab monitor | `mock-opsramp` :8200 |
| **Dynatrace** | Environment API v2 `GET /api/v2/problems`, `GET /api/v2/entities` | `Api-Token` | Context, ERP/Network/Cloud agents, Landscape | `mock-observability` :8700`/dynatrace` |
| **AppDynamics** | `POST /controller/api/oauth/access_token` (client `name@account`), `GET /controller/rest/applications/{app}/problems/healthrule-violations` | OAuth client credentials | Context, ERP/Cloud agents | :8700`/appd` |
| **Splunk** | `POST /services/search/jobs` (`exec_mode=oneshot`, `output_mode=json`) on port 8089 | Bearer token | Context, ERP/Security agents | :8700`/splunk` |
| **Microsoft Teams** (Graph, delegated) | `GET /me`, `/me/joinedTeams`, `/teams/{id}/channels`, `POST /teams/{id}/channels/{id}/messages`, `GET …/messages`, `/me/onlineMeetings?$filter=…`, `…/transcripts/{id}/content`, `/me/photo/$value` | Each MIM manager's own token (OAuth code + PKCE; refresh token encrypted) | Comms posts (outbox + `TeamsSyncWorkflow`), war-room reading, transcripts, profile photo | `mock-graph` :8600 |
| Teams fallback | Workflows webhook (cards out), outgoing webhook with HMAC (`@MI` commands in) | signed URL / HMAC | when no delegated token | — |
| **E-mail** | SMTP (STARTTLS/SSL, AUTH) or Graph `POST /me/sendMail` (delegated `Mail.Send`) | relay credentials / sender's token | RCA report sharing, allowed domains only | `mock-mail` SMTP :2525, mailbox :8025 |
| **Telemetry (OTLP out)** | `POST {endpoint}/v1/traces · /v1/metrics · /v1/logs` (HTTP/protobuf) or gRPC | headers (vendor key) | the platform's own telemetry | collector emulator :8700`/otlp` |
| **AI models (LiteLLM)** | `POST /v1/chat/completions`, `GET /v1/models` | Bearer key (optional) | all agents; usage metered (`mi_llm_call`) | `mock-litellm` :8800 |
| **Microsoft Entra ID** (Access → Sign-in) | OIDC authorization code + PKCE, `login.microsoftonline.com/{tenant}/v2.0` | app registration | Cockpit sign-in, role mapping | `mock-graph` sign-in |
| **A2A** (Agent registry) | `GET /.well-known/agent-card.json`, JSON-RPC `message/send` | `X-API-Key` | Commander → LOB agents | real (our agents) |
| Lab (Demo lab, not an integration) | SAP OData `API_SALES_ORDER_SRV`, Basis, Salesforce REST, CPI `MessageProcessingLogs`, Salesforce Trust API | — | S3 diagnostics and runbook | `lab-sap` :8300, `lab-sfdc` :8400 |

**Platform APIs as built:** `/api/mis` (views, search, sort, paging), `/api/mi/{inc}` (+ `/owner`, `/resolve`,
`/retry-resolve`, `/comms*`, `/context*`, `/warroom*`, `/ai-usage`), `/api/approvals`, `/api/dashboard`, `/api/badges`,
`/api/me/ai-usage`, `/api/admin/*` (settings, tests, health, users, roles, agents, workflow, AI usage, scale), `/stream`
(SSE), `/tools/{tool}` (governed tool API for agents, `X-Agent-Key`), `/teams/outgoing`, `/reports/{inc}`.
**Not built:** Outlook mail (§3.7), `mi-a2a` server for Copilot Studio (§3.8), MCP gateway, push webhooks.

---

## 1. Design principle: "same API, different base URL"
- Each system has one **connector** (Python adapter + MCP server) that speaks the vendor's real API.
- In the prototype the connector points either at the **real system** (ServiceNow PDI, Teams, your LiteLLM, the public Salesforce Trust API) or at an **emulator** that implements the vendor's real paths, auth handshake and JSON shapes (OpsRamp, SAP, Salesforce org, SAP Integration Suite, Graph Mail).
- Going live means changing `*_BASE_URL` and credentials. **No connector code changes.**
- The MI Cockpit `/integrations` page shows a live **API activity log** (method, path, status, latency, connector, real or emulated), so the audience sees the real endpoint names during the demo.

## 2. Connector profiles
| System | Real base URL pattern | Real auth | Prototype target | Env vars |
|---|---|---|---|---|
| ServiceNow | `https://{instance}.service-now.com` | Basic or OAuth 2.0 | **Real PDI** | `SNOW_INSTANCE_URL`, `SNOW_USER`, `SNOW_PASSWORD` |
| OpsRamp | `https://{tenant}.api.opsramp.com` (or `https://api.opsramp.com`) | OAuth 2.0 client credentials | **`mock-opsramp`** (same paths) | `OPSRAMP_BASE_URL`, `OPSRAMP_TENANT_ID`, `OPSRAMP_CLIENT_ID`, `OPSRAMP_CLIENT_SECRET` |
| SAP S/4HANA | `https://{host}:{port}` (on-prem / private cloud) | Basic / X.509 / OAuth (per landscape) | **`lab-sap-s4`** emulator | `SAP_BASE_URL`, `SAP_CLIENT`, `SAP_USER`, `SAP_PASSWORD` |
| SAP Basis diagnostics | RFC/XBP via an automation or monitoring tool; SAP Cloud ALM APIs | per landscape | **`lab-sap-basis`** emulator (REST) | `SAP_BASIS_URL`, `SAP_BASIS_TOKEN` |
| SAP Integration Suite (Cloud Integration) | `https://{tenant}.integrationsuite.cfapps.{region}.hana.ondemand.com` | OAuth 2.0 (service key) | **`lab-cpi`** emulator | `CPI_BASE_URL`, `CPI_TOKEN_URL`, `CPI_CLIENT_ID`, `CPI_CLIENT_SECRET` |
| Salesforce org | `https://{mydomain}.my.salesforce.com` | OAuth 2.0 | **`lab-salesforce`** emulator | `SFDC_BASE_URL`, `SFDC_API_VERSION`, `SFDC_CLIENT_ID`, `SFDC_CLIENT_SECRET` |
| Salesforce Trust (status) | `https://api.status.salesforce.com` | none (public) | **Real** public API (emulator fallback) | `SFDC_TRUST_URL`, `SFDC_INSTANCE_KEY` |
| Microsoft Teams | Workflows webhook URL (Power Automate) / Graph `https://graph.microsoft.com/v1.0` | none (signed URL) / Entra OAuth | **Real** Workflows webhook + outgoing webhook | `TEAMS_WORKFLOW_URL_*`, `TEAMS_OUTGOING_HMAC` |
| Outlook mail | Graph `https://graph.microsoft.com/v1.0` | Entra OAuth | **`mock-mail`** (Graph-shaped paths) | `MAIL_BASE_URL`, `MAIL_MAILBOX` |
| Copilot Studio → MI | our A2A endpoint | API key (header) | **Real** (optional) | `A2A_API_KEY`, `PUBLIC_BASE_URL` |
| LiteLLM | your server | virtual key | **Real** (yours) | `LITELLM_BASE_URL`, `LITELLM_KEY_*` |

---

## 3. System-by-system reference

### 3.1 ServiceNow (real PDI now, corporate instance in 2027)
| Purpose | Method and path | Notes |
|---|---|---|
| Poll new/changed P1/P2 | `GET /api/now/table/incident?sysparm_query=active=true^priorityIN1,2^sys_updated_on>{ts}^ORDERBYsys_updated_on&sysparm_limit=100&sysparm_offset={n}&sysparm_display_value=false` | `ITSMSyncWorkflow` (file 07, section A2) |
| Read one incident | `GET /api/now/table/incident/{sys_id}` | |
| Update (work notes, `major_incident_state`, `parent_incident`, resolve) | `PATCH /api/now/table/incident/{sys_id}` | `major_incident_state`: `proposed`/`accepted`/`rejected`/`canceled` (MIM plugin) |
| Create P1 from alerts (Path B) | `POST /api/now/table/incident` | `impact=1`, `urgency=1` → priority 1 |
| Journal (timeline) | `GET /api/now/table/sys_journal_field?sysparm_query=element_id={sys_id}^elementINwork_notes,comments` | |
| Counts by priority (portfolio) | `GET /api/now/stats/incident?sysparm_count=true&sysparm_group_by=priority&sysparm_query=active=true` | Aggregate API |
| CMDB CI and relationships | `GET /api/now/table/cmdb_ci?sysparm_query=name={ci}` · `GET /api/now/table/cmdb_rel_ci?sysparm_query=parent={sys_id}^ORchild={sys_id}` · `GET /api/now/cmdb/instance/{className}/{sys_id}` | Table API + CMDB Instance API |
| Recent changes on CI | `GET /api/now/table/change_request?sysparm_query=cmdb_ci={sys_id}^end_date>javascript:gs.hoursAgoStart(48)` | |
| Emergency change (Tier 3) | `POST /api/sn_chg_rest/change/emergency` | Change Management API |
| Problem record (RCA) | `POST /api/now/table/problem` · `PATCH /api/now/table/problem/{sys_id}` | RCA agent writes `cause_notes`, `fix_notes`, `workaround`, `known_error` after approval |
| CAPA actions | `POST /api/now/table/problem_task` | One per CAPA item (owner group, due date) |
| Attach summary / RCA document | `POST /api/now/attachment/file?table_name=incident&table_sys_id={sys_id}&file_name=MI-Summary-v{n}.md` | Attachment API (also `table_name=problem` for the RCA) |
| Knowledge mirror | `POST /api/now/table/kb_knowledge` | `synth kb publish` |
| On-call / groups | `GET /api/now/table/sys_user_group` · `GET /api/now/table/sys_user_grmember` | on-call via seeded table in prototype |
| AI action records | `POST/PATCH /api/now/table/x_mim_ai_action` · `/x_mim_ai_comms` | Scoped app (file 01, section 5) |
| **Push (optional)** | Business rule on `incident` → `sn_ws.RESTMessageV2` → `POST {PUBLIC_BASE_URL}/itsm/webhook` | Signed with shared secret |

### 3.2 OpsRamp (emulated now, real tenant in 2027)
Real OpsRamp API surface implemented by `mock-opsramp`:

| Purpose | Method and path | Notes |
|---|---|---|
| Get token | `POST {base}/tenancy/auth/oauth/token` (form: `grant_type=client_credentials`, `client_id`, `client_secret`) | OpsRamp uses OAuth 2.0 client credentials; tokens expire in 7199 s and use the `global:manage` scope. The emulator issues tokens with the same lifetime |
| **Pull alerts (primary)** | `GET {base}/api/v2/tenants/{tenantId}/alerts/search?queryString=…&pageNo=1&pageSize=500&sortName=id&isDescendingOrder=false` | e.g. `queryString=states:CRITICAL,WARNING+startDate:{ts}` |
| Alert detail | `GET {base}/api/v2/tenants/{tenantId}/alerts/{alertId}` | |
| Create alert (used by lab bridge, scenario noise, Cockpit "Fire alert") | `POST {base}/api/v2/tenants/{tenantId}/alert` | Same body as real OpsRamp (`subject`, `currentState`, `app`, `component`, `resource{…}`, `alertTime`, …) |
| Search OpsRamp tickets (optional) | `GET {base}/api/v2/tenants/{tenantId}/incidents/search?queryString=…` | Not used for ITSM (ServiceNow is the record) |
| Push (optional, 2027) | OpsRamp alert forwarding / integration webhook → `POST {PUBLIC_BASE_URL}/opsramp/webhook` | Configure in the OpsRamp tenant |

**Prototype event path (no files):**
```
lab monitoring (Prometheus rules) → Alertmanager → am-bridge
   → POST mock-opsramp /api/v2/tenants/{t}/alert        (OpsRamp create-alert API)
scenario engine noise / Cockpit "Fire alert"
   → POST mock-opsramp /api/v2/tenants/{t}/alert
OpsRampPollWorkflow (Temporal, every 15 s, watermark = last alert updatedTime)
   → POST /tenancy/auth/oauth/token (cached ~2 h)
   → GET  /api/v2/tenants/{t}/alerts/search?queryString=startDate:{watermark}…
   → NATS events.alerts  → AlertCorrelationWorkflow / MajorIncidentWorkflow
```
**2027 switch:** set `OPSRAMP_BASE_URL=https://{tenant}.api.opsramp.com` and the real tenant ID, key and secret (from an OpsRamp *Custom Integration*). The poller and payload mapping stay the same. Optionally enable push mode.

### 3.3 SAP S/4HANA (emulated)
| Purpose | Real API | Emulator path (`lab-sap-s4`) |
|---|---|---|
| CSRF token | `GET /sap/opu/odata/sap/API_SALES_ORDER_SRV/` with header `x-csrf-token: Fetch` | same |
| Create sales order (traffic, integration) | `POST /sap/opu/odata/sap/API_SALES_ORDER_SRV/A_SalesOrder` | same (OData v2 JSON) |
| Read sales orders | `GET /sap/opu/odata/sap/API_SALES_ORDER_SRV/A_SalesOrder?$top=…&$filter=…` | same |
| Health | — | `GET /sap/public/ping` (emulates ICM ping) |

**SAP Basis diagnostics.** In real landscapes these come from SAP GUI transactions, RFC function modules, XBP or SAP Cloud ALM. The emulator exposes REST endpoints named after the transaction, and documents the real source each would map to:

| Diagnostic | SAP transaction | Real-world source (to confirm with your Basis team) | Emulator endpoint (`lab-sap-basis`) |
|---|---|---|---|
| Work processes (dialog/background busy) | SM50 / SM66 | RFC `TH_WPINFO`; SAP Cloud ALM Health Monitoring | `GET /basis/sm50/workprocesses` |
| Enqueue lock entries | SM12 | RFC `ENQUEUE_READ` | `GET /basis/sm12/locks?table=VBAK` |
| Background jobs | SM37 | XBP: `BAPI_XBP_JOB_SELECT`, `BAPI_XBP_JOB_STATUS_GET`; SAP Cloud ALM Job & Automation Monitoring | `GET /basis/sm37/jobs?name=ZBILL_MONTHEND` |
| Cancel job | SM37 → Cancel | XBP `BAPI_XBP_JOB_ABORT` | `POST /basis/sm37/jobs/{jobname}/{jobcount}/cancel` |
| Reschedule job | SM36/SM37 | XBP (job open/close with new start) | `POST /basis/sm37/jobs/{jobname}/reschedule` |
| Short dumps | ST22 | SNAP data via RFC / Cloud ALM | `GET /basis/st22/dumps?since=` |
| DB blocking sessions (HANA) | DBACOCKPIT / HANA cockpit | HANA system views (`M_BLOCKED_TRANSACTIONS`) | `GET /basis/db/blocking` |
| Restart dialog WPs (soft) | SM50 → restart | — | `POST /basis/sm50/restart-dialog` |

**SAP Cloud ALM (2027 option for monitoring events):** Health Monitoring, Job & Automation Monitoring, Integration & Exception Monitoring, plus the Business Service Management events API (`bsm-service/v1/events`, scope `calm-api.bsm.read`). These could feed OpsRamp, or the MI platform directly.

### 3.4 Salesforce
| Purpose | Real API | Prototype |
|---|---|---|
| OAuth token | `POST https://{mydomain}.my.salesforce.com/services/oauth2/token` | emulator |
| Query orders not yet in SAP | `GET /services/data/v{XX.X}/query?q=SELECT+Id,OrderNumber,Status,SAP_Order_Number__c+FROM+Order+WHERE+Status='Activated'+AND+SAP_Order_Number__c=null` | emulator (`lab-salesforce`) |
| Read / update order | `GET/PATCH /services/data/v{XX.X}/sobjects/Order/{Id}` | emulator |
| Org limits (API usage) | `GET /services/data/v{XX.X}/limits` | emulator |
| **Is Salesforce itself healthy?** | `GET https://api.status.salesforce.com/v1/instances/{instanceKey}/status` (public Trust API, no auth) | **Real call** (e.g. your org's instance key); emulator fallback if the demo network blocks it |

### 3.5 SAP Integration Suite: Cloud Integration (Salesforce → SAP order iFlow)
| Purpose | Real API | Prototype |
|---|---|---|
| Failed messages | `GET {tenant}/api/v1/MessageProcessingLogs?$filter=Status eq 'FAILED'&$top=50&$orderby=LogStart desc` | emulator (`lab-cpi`) |
| Error detail | `GET {tenant}/api/v1/MessageProcessingLogs('{MessageGuid}')/ErrorInformation/$value` | emulator |
| Retry / restart flow | Cloud Integration design-time/runtime APIs | emulator `POST /api/v1/IntegrationRuntimeArtifacts('{id}')/restart` (prototype convenience) |

*If you use MuleSoft instead of SAP Integration Suite, swap in Anypoint Monitoring / Runtime Manager APIs behind the same `integration-mcp` tools.*

### 3.6 Microsoft Teams
| Purpose | Prototype (no admin) | Production (2027, admin consent) |
|---|---|---|
| Post card to channel | `POST {Workflows webhook URL}` with Adaptive Card envelope | `POST https://graph.microsoft.com/v1.0/teams/{team-id}/channels/{channel-id}/messages` (or a bot) |
| Receive @mentions | Outgoing webhook → `POST {PUBLIC_BASE_URL}/teams/outgoing` (HMAC) | Bot Framework / M365 Agents SDK messaging endpoint |
| Create war-room channel | **as built:** ServiceNow creates it per MI | `POST /v1.0/teams/{team-id}/channels` |
| Bridge meeting | **as built:** the war-room channel's scheduled meeting (no separate bridge) | `POST /v1.0/me/onlineMeetings` (or for a service account) |
| Read channel conversation | outgoing webhook (@mentions only) / optional Power Automate | `POST /v1.0/subscriptions` on `/teams/{team-id}/channels/{channel-id}/messages` (change notifications) |

### 3.7 Outlook mail (Graph-shaped emulator)
| Purpose | Real Graph API | `mock-mail` implements |
|---|---|---|
| List inbox | `GET /v1.0/users/{mailbox}/mailFolders/inbox/messages?$filter=receivedDateTime ge {ts}&$orderby=receivedDateTime` | same path |
| Read message | `GET /v1.0/users/{mailbox}/messages/{id}` | same |
| Send | `POST /v1.0/users/{mailbox}/sendMail` | same (stores in outbox; optional Power Automate relay) |
| New-mail push | `POST /v1.0/subscriptions` (`resource: users/{mailbox}/mailFolders('inbox')/messages`) | emulator calls `{PUBLIC_BASE_URL}/mail/notify` on inject |

`MailPollWorkflow` pulls the inbox every 20 s (or receives the push) → NATS `events.mail`.

### 3.8 A2A (Copilot Studio or any A2A client → MI Commander)
| Purpose | Endpoint (our `mi-a2a`) |
|---|---|
| Agent discovery | `GET {PUBLIC_BASE_URL}/a2a/.well-known/agent-card.json` (the A2A spec renamed this from `agent.json` in v0.3) |
| Send task | `POST {PUBLIC_BASE_URL}/a2a/` JSON-RPC `message/send` |
| Stream | JSON-RPC `message/stream` (SSE) |
| Task status / cancel | JSON-RPC `tasks/get`, `tasks/cancel` |
| Auth | Header `X-API-Key: {A2A_API_KEY}` |

### 3.9 Your LiteLLM server
`POST /v1/chat/completions`, `POST /v1/embeddings`, `GET /v1/models` (preflight), with per-agent `Authorization: Bearer {virtual key}`.

### 3.10 MI platform APIs (for other teams and tools to connect)
| Endpoint | Purpose |
|---|---|
| `GET /api/incidents?state=active&priority=1,2` | Active incidents portfolio |
| `GET /api/incidents/{inc}/state` · `/timeline` | Live state (Temporal query) and timeline |
| `GET /api/incidents/{inc}/summary?variant=exec|full|handover|closure&version=latest` · `POST /api/incidents/{inc}/summary/refresh` | Major Incident Summary |
| `GET /api/rca/{inc}` · `POST /api/rca/{inc}/review` (`approve_preliminary`, `request_changes`, `approve_final`) | RCA workbench |
| `POST /api/incidents/{inc}/command` | `pause`, `resume`, `takeover`, `handback` |
| `GET /api/approvals?status=pending` · `POST /api/approvals/{id}/decision` | Approvals |
| `GET /stream/incidents/{inc}` · `GET /stream/portfolio` | SSE |
| `POST /opsramp/webhook` · `POST /itsm/webhook` · `POST /mail/notify` · `POST /teams/outgoing` | Inbound push endpoints |
| `POST /api/triggers/{alert|email|scenario}` | Demo/manual triggers (proxy to the emulators' real APIs) |
| MCP gateway `{PUBLIC_BASE_URL}/mcp` | Tools for other agent hosts (authenticated) |
| A2A `{PUBLIC_BASE_URL}/a2a` | Agent-to-agent |

---

### 3.x AWX / Ansible Automation Platform (remediation)
Controller REST API v2 (`/api/v2`, or `/api/controller/v2` behind the AAP 2.5 gateway), OAuth2 bearer token.
Calls: `GET ping/ me/ inventories/?name= inventories/{id}/hosts/ job_templates/ credential_types/?kind=ssh
organizations/?name= credentials/?name=`, `POST job_templates/{id}/launch/ {limit, extra_vars, job_type, credentials}`,
`GET jobs/{id}/ jobs/{id}/job_events/?counter__gt= jobs/{id}/job_host_summaries/`, `POST jobs/{id}/cancel/`,
`POST/PATCH credentials/` (Machine credentials pushed from the vault). Emulator: `mi/mocks/awx_app.py` (port 8900).
Vault: HashiCorp Vault / OpenBao KV v2 (`/v1/auth/approle/login`, `/v1/<mount>/data|metadata/<prefix><name>`,
`/v1/sys/health`) or Azure Key Vault (`/secrets/{name}?api-version=7.4`, client-credentials token). docs/16.

AWX job results: `GET jobs/{id}/stdout/?format=txt` (output in the Cockpit drawer and RCA), host summaries per job.

### 3.y ServiceNow Change Management (change control for AWX steps)
`POST /api/sn_chg_rest/change/normal` · `/change/emergency` · `/change/standard/{template_sys_id}` with
`short_description, description, cmdb_ci, assignment_group, justification, implementation_plan, backout_plan`.
Approval is read from `GET /api/now/table/change_request/{sys_id}` (`state` -4 Assess, -3 Authorize, -2 Scheduled,
-1 Implement, 0 Review, 3 Closed, 4 Canceled; `approval` requested/approved/rejected). Close:
`PATCH change_request/{sys_id} {state: 3, close_code: successful|unsuccessful, close_notes}`; work notes on both the
incident and the change. Emulator: standard changes are pre-approved; normal/emergency are approved after
`SN_CHANGE_AUTO_APPROVE_S` (20 s) or with `POST :8100/lab/change/{number}/approve|reject`.

### 3.z Knowledge sources (no RAG pipeline in the platform; it calls yours)
- **RAG agent (A2A)**: `GET /.well-known/agent-card.json`; `POST /` JSON-RPC `message/send` with a data part
  `{skill: "retrieve", query, top_k, sources?}` → result parts: text (answer) + data
  `{answer, passages: [{doc_id, title, source, url, text, score}], index}`. **REST**: `POST /v1/retrieve {query, top_k}`
  → same body. Header `X-API-Key` when set. Emulator `mi/mocks/rag_app.py` (port 8960): BM25 over the knowledge
  folder plus the synthetic Confluence and SharePoint documents.
- **Confluence Cloud**: `GET /wiki/rest/api/search?cql=type=page AND text ~ "<q>" AND space in ("ITOPS")&limit=n`,
  Basic auth (e-mail + API token); page body `GET /wiki/api/v2/pages/{id}?body-format=storage`. Emulator port 8970.
- **SharePoint (Microsoft Graph)**: app-only token (`client_credentials`, Entra app with `Sites.Read.All`), then
  `POST /v1.0/search/query {requests: [{entityTypes: ["driveItem","listItem"], query: {queryString: "<q> path:<site>"},
  region: "<NAM|EUR|APC|IND…>", size}]}` — region is required with application permissions. Emulator: the Graph mock.

### 3.w Runbooks in Git
Git over HTTPS (`http.extraHeader` Basic with user + token, token from the vault if set) or SSH (deploy key from the
vault). Push webhook: `POST /api/hooks/git` — GitHub `X-Hub-Signature-256` (HMAC-SHA256 of the body with the secret)
or GitLab `X-Gitlab-Token`; a push to the configured branch triggers a pull, other branches are ignored.

## 4. Event ingestion matrix (all API-based)
| Source | Mode | API used | Temporal workflow | NATS subject |
|---|---|---|---|---|
| ServiceNow incidents (P1/P2) | Pull (10 s) / push optional | Table API | `ITSMSyncWorkflow` | `events.itsm` |
| OpsRamp alerts | Pull (15 s) / push optional | `alerts/search` | `OpsRampPollWorkflow` | `events.alerts` |
| SAP job/health events (optional direct) | Pull (30 s) | Basis emulator / SAP Cloud ALM | `SapMonitorPollWorkflow` | `events.alerts` |
| Integration failures | Pull (30 s) | `MessageProcessingLogs` | `IntegrationPollWorkflow` | `events.alerts` |
| Salesforce Trust | Pull (60 s) while an incident touches Salesforce | Trust API | activity in `LOBInvestigation` | — |
| Mail | Pull (20 s) / push | Graph-shaped messages | `MailPollWorkflow` | `events.mail` |
| Teams | Push | Outgoing webhook | — | `events.chat` |
| Copilot / A2A | Push | A2A JSON-RPC | — | `events.chat` |

All pollers keep their **watermark in Temporal workflow state**, so restarts never skip or duplicate events. Dedup keys go into Redis.

---

## 5. How this shows in the demo walkthrough
The MI Cockpit `/integrations` **API activity log** and the War Room evidence chips show the real endpoint names as they're called:

| Demo moment | API calls the audience sees |
|---|---|
| Fault starts | `POST /api/v2/tenants/{t}/alert` (bridge → OpsRamp emulator) ×N → `GET /api/v2/tenants/{t}/alerts/search` (poller) |
| P1 appears in ServiceNow | `POST /api/now/table/incident` (Path B) or `GET /api/now/table/incident?…priorityIN1,2…` (Path A) |
| Triage | `GET /api/now/table/cmdb_rel_ci…`, `GET /api/now/table/change_request…` (finds CHG0031902) |
| SAP diagnosis | `GET /basis/sm50/workprocesses` (dialog WPs 20/20 busy), `GET /basis/sm12/locks?table=VBAK`, `GET /basis/sm37/jobs?name=ZBILL_MONTHEND`, OData `POST …/A_SalesOrder` → 503 |
| Salesforce side | `GET /services/data/v{XX.X}/query?q=…Order…` (backlog 412), `GET https://api.status.salesforce.com/v1/instances/{key}/status` (Salesforce healthy → problem is downstream) |
| Integration | `GET /api/v1/MessageProcessingLogs?$filter=Status eq 'FAILED'` (HTTP 503 from API_SALES_ORDER_SRV) |
| MI declared | `PATCH /api/now/table/incident/{sys_id}` (`major_incident_state=accepted`), Teams Workflows POST |
| Fix | `POST /api/sn_chg_rest/change/emergency` → `POST /basis/sm37/jobs/ZBILL_MONTHEND/{count}/cancel` → `POST /basis/sm50/restart-dialog` → CPI restart → verify |
| Exec comms | `POST /v1.0/users/mim@northwind.example/sendMail` (Graph-shaped) |
| Copilot question (optional) | A2A `message/send` on `/a2a/` |

**Presenter line:** *"Every call you see uses the vendor's real API. On go-live we change the base URL and credentials, not the code."*
