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
  runs RB-SAP-002 diagnostics. The Commander merges the findings, then asks for
  the **Tier-3/Tier-2 remediation approvals**. The Executor cancels the billing job, restarts the dialog work
  processes, reschedules the job and replays the CPI messages. Verification passes, the incident is resolved in
  ServiceNow, its children are closed, and the summary is versioned (v1 to v4).
- **MI intake agent**: watches ServiceNow (changes every 5 s, plus a sweep of every open major incident each minute
  and at start-up), so P1s, MIM Workbench proposed/accepted incidents and MIs that existed before start-up are all
  picked up; an MI accepted in ServiceNow starts already declared. Integrations can carry your own **alias**
  (e.g. ServiceNow shown as *IRIS*).
- **Several P1/P2s at once.** Each P1 gets its own Temporal workflow `mi-<INC>`. P2s are watched, and related
  incidents are linked as children.
- **MI Cockpit**: local sign-in (3 roles), live everywhere (SSE).
  - **Dashboard:** running MIs side by side (each with its own stage, "needs you / agents working" banner and inline
    approve), KPIs (waiting on humans, agents healthy, integrations healthy, median time to restore, detect → declare),
    agent fleet, MI trend and recently resolved MIs with reports.
  - **MI workspace** per incident: stage stepper with timestamps, approvals with why / blast radius / rollback /
    change, and tabs for overview, war room, timeline, investigation (LOB findings + runbook diagnostics),
    actions, versioned summary and RCA report. Every click shows a live tracker of what the platform did next.
  - **War room** per declared MI: on-call SMEs invited from the roster, chat in the Cockpit or via `@MI` in Teams,
    agent events mirrored in, the Scribe agent tags decisions / actions / customer impact / hypotheses, `@mi` answers.
  - **Agents:** all 12 agents with live health (A2A card probe / Temporal pollers), busy/idle, owner, autonomy,
    tool calls and last action.
  - **History & reports:** searchable MI history and printable RCA reports.
- **RCA agent**: at resolution it drafts the post-incident report (five whys from the known error, contributing
  factors, SME notes from the war room, approvals, timeline, preventive actions) and raises a ServiceNow problem.
- **Scenario S1 (Email)** runs alongside S3 to show two P1s at once. No runbook matches, so engineers fix it in
  the war room and the MIM manager clicks *Mark resolved*.
- **Teams per MI with the MIM manager's Microsoft 365 token.** ServiceNow creates each MI's war-room channel with a
  scheduled meeting in it (one place for SMEs and the MIM manager) and writes both links into the incident; the MIM
  manager pastes the executive channel (or Admin sets a default). Agents post through Microsoft Graph as that
  manager, read channel replies and the meeting transcript (after it ends) back into the war room, and accept
  uploaded transcripts when reading is not consented. Posting needs no admin; reading needs admin consent. A Graph emulator runs the whole
  flow in the lab. Fallback: *Workflows* webhook (trigger set to **Anyone**) and an *outgoing webhook* (HMAC) for
  `status`, `summary <INC>`, `approve <ID>`, `reject <ID> <reason>`. See [`docs/14`](docs/14_Teams_Integrations_Agents_Workflow.md).
- **Integrations**: ServiceNow (Major Incident, Change, Problem and ITOM modules on one connection), OpsRamp (where
  SolarWinds, CloudWatch and Azure Monitor data arrive), **Dynatrace**, **Splunk**, **AppDynamics** and Microsoft
  Teams, each with an emulator on its real API paths. **Admin ▸ Integrations** has a tab per product with
  *Configuration* / *Test & health*; AI models and the demo lab are under Platform.
- **Context agent**: one context pack per MI (CMDB impact, changes in the 72 h before with the suspicious ones
  flagged, open problems, alerts from every source, Splunk errors, similar MIs), refreshed every 10 minutes; triage,
  the investigating agents, the updates and the RCA all use it.
