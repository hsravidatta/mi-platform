# mi-platform: AI-led Major Incident Management (prototype)

One AI agent acts as the single Major Incident (MI) SPOC across ERP (SAP, Salesforce), Network, Security and Cloud.
It runs end to end on **one Linux host** with **synthetic data**, and needs **no admin rights, client ID or client
secret** anywhere. The adapters use the real API paths of ServiceNow, OpsRamp, SAP OData, SAP Integration Suite,
Salesforce and Teams, so you can later point them at the real systems.

```
OpsRamp alerts ─┐                                   ┌─ mi-agent-erp      (SAP / Salesforce LOB repo)
ServiceNow P1 ──┼─► intake ─► Temporal MI workflow ─┼─ mi-agent-network  (LOB repo)        A2A, X-API-Key
                │   (NATS)    LangGraph Commander   ├─ mi-agent-security (LOB repo)
                │             Runbook · Summary     └─ mi-agent-cloud    (LOB repo)
                │             Approvals (HITL) ─► Executor (only writer) ─► SAP/CPI lab on this host
                └──────────────► MI Cockpit (FastAPI + SSE) · Teams Workflows webhook · Postgres · Redis
```

Design documents (blueprint v0.6) are in [`docs/`](docs). The architecture diagram is
[`docs/MI_Final_Architecture.html`](docs/MI_Final_Architecture.html).

## Repositories

| Repo | Owner | What it holds |
|---|---|---|
| `mi-platform` (this one) | MI platform team | Commander, Runbook and Summary agents, Temporal workflows, intake, governed tool API, MI Cockpit, ServiceNow/OpsRamp emulators, SAP/Salesforce lab, knowledge base, deployment |
| `mi-agent-erp` | ERP-SAP-Basis | SAP S/4HANA, CPI and Salesforce investigator |
| `mi-agent-network` | Network Ops | WAN, LB and DNS investigator |
| `mi-agent-security` | SecOps | Security-signal investigator |
| `mi-agent-cloud` | Cloud Platform | Host, VM and platform investigator |

The four LOB repos are **git submodules** under `agents/`. Each LOB changes its own rules, tests and version, and
the platform pins the commit it runs. LOB agents can only *read* through the platform's governed tool API
(`POST /tools/<tool>` with `X-Agent-Key`). Every write action goes through the Executor after a human approval.

## What works in this release (walking skeleton)

- **Scenario S3: SAP month-end order outage**, end to end. The OpsRamp-style monitor raises alerts from the SAP lab,
  intake correlates them and opens a **P1** in ServiceNow, and 6 user incidents plus a P2 are linked as children.
  The Commander proposes the MI and waits for a **Tier-2 declaration approval**, with an escalation ladder that never
  auto-approves. After declaration, the four LOB agents investigate in parallel over **A2A** and the Runbook agent
  runs RB-SAP-002 diagnostics. The Commander merges the findings and raises an **emergency change**, then asks for
  the **Tier-3/Tier-2 remediation approvals**. The Executor cancels the billing job, restarts the dialog work
  processes, reschedules the job and replays the CPI messages. Verification passes, the incident is resolved in
  ServiceNow, its children are closed, and the summary is versioned (v1 to v4).
- **Several P1/P2s at once.** Each P1 gets its own Temporal workflow `mi-<INC>`. P2s are watched, and related
  incidents are linked as children.
- **MI Cockpit** at `:8000`: local sign-in (3 roles), live timeline (SSE), stage stepper, approvals with deep
  links, summary, lab health, tool-call governance ledger and API-activity log. The Entra ID button is present but
  disabled until milestone 3.
- **Teams without admin.** Adaptive Cards go to a *Workflows* webhook URL that you create in your own channel.
  An *outgoing webhook* (HMAC) accepts `status`, `summary <INC>`, `approve <ID>` and `reject <ID> <reason>`.
- **LLM optional.** `LLM_MODE=rules` runs with no model at all. `live` uses **your LiteLLM server**
  (OpenAI-compatible). `record` and `replay` give a deterministic demo.