- **Comms agent**: the war-room (technical) and executive (business) updates: initial notification within 15 minutes,
  then every 30 minutes or at each milestone, and a final update. The MI owner approves and can edit each one; MIM
  managers can post an update at any time.
- **White-labelling**: product name and a logo for the dark and light theme (Admin ▸ General & branding). A **profile menu** (avatar, top right) gives
  everyone Profile & settings, Dark / Light / System theme, and a photo synced from Microsoft 365 or uploaded.
- **Agent registry and workflow editor.** Register any A2A agent, hosted anywhere, with its triggers, tool
  allow-list and keys (Admin ▸ Agent registry). The **Workflow** page shows how agents are called; admins and
  `workflow_admin` roles edit it as new versions. Each MI shows its *Workflow run* trace.
- **LLM optional.** `LLM_MODE=rules` runs with no model at all. `live` uses **your LiteLLM server**
  (OpenAI-compatible). `record` and `replay` give a deterministic demo.

- **Roles and sign-in**: 9 demo users across 5 roles (approval tier × domain), local accounts plus Microsoft Entra ID
  (OIDC + PKCE) mapped by UPN, app role or group; a simulator shows the mapping without a tenant.

Not in this release (see [Roadmap](#roadmap)): an Email lab with self-healing (S1 is human-led), scenario S2
Internet, local models (Laya, Qwen3) and the resilience extras from `docs/11`.

**What to configure for real systems** (ServiceNow PDI, Teams channels and war room, agents, roster,
LiteLLM, Entra ID): [`docs/12_Configuration_Guide.md`](docs/12_Configuration_Guide.md).
**Tools and technologies used, and why:** [`docs/13_Technology_Stack.md`](docs/13_Technology_Stack.md).
**Teams per MI, integrations, Context and Comms agents, agent registry, workflow editor, white-labelling:** [`docs/14_Teams_Integrations_Agents_Workflow.md`](docs/14_Teams_Integrations_Agents_Workflow.md).

**Enterprise scale, usability (role welcome, ? help, focus mode, sortable lists) and AI usage metering (requests, input/output tokens, cost by MI, agent and model):** [`docs/15_Enterprise_Scale_and_UX.md`](docs/15_Enterprise_Scale_and_UX.md).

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
This prints the **MI Cockpit password**, shared by all demo users. It is also in `.env` under `COCKPIT_USERS`.
`.env` is git-ignored: never commit it. Already bootstrapped before this version? Run `make users` to add the
new demo users.

| Login | Person | Role | Approves |
|---|---|---|---|
| `priya.nair`, `ryan.mitchell`, `maxwell.okafor` | Priya Nair, Ryan Mitchell, Maxwell Okafor | MIM manager | everything (Tier 1–3), declares MIs, pause, mark resolved, demo controls |
| `arjun.mehta` | Arjun Mehta | LOB on-call lead | Tier ≤ 2, any domain, declares MIs |
| `wei.zhang`, `fatima.alsayed` | Wei Zhang (SAP), Fatima Al-Sayed (Salesforce) | Application engineer | Tier ≤ 2 application steps (SAP, CPI, Salesforce) |
| `diego.hernandez`, `aiko.tanaka` | Diego Hernández (Linux), Aiko Tanaka (Windows) | Windows / Linux engineer | Tier ≤ 2 infrastructure steps (hosts, OS, VMs) |
| `maria.rossi` | Maria Rossi (CFO) | Executive viewer | nothing (read-only) |
| `admin` | Platform Admin | Executive viewer + **Admin** | nothing; opens the Admin pages (`priya.nair` also has Admin) |

**Admin** (menu → Admin): connections with *Test connection*, automatic health checks, sign-in/SSO, users, roles,
network (proxy, CA) and an audit log. Values saved there override `.env` and apply within about 10 seconds; see
[`docs/12` §9–10](docs/12_Configuration_Guide.md) (including "ServiceNow works in Postman but not here").

People and roles start from [`config/access.yaml`](config/access.yaml) and are then managed in **Admin → Users /
Roles / Sign-in**, which also maps **Entra ID** sign-ins (by UPN, app role or group) to the same roles. Details: [`docs/05` §0.2](docs/05_MI_Cockpit_Spec.md) and
[`docs/12` §8](docs/12_Configuration_Guide.md).

### 4. Preflight
```bash
make preflight        # checks Docker, ports 80/443/8000/8100/8200/8233/8300/8400/8501-8504/8600/8700, RAM, disk
```

### 5. Start everything
```bash
make up               # builds images, starts 18 services incl. nginx; the bootstrap container seeds data and starts pollers
make status
```

**Or on Kubernetes** (one Helm chart for dev and production; on an EC2 instance or any Linux host):
```bash
sudo bash scripts/k8s/install-prereqs.sh   # once: Docker, kubectl, Helm, k3d
make k8s-up                                # detects dev/prod, sizes for this machine, creates k3d, installs
```
Step by step for a first install on EC2: [`docs/21`](docs/21_Kubernetes_and_EC2_Install.md).
- MI Cockpit: **https://<this-host>** through nginx (self-signed certificate; see [HTTPS](#https-nginx-reverse-proxy)).
  On the host itself, http://localhost:8000 also works.
- Temporal UI: http://localhost:8233
- ServiceNow emulator: http://localhost:8100/api/now/table/incident
- SAP lab: http://localhost:8300/lab/status · Salesforce/CPI lab: http://localhost:8400/lab/status
- Teams (Graph) emulator: http://localhost:8600/lab/state · Dynatrace / AppDynamics / Splunk emulator: http://localhost:8700/healthz

### 6. Run the demo
Sign in to the Cockpit at https://<this-host> as `priya.nair`, pick **S1 + S3 together** in the top bar and press
**Start** (or `make demo` for S3 only). Then:
1. Dashboard: alerts become a P1 for SAP; a user raises a P1 for email. Both cards show **Needs you · Approve:
   Declare Major Incident** (about 1 minute). Children and the P2 are linked to the SAP MI.
2. Approve each declaration on its card (or in Teams `@MI approve <ID>`, or *Major incident state = Accepted* in
   ServiceNow). The tracker shows: declared → war room opened → agents investigating.
3. Open a war room: the synthetic SMEs post what they see and decide; the Scribe tags it; try `@mi approvals`.
4. SAP MI: LOB findings and runbook diagnostics arrive; approve **R1** (Tier 3), then **R2–R4**.
   Verification passes, it resolves, and the RCA report and problem record appear.
5. Email MI: no runbook matched, so it waits for people. When the SMEs say the queue drained, click
   **Mark resolved** and type what fixed it. The RCA agent drafts its report too.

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
| **Teams commands** | `TEAMS_OUTGOING_HMAC_WARROOM` and `TEAMS_OUTGOING_HMAC_EXEC` (one per team; `TEAMS_OUTGOING_HMAC` for a single team), `PUBLIC_BASE_URL`, `TEAMS_APPROVERS` only for people whose Teams identity differs from their Cockpit login (must be HTTPS and reachable from Teams) | Channel → *Manage team → Apps → Create an outgoing webhook*. Callback URL `<PUBLIC_BASE_URL>/teams/outgoing/warroom` in the war-room team, `/teams/outgoing/exec` in the exec team (read-only). Paste each team's security token into its field. |
| **OpsRamp** | `OPSRAMP_BASE_URL`, `OPSRAMP_TENANT_ID`, `OPSRAMP_CLIENT_ID`, `OPSRAMP_CLIENT_SECRET` | Needs an OpsRamp API integration (client credentials), which is an admin step, so the emulator is the default. |
| **Dynatrace** | `DYNATRACE_URL`, `DYNATRACE_API_TOKEN` | API token with `problems.read`, `entities.read`. |
| **AppDynamics** | `APPD_URL`, `APPD_ACCOUNT`, `APPD_CLIENT_ID`, `APPD_CLIENT_SECRET` | OAuth API client with a read-only role. |
| **Splunk** | `SPLUNK_URL` (port 8089), `SPLUNK_TOKEN`, `SPLUNK_INDEX` | Authentication token with search rights. |

## Layout

```
mi/
  agents/        commander (LangGraph triage + merge), runbook, summary, scribe (war room), rca, a2a_client
  workflows/     Temporal: MajorIncidentWorkflow, ApprovalWorkflow, ITSMSync, OpsRampPoll + activities
  intake/        NATS consumers: alert correlation, ITSM changes, child linking, approvals from ServiceNow
  tools/         governed tool registry: per-agent allow-list, risk tier, audit ledger
  clients/       ServiceNow, OpsRamp, SAP/SFDC lab, Teams, LiteLLM (all calls logged)
  mocks/         ServiceNow Table API + Change API emulator, OpsRamp v2 emulator
  lab/           SAP S/4HANA + Basis lab, Salesforce + CPI lab, monitor → OpsRamp, labctl
  api/           MI Cockpit (FastAPI, SSE, local auth, dashboard/workspace read models, war room, reports, tool gateway)
  warroom.py     war room per MI · history.py  synthetic MI history
knowledge/       runbooks, known errors, PIRs, service docs, on-call roster
agents/          LOB agent repos (git submodules)
docs/            blueprint and architecture
config/          access.yaml: people, roles, approval domains, Entra ID mapping
docker/nginx/     nginx.conf (TLS reverse proxy); certs/ is generated and git-ignored
scripts/         install, bootstrap, preflight, gen_cert, demo, dev_native, models_pull
```

## Tests
```bash
make test        # platform unit tests + each LOB repo's tests
```

## Troubleshooting

- **Agents page / ServiceNow test says the MI intake agent "has not polled yet"**: press **Start pollers** (Admin ▸
  Integrations ▸ ServiceNow ▸ Test & health) or run `docker compose exec api mi start-pollers`. Workers also start
  missing pollers by themselves within 5 minutes. `docker compose logs bootstrap` shows why the first start failed.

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
| ServiceNow works in Postman but not here | Admin → Connections → ServiceNow → **Test connection**; usually a proxy, a corporate CA or a `$` in the password (`docs/12` §10) |
| Locked out of Admin | `docker compose exec api mi admin set-password <login>` / `mi admin grant-admin <login>` |
| Port in use | `make preflight` names it. Stop that service or change the port mapping in `docker-compose.yml`. |

## Roadmap

| Milestone | Adds |
|---|---|
| **M1** | Walking skeleton: S3 end to end, A2A LOB repos, approvals, Cockpit, Teams no-admin |
| **M1.1 (this)** | Command-centre Cockpit (dashboard, multi-MI workspaces, agents, history), war room + Scribe, RCA agent, S1 human-led scenario |
| M2 | Email lab with self-healing and S2 Internet (WAN/DNS lab); PDI CMDB seed by sys_id; local models via `make models` |
| M3 | Keycloak broker (shared login for more apps), TOTP for MIM managers, PIR review workflow |
| M4 | Resilience from `docs/11`: circuit breakers, bulkheads, chaos drills, adaptive concurrency, game-day script |

## Safety rules built in
- Agents never write. Only `svc-executor` runs write tools, and only with an approved approval ID of the right tier.
- Approvals never auto-approve. They escalate along a ladder (15/30/60 business minutes) to people.
- Every tool call and every outbound API call is recorded (`mi_tool_call`, `mi_api_call`) and shown in the Cockpit.
- All data is synthetic. No secrets are in the repo; `bootstrap` generates them into the ignored `.env`.