Not in this release (see [Roadmap](#roadmap)): scenarios S1 Email and S2 Internet, the RCA agent, Entra ID sign-in,
local models (Laya, Qwen3) and the resilience extras from `docs/11`.

## Deploy, step by step

Tested on **Ubuntu 22.04/24.04**, x86_64, 4 vCPU, 8 GB RAM, 20 GB disk. Everything runs on this one host.

### 1. Clone (with the LOB agent repos)
```bash
git clone --recurse-submodules https://github.com/<owner>/mi-platform.git
cd mi-platform
```
The submodule URLs are relative (`../mi-agent-erp.git`), so they resolve to the same owner you cloned from.
If you cloned without `--recurse-submodules`, step 3 fetches them.

### 2. Install host prerequisites (Docker Engine + Compose v2, git, make)
```bash
make install          # runs scripts/install.sh (uses sudo for apt only)
newgrp docker         # or log out and back in, so your user can run docker
```

### 3. Bootstrap: fetch agents, create `.env` with generated secrets
```bash
make bootstrap
```
This prints the **MI Cockpit password** for `priya.nair` (MIM manager), `arjun.mehta` (LOB engineer) and
`maria.rossi` (ELT viewer). It is also in `.env` under `COCKPIT_USERS`. `.env` is git-ignored: never commit it.

### 4. Preflight
```bash
make preflight        # checks Docker, ports 80/443/8000/8100/8200/8233/8300/8400/8501-8504, RAM, disk
```

### 5. Start everything
```bash
make up               # builds images, starts 18 services incl. nginx; the bootstrap container seeds data and starts pollers
make status
```
- MI Cockpit: **https://<this-host>** through nginx (self-signed certificate; see [HTTPS](#https-nginx-reverse-proxy)).
  On the host itself, http://localhost:8000 also works.
- Temporal UI: http://localhost:8233
- ServiceNow emulator: http://localhost:8100/api/now/table/incident
- SAP lab: http://localhost:8300/lab/status · Salesforce/CPI lab: http://localhost:8400/lab/status

### 6. Run the demo
Sign in to the Cockpit at https://<this-host> as `priya.nair` and press **Start S3**, or run `make demo`. Then:
1. Watch alerts become a P1, children get linked, and the declaration approval appear (about 1 minute).
2. Approve **INC…-declare** in the Cockpit, by Teams `approve <ID>`, or by setting *Major incident state =
   Accepted* on the P1 in ServiceNow (the PDI Workbench path).
3. Watch the LOB A2A findings, runbook diagnostics and summary v2 arrive. Approve **R1** (Tier 3), then **R2–R4**.
4. Verification passes. The workflow reaches **RESOLVED** and summary v4 is posted.

`make reset` restores the starting state. `make chaos-worker` kills one worker mid-incident to show that Temporal
resumes the work on the other. `make break-sap` injects the fault by hand.

### 7. Stop
```bash
make down             # keeps data
make clean            # also deletes the volumes
```

### HTTPS (nginx reverse proxy)
`nginx` (1.27) terminates TLS on **443** and redirects **80** to it, then proxies to the Cockpit on `api:8000`.
The live timeline (`/stream`, Server-Sent Events) is proxied without buffering.

- `make bootstrap` and `make up` create a self-signed certificate in `docker/nginx/certs/` (git-ignored) if there
  isn't one. Its names cover `localhost`, `127.0.0.1`, this host's name and its IPv4 addresses.
- Add a DNS name or IP and reload nginx: `make certs FORCE=1 NAMES="mi-demo.corp.local 10.0.0.25"`.
- Browsers warn about a self-signed certificate. To trust it on a Linux client:
  `sudo cp docker/nginx/certs/mi.crt /usr/local/share/ca-certificates/mi-cockpit.crt && sudo update-ca-certificates`.
  On Windows, import `mi.crt` into *Trusted Root Certification Authorities*.
- To use your own certificate, put it in `docker/nginx/certs/` as `mi.crt` (full chain) and `mi.key`, then
  `docker compose restart nginx`.
- Port 8000 is published on `127.0.0.1` only (`API_BIND`), so other machines must go through nginx.
  Ports can be changed with `HTTPS_PORT` and `HTTP_PORT` in `.env`. If you change `HTTPS_PORT`, open
  `https://<host>:<port>` directly, because the port-80 redirect assumes 443.
- Set `PUBLIC_BASE_URL=https://<host>` in `.env` (bootstrap does this) so links in Teams cards use HTTPS.
  A Teams *outgoing webhook* needs a publicly trusted certificate, so a self-signed one is enough only for the
  Cockpit and the Workflows cards.

### Without Docker (optional)
`make native-up` runs the same services as local processes (`scripts/dev_native.sh`). It needs PostgreSQL 16 with
pgvector, Redis, `nats-server` 2.10 and the `temporal` CLI 1.6 on the PATH, plus a Python 3.12 venv with
`pip install -e '.[dev]'` and each `agents/mi-agent-*/requirements.txt`. `make native-down` stops it.

## Connect real systems (when you have them)

| System | What to set in `.env` | Notes |
|---|---|---|
| **ServiceNow PDI** | `ITSM_ADAPTER=pdi`, `SNOW_INSTANCE_URL`, `SNOW_USER`, `SNOW_PASSWORD`; remove `mock-itsm` from `COMPOSE_PROFILES` | Basic auth on your own PDI, no OAuth app needed. Same Table API paths. Install the *Major Incident Management* plugin on the PDI for `major_incident_state`. |
| **Your LiteLLM** | `LLM_MODE=live`, `LITELLM_BASE_URL`, `LITELLM_API_KEY`, `LITELLM_MODEL_FAST`, `LITELLM_MODEL_REASONING` | Aliases `mi-fast` and `mi-reasoning` map to models in your LiteLLM config. Use `record` once and then `replay` for a repeatable ELT demo. |
| **Teams cards** | `TEAMS_WORKFLOW_URL_WARROOM`, `TEAMS_WORKFLOW_URL_EXEC` | In your channel: *Workflows → "Post to a channel when a webhook request is received"*. Copy the URL. |
| **Teams commands** | `TEAMS_OUTGOING_HMAC`, `TEAMS_APPROVERS="Display Name:cockpit.login"`, `PUBLIC_BASE_URL` (must be HTTPS and reachable from Teams) | Channel → *Manage team → Apps → Create an outgoing webhook*. Callback URL `<PUBLIC_BASE_URL>/teams/outgoing`. Paste the security token into `TEAMS_OUTGOING_HMAC`. |
| **OpsRamp** | `OPSRAMP_BASE_URL`, `OPSRAMP_TENANT_ID`, `OPSRAMP_CLIENT_ID`, `OPSRAMP_CLIENT_SECRET` | Needs an OpsRamp API integration (client credentials), which is an admin step, so the emulator is the default. |
| **Salesforce Trust** | `SFDC_INSTANCE_KEY` | Public status API, no auth. |

## Layout

```
mi/
  agents/        commander (LangGraph triage + merge), runbook, summary, a2a_client
  workflows/     Temporal: MajorIncidentWorkflow, ApprovalWorkflow, ITSMSync, OpsRampPoll + activities
  intake/        NATS consumers: alert correlation, ITSM changes, child linking, approvals from ServiceNow
  tools/         governed tool registry: per-agent allow-list, risk tier, audit ledger
  clients/       ServiceNow, OpsRamp, SAP/SFDC lab, Teams, LiteLLM (all calls logged)
  mocks/         ServiceNow Table API + Change API emulator, OpsRamp v2 emulator
  lab/           SAP S/4HANA + Basis lab, Salesforce + CPI lab, monitor → OpsRamp, labctl
  api/           MI Cockpit (FastAPI, SSE, local auth, approvals, Teams outgoing, tool gateway)
knowledge/       runbooks, known errors, PIRs, service docs (markdown + front matter)
agents/          LOB agent repos (git submodules)
docs/            blueprint and architecture
docker/nginx/     nginx.conf (TLS reverse proxy); certs/ is generated and git-ignored
scripts/         install, bootstrap, preflight, gen_cert, demo, dev_native, models_pull
```

## Tests
```bash
make test        # platform unit tests + each LOB repo's tests
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| `permission denied ... docker.sock` | Run `newgrp docker`, or log out and back in after `make install`. |
| Cockpit shows nothing after **Start S3** | `docker compose logs bootstrap`: the pollers start only when Temporal is healthy. Run `docker compose restart bootstrap`. |
| Temporal `shard status unknown` | An old Temporal is still running or its DB is stale. Run `make down && make up`, or `make clean` for a fresh start. |
| Agents show `unknown agent key` (401) | `AGENT_KEYS` is empty: delete `.env` and rerun `make bootstrap`. |
| `agents/mi-agent-* missing` | `git submodule update --init --recursive`. Check that the four LOB repos exist under the same owner. |
| Browser shows *Your connection is not private* | Expected with the self-signed certificate. Trust `docker/nginx/certs/mi.crt` (see HTTPS), or click through for the demo. |
| `https://<host>` gives 502 | The api container isn't up yet: `make logs SVC=api`. |
| Live timeline doesn't update over HTTPS | Check that `/stream` still has `proxy_buffering off` in `docker/nginx/nginx.conf`. |
| Port in use | `make preflight` names it. Stop that service or change the port mapping in `docker-compose.yml`. |

## Roadmap

| Milestone | Adds |
|---|---|
| **M1 (this)** | Walking skeleton: S3 end to end, A2A LOB repos, approvals, Cockpit, Teams no-admin |
| M2 | Scenarios S1 Email (Exchange/M365 lab) and S2 Internet (WAN/DNS lab); RCA agent with 5-whys and PIR draft; local models via `make models` (`models/models.lock.yaml`) |
| M3 | Entra ID sign-in (Keycloak broker, no app registration needed in your tenant for the demo), Cockpit history and PIR pages |
| M4 | Resilience from `docs/11`: circuit breakers, bulkheads, chaos drills, adaptive concurrency, game-day script |

## Safety rules built in
- Agents never write. Only `svc-executor` runs write tools, and only with an approved approval ID of the right tier.
- Approvals never auto-approve. They escalate along a ladder (15/30/60 business minutes) to people.
- Every tool call and every outbound API call is recorded (`mi_tool_call`, `mi_api_call`) and shown in the Cockpit.
- All data is synthetic. No secrets are in the repo; `bootstrap` generates them into the ignored `.env`.
