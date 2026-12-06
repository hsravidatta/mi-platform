# 04 · Build Sequence and Installation

| | |
|---|---|
| Version | 0.9 · 6 December 2026 (§0 = as built: status of every build step, real Makefile targets and services) · 0.6 (single-host sizing; models; Entra + local auth; resilience; additions in section 4.1) |
| Purpose | Step-by-step instructions to **generate the code and the application**: host installation, repository scaffold, scripts, and build steps **B00–B22**, each with files to create, commands to run and a "done when" test |
| How to use with a coding agent | Load files `00`–`05` as context. Implement **one B-step per session or PR**. Don't start a step until the previous step's "done when" passes. Commit after each step with the step ID in the message (e.g. `B13: first end-to-end slice`). |

---

## 0. As built (v0.9)

### 0.1 Install and run (what the repository does today)
```bash
git clone --recurse-submodules https://github.com/hsravidatta/mi-platform && cd mi-platform
make install      # Docker + Compose on Ubuntu (idempotent)
make bootstrap    # fetches the LOB agent repos, creates .env with secrets and passwords (git-ignored)
make preflight    # ports, memory, disk, Docker
make up           # builds and starts everything; the one-shot bootstrap service creates the schema,
                  # seeds ServiceNow (emulator or PDI) and starts the pollers (they also self-heal)
make demo         # or the Start button in the Cockpit presenter bar (S3, S1, S1+S3)
```
Other targets: `help status reset break-sap chaos-worker logs down clean test users certs models native-up native-down`.
Without Docker: `scripts/dev_native.sh start|stop|status` (system Postgres/Redis, `nats-server`, `temporal` CLI).
After start-up, every integration, person, role, agent, workflow step, AI model and scale setting is configured in
**Admin** (file 12); `.env` only supplies first-run values and process sizes.

### 0.2 Services (docker-compose.yml)
| Group | Services |
|---|---|
| Platform | `postgres` (pgvector/pg16, max_connections 300), `redis`, `nats` (JetStream), `temporal` (dev server + UI :8233), `api` (FastAPI, `API_WORKERS` processes), `nginx` (TLS :443), `worker` ×2 (Temporal), `intake`, `bootstrap` (one-shot) |
| LOB agents (A2A, submodules) | `agent-erp` :8501, `agent-network` :8502, `agent-security` :8503, `agent-cloud` :8504 |
| Emulators (real vendor API paths) | `mock-servicenow` :8100 (profile `mock-itsm`, off with a PDI), `mock-opsramp` :8200, `mock-observability` :8700 (Dynatrace `/dynatrace`, AppDynamics `/appd`, Splunk `/splunk`), `mock-graph` :8600 (Microsoft Graph + sign-in), `mock-litellm` :8800 (OpenAI-compatible, with token usage) |
| Lab | `lab-sap` :8300, `lab-sfdc` :8400 (Salesforce + CPI), `lab-monitor` |

### 0.3 Build-step status
✅ done · ◐ done differently or in part · ○ not started

| Step | Status | As built |
|---|---|---|
| B00 scaffold · B01 install/preflight | ✅ | `scripts/install.sh`, `bootstrap.sh`, `preflight.sh`, Makefile |
| B02 platform core | ✅ ◐ | Postgres, Redis, NATS, Temporal, API, workers, intake, nginx; no Traefik/Keycloak/OpenBao/OPA/ContextForge |
| B03 ServiceNow PDI | ✅ | Emulator by default; PDI with Basic auth from Admin → Integrations → ServiceNow (test checks roles, time zone, modules, numbers) |
| B04 Teams and Copilot | ◐ | Teams through delegated Microsoft Graph (+ emulator), webhooks as fallback; Copilot Studio not started |
| B05 lab services · B06 lab monitoring | ◐ | SAP + Salesforce/CPI lab, monitor → OpsRamp; email/internet lab and Prometheus/Alertmanager not built |
| B07 knowledge · B08 synthetic data and memory | ◐ | Runbook, known error, PIR, service doc, landscape, on-call; seed + history; no pgvector memory |
| B09 shared libraries | ✅ | `mi/clients/*` (ServiceNow, OpsRamp, observability, Graph, LLM), events, db pool |
| B10 MCP servers and policies | ◐ | Governed tool API (`POST /tools/{tool}`, agent key, allow-list, ledger) instead of MCP + OPA |
| B11 API · B12 intake and ITSM sync · B13 first slice | ✅ | Plus ServiceNow MIM sweep, self-healing pollers |
| B14 investigation agents | ✅ ◐ | 4 A2A LOB agents + Runbook + **Context agent**; memory not built |
| B15 approvals · B16 executor | ✅ ◐ | Tiers and domains by role, escalation ladder, emergency change; executor calls lab APIs directly (no ansible-runner) |
| B17 comms and human control | ✅ | **Comms agent** cadence and owner approval; pause/resume; Mark resolved; ownership |
| B18 MI Cockpit | ✅ | Files 05, 14, 15 |
| B19 observability | ◐ | Integration health checks and alerts, API/tool/AI-usage ledgers; OTel/Grafana/Langfuse not built |
| B20 PIR, problem, long-running | ◐ | RCA report + problem; action tracking over weeks not built |
| B21 A2A and Copilot Studio | ◐ | A2A between Commander and LOB agents with agent registry; Copilot Studio not built |
| B22 evals, record/replay, chaos | ◐ | LLM modes rules/live/record/replay, `chaos-worker`, load test; eval harness not built |
| *New* B23 Admin and settings | ✅ | DB-backed settings, connection tests, health, aliases, users/roles/SSO, network, branding |
| *New* B24 Teams per MI | ✅ | War-room channel + scheduled meeting from ServiceNow, exec channel, outbox, transcripts |
| *New* B25 Context and Comms agents, agent registry, workflow editor | ✅ | File 14 |
| *New* B26 Scale, usability, AI usage | ✅ | File 15 |


## 1. Host prerequisites: **everything runs on one Linux host**

**Yes, the whole prototype can be hosted on a single Linux machine.** That covers:
- all platform services (Temporal, NATS, Redis, Postgres, Keycloak, OpenBao, OPA, ContextForge, Traefik)
- agents, Executor, API and MI Cockpit
- every emulator (OpsRamp, SAP, CPI, Salesforce, mail)
- the lab services and observability
- the **local models** (Laya, embeddings, reranker)

**Outside the host by nature:** ServiceNow PDI (ServiceNow cloud), Microsoft Teams / Entra ID / Copilot Studio (Microsoft cloud), the public Salesforce Trust API, and **your LiteLLM server**, unless you also run LiteLLM on this host, which works too.

| Profile | What runs | Minimum | Recommended |
|---|---|---|---|
| `core,lab` | Platform, agents, emulators, lab, Laya on CPU | 8 vCPU · 32 GB RAM · 120 GB SSD | 12 vCPU · 48 GB |
| `full` (+ obs, llmops, chaos) | Everything above + Grafana/Jaeger/Loki, Langfuse (ClickHouse), Toxiproxy, flagd | 16 vCPU · 64 GB RAM · 250 GB SSD | 16–24 vCPU · 96 GB |
| `full` + local open-weight LLM | Above + vLLM/Ollama serving gpt-oss-20b behind your LiteLLM | + NVIDIA GPU 24 GB VRAM | + GPU 48 GB |

**Single-host caveats (fine for a prototype; stated for transparency):**
- The host is a single point of failure. Back it up with nightly `pg_dump` + Temporal persistence + the Git repo, so you can rebuild in under an hour.
- Chaos experiments run inside the host.
- Production (2027) spreads the same components across managed services (file 09 §5).

### 1.1 Host software

| Item | Requirement |
|---|---|
| OS | Ubuntu 22.04 / 24.04 LTS (x86_64). WSL2 Ubuntu works for `core` + `lab` |
| Size | `core`+`lab`: 8 vCPU / 16 GB / 60 GB disk. `full`: 8 vCPU / 32 GB / 100 GB |
| Software (installed by `scripts/install.sh`) | Docker Engine + Compose v2, Git, Make, jq, Python 3.12 via **uv**, Node.js 22 + pnpm (corepack), `cloudflared`, `ansible-core` (inside the executor image; optional on the host) |
| Accounts | ServiceNow developer account (PDI); Teams with permission to create teams/channels; **your LiteLLM server URL and keys** |
| Network | Outbound HTTPS to your PDI, your LiteLLM server, container registries, PyPI/npm, Cloudflare (tunnel) |

---

## 2. Repository layout (authoritative)

```
mi-prototype/
├─ README.md                       # quick start → points to docs/
├─ Makefile
├─ .env.example
├─ docker-compose.yml              # profiles: core | lab | obs | llmops | full
├─ docs/                           # 00–11 blueprint files (this set)
├─ models/                         # git submodules → Hugging Face repos (LFS), pinned in models.lock.yaml (file 10 §2.5)
├─ scripts/
│  ├─ install.sh                   # host prerequisites (idempotent)
│  ├─ preflight.sh                 # checks versions, ports, env, connectivity (PDI, LiteLLM)
│  ├─ bootstrap.sh                 # first-run: secrets → OpenBao, Keycloak realm, NATS streams, DB schemas
│  ├─ pdi_check.py                 # verifies PDI reachability, MIM plugin, roles, scoped tables
│  ├─ teams_test.py                # posts a test Adaptive Card to the Workflows URL
│  └─ demo.sh                      # reset → seed check → start scenario → open tabs
├─ infra/
│  ├─ traefik/  keycloak/realm-mi.json  openbao/policies/  nats/streams.json
│  ├─ opa/policies/*.rego  opa/data/roles.json
│  ├─ contextforge/servers.yaml    # registration of M1–M6, virtual servers per agent role
│  ├─ postgres/init/*.sql          # schemas: mim, memory, knowledge, analytics, opsramp, mail, temporal
│  └─ otel/  prometheus/  grafana/provisioning/  loki/
├─ libs/py/mi_common/              # shared: event envelope, settings, telemetry, llm_client, adapters, auth
├─ services/
│  ├─ api/                         # FastAPI BFF (REST, SSE, triggers, approvals, teams ingress, itsm webhook)
│  ├─ intake_router/               # NATS consumers → Temporal signal-with-start
│  ├─ worker/
│  │  ├─ workflows/                # major_incident.py, itsm_sync.py, alert_correlation.py, lob_investigation.py,
│  │  │                            # approval.py, comms_cadence.py, sla_watch.py, pir.py, action_tracking.py,
│  │  │                            # memory_consolidation.py, pdi_keepalive.py
│  │  ├─ activities/               # itsm.py, alerts.py, mail.py, teams.py, agents.py, memory.py, revalidate.py
│  │  ├─ graphs/                   # triage.py, commander.py, lob_agent.py, runbook_agent.py, comms.py, pir.py, chat.py
│  │  ├─ profiles/                 # erp.yaml, security.yaml, network.yaml, cloud.yaml (prompts, tool allow-lists)
│  │  └─ main.py                   # worker entrypoint (task queues: mi-orchestration, mi-agents)
│  ├─ executor/                    # deterministic runbook executor (ansible-runner)
│  ├─ a2a/                         # mi-a2a server (a2a-sdk)
│  ├─ mock_opsramp/                # OpsRamp v2 API emulator (token, alerts/search, create alert)
│  ├─ am_bridge/                   # Alertmanager webhook → OpsRamp create-alert API
│  ├─ mock_mail/                   # mailbox API + .eml drop watcher
│  ├─ mock_servicenow/             # Table API emulator (fallback)
│  ├─ mcp/{servicenow_mcp,opsramp_mcp,mail_mcp,teams_mcp,knowledge_mcp,remediation_mcp}/
│  └─ cockpit/                     # Next.js MI Cockpit
├─ lab/
│  ├─ email/{mail_relay,ops}/  internet/{coredns/{Corefile.good,Corefile.bad},upstream,sim,netops}/
│  ├─ erp/{app,db/init.sql,batch,ops}/  traffic/  monitoring/{prometheus.yml,rules/,alertmanager.yml,blackbox.yml}
│  └─ labctl/                      # CLI
├─ knowledge/                      # Markdown knowledge repo + automation/ (file 03, section 7)
├─ synth/                          # generators, templates/, fixtures/ (committed), scenarios/S1.yaml S2.yaml S3.yaml
├─ servicenow/update_sets/x_mim_ai.xml  servicenow/README.md
├─ evals/                          # datasets, scorers, run_evals.py
├─ recordings/                     # LLM cassettes (record/replay)
└─ tests/                          # unit, contract (MCP), integration (compose), e2e (scenario)
```

**Coding conventions:**
- **Python:** 3.12, `uv` workspaces, `ruff` + `mypy --strict` on `libs/` and `services/`, `pytest`.
  - Libraries: `pydantic` v2, `fastapi`, `temporalio`, `langgraph`, `langchain-openai`, `langgraph-checkpoint-redis`, `langgraph-checkpoint-postgres`, `fastmcp`, `nats-py`, `structlog`, `opentelemetry-*`, `httpx`, `presidio-analyzer`, `ansible-runner`, `a2a-sdk`.
- **TypeScript:** Next.js (App Router), Tailwind, shadcn/ui, React Query, React Flow, Recharts, `eslint` + `vitest`.
- **Everything configurable through env:** no hard-coded URLs; secrets read through `mi_common.secrets` (OpenBao, falling back to env in `core` dev mode).
- **Every service** exposes `/health` and `/metrics` and emits OTel traces.

---

## 3. Installation scripts

### 3.1 `scripts/install.sh` (idempotent, Ubuntu)
```bash
#!/usr/bin/env bash
set -euo pipefail
log(){ printf "\033[1;34m[install]\033[0m %s\n" "$*"; }
need(){ command -v "$1" >/dev/null 2>&1; }

log "Base packages"
sudo apt-get update -y
sudo apt-get install -y ca-certificates curl gnupg git git-lfs make jq unzip
git lfs install

if ! need docker; then
  log "Docker Engine + Compose v2"
  sudo install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
    | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
  sudo apt-get update -y
  sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  sudo usermod -aG docker "$USER" || true
fi

if ! need uv; then
  log "uv (Python toolchain)"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi
uv python install 3.12

if ! need node; then
  log "Node.js 22 + pnpm"
  curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
  sudo apt-get install -y nodejs
fi
sudo corepack enable && corepack prepare pnpm@latest --activate

if ! need cloudflared; then
  log "cloudflared"
  curl -fsSL -o /tmp/cloudflared.deb https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb
  sudo dpkg -i /tmp/cloudflared.deb
fi

log "Model weights (pinned, see docs/10)"
bash scripts/models_pull.sh

log "Python workspace deps"
uv sync --all-packages
log "Cockpit deps"
(cd services/cockpit && pnpm install)

[ -f .env ] || { cp .env.example .env; log "Created .env — fill in PDI, LiteLLM and Teams values"; }
log "Done. Log out/in once if Docker group was just added. Next: make preflight"
```

### 3.2 `scripts/preflight.sh` (must pass before `make up`)
Checks (prints PASS/FAIL per line, exits non-zero on any FAIL):
1. Docker ≥ 24, Compose v2, free RAM ≥ 14 GB (`core`+`lab`), free disk ≥ 40 GB.
2. Ports free: 80, 443, 3000, 4444, 5432, 6379, 7233, 8080, 8222, 9090, 3001 (Grafana), 8025 (Mailpit UI).
3. `.env` has no empty required keys (list in 3.4).
4. `curl $LITELLM_BASE_URL/v1/models -H "Authorization: Bearer $LITELLM_KEY_COMMANDER"` lists `mi-reasoning`, `mi-fast`, `mi-embed`.
5. `uv run scripts/pdi_check.py`: PDI reachable, `com.snc.incident.mim` active, user `svc.mim.agent` roles OK, `x_mim_ai_*` tables exist (warns only if `ITSM_ADAPTER=mock`).
6. `uv run scripts/teams_test.py --dry-run`: Workflows URL format valid (live post with `--send`).

### 3.3 `scripts/bootstrap.sh` (first run after `make up PROFILE=core`)
1. Wait for health: Postgres, Redis, NATS, Temporal, Keycloak, OpenBao, ContextForge, OPA.
2. **OpenBao:** enable KV v2 at `mi/`; write PDI, Teams, LiteLLM keys and lab ops tokens from `.env`; create policies `worker`, `executor`, `api`.
3. **Keycloak:** import `infra/keycloak/realm-mi.json`.
   - realm `mi`; roles `elt_viewer`, `mim_manager`, `lob_engineer`, `secops_lead`
   - demo users matching the personas (file 03, section 6.2)
   - confidential clients `agent-commander`, `agent-erp`, `agent-sec`, `agent-net`, `agent-cloud`, `agent-runbook`, `agent-comms`, `agent-scribe`, `agent-chat`, `svc-executor`, `mi-cockpit`
4. **NATS:** create streams from `infra/nats/streams.json` (`ALERTS`, `MAIL`, `CHAT`, `ITSM`, `LAB`; file storage; 7-day retention).
5. **Postgres:** apply `infra/postgres/init/*.sql`; enable `vector`; LangGraph store/checkpoint setup (`store.setup()`).
6. **Temporal:** create namespace `mi` (retention 30 days).
7. **ContextForge:** register M1–M6 from `infra/contextforge/servers.yaml`; create a virtual server per agent role with its tool allow-list; wire OPA as the authorisation plugin or pre-call hook.
8. Print URLs: MI Cockpit, Temporal UI, Grafana, ContextForge admin, Mailpit, Keycloak.

### 3.4 `.env.example`
```dotenv
# --- mode switches
ITSM_ADAPTER=pdi                 # pdi | mock
TEAMS_MODE=both                  # live | simulated | both
LLM_MODE=live                    # live | record | replay
DEMO_SPEED=30
COMPOSE_PROFILES=core,lab

# --- auth (file 05 §2)
AUTH_ENTRA_ENABLED=false            # true once the Entra app registration exists
ENTRA_TENANT_ID=
ENTRA_CLIENT_ID=
ENTRA_CLIENT_SECRET=

# --- local models (file 10)
DECIDE_URL=http://mi-decide:8099
DECIDE_MODE=live                    # live | record | replay | shadow
EMBED_URL=http://mi-embed:8097
RERANK_URL=http://mi-rerank:8098

# --- your existing LiteLLM server (OpenAI-compatible); no LiteLLM container is deployed
LITELLM_BASE_URL=https://litellm.yourcompany.example
LITELLM_MODEL_REASONING=mi-reasoning
LITELLM_MODEL_FAST=mi-fast
LITELLM_MODEL_DEEP=mi-deep
LITELLM_MODEL_EMBED=mi-embed     # or EMBED_LOCAL=true to use sentence-transformers
LITELLM_KEY_COMMANDER=
LITELLM_KEY_LOB=
LITELLM_KEY_RUNBOOK=
LITELLM_KEY_COMMS=
LITELLM_KEY_SCRIBE=
LITELLM_KEY_CHAT=

# --- ServiceNow PDI
SNOW_INSTANCE_URL=https://devXXXXXX.service-now.com
SNOW_USER=svc.mim.agent
SNOW_PASSWORD=
SNOW_POLL_SECONDS=10

# --- Teams (no admin)
TEAMS_WORKFLOW_URL_WARROOM=
TEAMS_WORKFLOW_URL_EXEC=
TEAMS_OUTGOING_HMAC=
PUBLIC_BASE_URL=https://<your-tunnel-host>   # cloudflared URL for Teams/PDI/A2A callbacks

# --- A2A (optional Copilot Studio)
A2A_API_KEY=

# --- lab ops tokens (generated by bootstrap if empty)
LAB_EMAIL_OPS_TOKEN=
LAB_NET_OPS_TOKEN=
LAB_ERP_OPS_TOKEN=
```

### 3.5 `Makefile` targets
| Target | Does |
|---|---|
| `make install` | `scripts/install.sh` |
| `make preflight` | `scripts/preflight.sh` |
| `make up PROFILE=core,lab` / `make down` | `docker compose --profile … up -d --build` / down |
| `make models` | `scripts/models_pull.sh` (git submodules + LFS at pinned commits, checksum verify) |
| `make bootstrap` | `scripts/bootstrap.sh` |
| `make tunnel` | `cloudflared tunnel --url http://localhost:80` (prints the URL to put in `PUBLIC_BASE_URL`) |
| `make seed` | `synth seed --target $ITSM_ADAPTER` + `seed-analytics` + `memory-bootstrap` |
| `make kb` | `synth kb lint index publish` |
| `make test` / `make test-e2e` | unit + contract / scenario end-to-end against the running stack |
| `make demo SCENARIO=S3` | `synth scenario run S3 --speed $DEMO_SPEED` |
| `make demo-reset` | `synth reset --keep-history` + `labctl reset` |
| `make record` / `make replay` | Set `LLM_MODE` and restart workers |
| `make eval` | `evals/run_evals.py` (blocks on regression) |
| `make chaos-worker` | `docker kill mi-worker-1`; Compose restarts it |
| `make logs SVC=worker` | tail logs |

### 3.6 Compose services by profile
| Profile | Services |
|---|---|
| `core` | `traefik`, `postgres` (pgvector/pg16), `redis` (redis:8), `nats` (JetStream), `temporal`, `temporal-ui`, `keycloak`, `openbao`, `opa`, `contextforge`, `api`, `intake-router`, `worker` ×2, `executor`, `mock-opsramp`, `am-bridge`, `mi-decide` (Laya), `mi-embed`, `mi-rerank`, `flagd`, `mock-mail`, `mock-servicenow`, `mcp-servicenow`, `mcp-opsramp`, `mcp-mail`, `mcp-teams`, `mcp-knowledge`, `mcp-remediation`, `cockpit` |
| `lab` | `lab-mail-relay`, `lab-mailpit`, `lab-dns`, `lab-upstream-dns`, `lab-internet-sim`, `lab-proxy`, `lab-netops`, `lab-sap-s4`, `lab-sap-db`, `lab-sap-batch`, `lab-sap-basis`, `lab-salesforce`, `lab-cpi`, `lab-traffic`, `lab-blackbox`, `lab-pg-exporter`, `lab-alertmanager`, `lab-promtail`, `prometheus`, `loki` |
| `obs` | `otel-collector`, `grafana`, `jaeger` (Prometheus and Loki already come with `lab`) |
| `llmops` | `langfuse` (+ its dependencies) |
| `teams` | `cloudflared` (named tunnel, if you prefer it in Compose) |
| `chaos` | `toxiproxy` (in front of LiteLLM, PDI, Teams, emulators), chaos runner |

---

## 4. Build steps

Each step lists **Goal · Create · Commands · Done when**. Steps marked 🔶 contain manual actions in external systems.

### B00 — Repository scaffold
- **Goal:** empty but runnable mono-repo with tooling.
- **Create:** the tree in section 2; `pyproject.toml` (uv workspace with members `libs/py/*`, `services/*`, `synth`, `lab/*`); `ruff.toml`; `services/cockpit` via `pnpm create next-app`; GitHub Actions or a local `make test`; `.gitignore` (`.env`, `recordings/*.local`).
- **Done when:** `uv sync` and `pnpm -C services/cockpit build` succeed; `make test` runs (0 tests).

### B01 — Host installation and preflight
- **Create:** `scripts/install.sh`, `scripts/preflight.sh`, `.env.example`, `Makefile` (section 3).
- **Commands:** `make install && make preflight`
- **Done when:** preflight is all PASS except PDI/Teams items (allowed to WARN until B03/B04).

### B02 — Platform core
- **Create:** `docker-compose.yml` (`core` without app services yet); `infra/*` configs; `scripts/bootstrap.sh`; `infra/postgres/init/*.sql`; `infra/opa/policies/tools.rego` (file 01, section 9.3) + `roles.json`; `infra/keycloak/realm-mi.json`.
- **Commands:** `make up PROFILE=core && make bootstrap`
- **Done when:** Temporal UI at `:8080` shows namespace `mi`; Keycloak login works for `priya.nair`; `nats stream ls` shows 5 streams; OPA `opa eval` unit tests pass (`infra/opa/policies/*_test.rego`); ContextForge admin UI reachable.

### B03 🔶 — ServiceNow PDI
- **Manual:** request a PDI; activate `com.snc.incident.mim`; create user `svc.mim.agent` (web-service only; roles `itil` + MIM manager role); create persona users `priya.nair` (MIM manager) etc. for the Workbench demo.
- **Create:** scoped app `x_mim_ai` (tables `x_mim_ai_action`, `x_mim_ai_comms`; field `u_ai_assisted`, `u_external_id` on incident, change_request and problem), exported to `servicenow/update_sets/x_mim_ai.xml`; `servicenow/README.md` with the exact clicks; `scripts/pdi_check.py`.
- **Done when:** `uv run scripts/pdi_check.py` is all PASS; the update set is committed to Git (so a reclaimed PDI is rebuilt in < 30 min).

### B04 🔶 — Teams and Copilot checks (week 1)
- **Manual:** create team *IT Major Incidents (Demo)* and standard channels `#mi-war-room`, `#mi-exec-updates`; create the Workflows webhook flows; create outgoing webhook `MIM-Agent` (callback `PUBLIC_BASE_URL/teams/outgoing`). Copilot Studio: check you can open it, create an agent and add an A2A connection; record the result in `docs/decisions.md`.
- **Create:** `scripts/teams_test.py` (posts the Adaptive Card from file 01, Appendix A).
- **Done when:** a test card appears in `#mi-war-room`; `@MIM-Agent ping` reaches a temporary echo endpoint (`make tunnel` + `api` stub); the Copilot Studio feasibility is recorded (go / no-go for B21).

### B05 — Lab services
- **Create:** `lab/email/*`, `lab/internet/*`, `lab/sap/*`, `lab/salesforce/*`, `lab/cpi/*`, `lab/traffic`, `lab/labctl` per file 03, sections 1–3 (ops APIs with bearer tokens, label `mi.lab=true`, tmpfs 64 MB for the relay spool, `max_connections=40`, 20 dialog WPs; Salesforce/CPI emulators per file 06 §3.3–3.5).
- **Commands:** `make up PROFILE=core,lab`; `labctl status`
- **Done when:**
  - `labctl status` is all green; Mailpit shows delivered traffic mail; proxy browsing succeeds; orders are created at ~5/s.
  - For each area, `labctl break X` produces the symptoms in file 03, section 4 within 60 s, and `labctl fix X` restores health.
  - Automated test: `tests/integration/test_lab_faults.py`.

### B06 — Lab monitoring → OpsRamp-format alerts
- **Create:** `lab/monitoring/*` (Prometheus scrape config, blackbox modules, **rules** for every alert named in file 03, section 4, with labels and annotations), `services/mock_opsramp` + `services/am_bridge` + `OpsRampPollWorkflow` (see section 4.1, B06); promtail → Loki.
- **Done when:** `labctl break sap --mode billing-job-lock` → within 90 s, `SapSalesOrderApiErrorRateHigh` and `SapDialogWorkProcessesExhausted` appear on NATS `ALERTS` in OpsRamp format; `labctl fix sap` → `currentState: OK` events follow.

### B07 — Knowledge repository
- **Create:** `knowledge/` tree (file 03, section 7.2) using sections 7.4 and 7.5 as exemplars; `synth/kb/{generate,lint,index,publish}.py`; Ansible playbooks in `knowledge/automation/` for every `automation:` referenced.
- **Commands:** `uv run synth kb generate` (review and edit, then commit) → `make kb`
- **Done when:** `kb lint` passes (front-matter valid, every `action` exists in the ops catalogue, every `automation` file exists, every `related` ID resolves); `knowledge.chunks` populated; PDI `kb_knowledge` shows the runbooks; query test: *"sales orders failing, dialog work processes busy"* returns RB-SAP-002 in the top 3.

### B08 — Synthetic ITSM data, analytics and memory
- **Create:** `synth/seed.py` (fixtures for groups, users, on-call, CMDB per file 03, section 6.1, history per 6.3); `synth/scenarios/S1–S3.yaml`; `synth/memory_bootstrap.py`; `services/mock_servicenow` (Table API emulator using the same fixtures).
- **Commands:** `make seed`
- **Done when:** PDI shows the services, CIs and relationships (CI names match lab alert labels); `INC0009120` and `PRB0040012` exist with the overdue action; `analytics` has 24 months; `memory` has episodic, semantic, procedural and stakeholder entries; re-running `make seed` creates no duplicates.

### B09 — Shared libraries
- **Create:** `libs/py/mi_common`:
  - `events.py` (envelope, file 01, section 9)
  - `settings.py`
  - `secrets.py` (OpenBao)
  - `telemetry.py` (OTel + structlog)
  - `llm_client.py`: `ChatOpenAI(base_url=LITELLM_BASE_URL, api_key=per-agent key, model=alias)` with **record/replay** cassettes keyed by `sha256(alias + messages + tools)`
  - `auth.py`: Keycloak client-credentials token cache
  - `redis_memory.py`: working memory helpers + `AsyncRedisSaver` factory
  - `pg_store.py`: `AsyncPostgresStore` with pgvector index
- **Done when:** unit tests pass; `llm_client` round-trips one call to your LiteLLM server in `live`, writes a cassette in `record` and replays it with the network disabled in `replay`.

### B10 — MCP servers, gateway registration and policies
- **Create:** `services/mcp/*` (tools per file 01, section 3, with `tier` annotations); `servicenow_mcp` supports `ITSM_ADAPTER=pdi|mock`; `remediation_mcp` maps `run_diagnostic` → read ops endpoints and `execute_runbook` → executor API; `infra/contextforge/servers.yaml`; OPA data for roles → tools.
- **Done when:** contract tests (`tests/contract/test_mcp_*.py`) pass against PDI **and** mock; `agent-erp` calling `execute_runbook` gets an **OPA deny**; `agent-runbook` calling `run_diagnostic sap.wp.status` succeeds and appears in the gateway audit log.

### B11 — API service
- **Create:** `services/api`:
  - `/api/triggers/{alert,email,scenario}`
  - `/api/incidents/{inc}/state|command`
  - `/api/approvals/{id}/decision` (signed single-use tokens for deep links; GET doesn't apply decisions)
  - `/stream/incidents/{inc}` (SSE via Redis pub/sub)
  - `/teams/outgoing` (HMAC, file 01, Appendix B)
  - `/itsm/webhook` (optional PDI push)
  - Keycloak OIDC for MI Cockpit routes
- **Done when:** OpenAPI docs render; HMAC test vectors pass; SSE delivers a test event in < 1 s.

### B12 — Intake and ITSM sync
- **Create:** `services/intake_router` (NATS durable consumers → Redis dedup → Temporal signal-with-start); `workflows/itsm_sync.py` (poll with watermark in workflow state, continue-as-new hourly); `workflows/alert_correlation.py` (Path B, file 02).
- **Done when:** creating a P1 in the PDI produces `itsm.incident.p1_created` on NATS within 15 s and starts `mi-{INC}` in Temporal; a lab fault produces a P1 incident in the PDI automatically (Path B).

### B13 — First end-to-end slice (Path A, steps A1–A11)
- **Create:** `workflows/major_incident.py` (states DETECTED → DECLARED; signals and queries per file 01, section 10); `workflows/approval.py` (file 01, Appendix C); `graphs/triage.py`; `activities/teams.py` (Workflows poster); a minimal MI Cockpit timeline page.
- **Done when:** the **minimum slice in file 02, section 5** works: P1 in PDI → triage summary in the MI Cockpit and Teams in ≤ 60 s → "Proposed" in the MIM Workbench → accept there → MI Cockpit shows DECLARED. Recorded as `tests/e2e/test_path_a_declare.py`.

### B14 — Investigation agents and memory
- **Create:** `graphs/lob_agent.py` + `profiles/*.yaml`; `graphs/runbook_agent.py` (reads runbook front-matter, runs diagnostics, interprets with the `interpret` hints); `graphs/commander.py`; `workflows/lob_investigation.py`; Redis working memory and checkpoints; Postgres store recall with provenance chips.
- **Done when:** for each scenario, the root-cause hypothesis matches `ground_truth.root_cause_ci` with confidence ≥ 0.7, the red herring is marked ruled out, and S3 shows a "Memory used" reference to `INC0009120` / KE-SAP-0021.

### B15 — Approvals end to end
- **Create:** approval cards (Teams), MI Cockpit approval deep-link page, PDI `x_mim_ai_action` sync both ways, escalation ladder (demo-time), `@MIM-Agent approve|reject`.
- **Done when:** the same approval can be decided from any of the three surfaces and the others update within 2 s (Cockpit/Teams) or 12 s (PDI); an unanswered Tier 3 escalates through the ladder and **never** auto-approves.

### B16 — Executor, runbooks and emergency change
- **Create:** `services/executor`: receives `execute_runbook`, checks OPA against the approval record (tool + params hash + expiry), runs `revalidate`, raises an emergency CHG for Tier 3 through `servicenow-mcp`, runs the playbook with `ansible-runner` (env tokens from OpenBao), streams stdout events to NATS `LAB`, runs `verify` checks (PromQL), returns the result.
- **Done when:** each scenario's runbook chain restores lab health and the verify checks pass; rejecting R2 makes the Commander propose the alternative; a forged call without approval is denied and logged.

### B17 — Comms and human control
- **Create:** `graphs/comms.py` (templates from COMMS-001, factuality guard, need-to-know rule, Presidio scrub); `workflows/comms_cadence.py`; mock mail send + optional Power Automate send; overrides `pause|resume|takeover|handback`.
- **Done when:** P1 cadence posts on schedule (demo-time); the exec update needs approval; the CFO email in S3 gets a drafted reply with an ETA *range* and evidence; `takeover` switches the Commander to scribe mode within one event.

### B18 — MI Cockpit
- **Create:** all screens in `05_MI_Cockpit_Spec.md`, in its build order.
- **Done when:** the UI acceptance criteria UI-01 … UI-10 in file 05 pass; projector test done.

### B19 — Observability
- **Create:** OTel instrumentation (FastAPI, httpx, Temporal interceptors, LangGraph callbacks, NATS headers); Grafana dashboards *MI overview*, *Agents & LLM*, *Lab health*, *Platform*; Langfuse callback handler (if `llmops`).
- **Done when:** one Jaeger trace spans API → Temporal → graph → MCP → PDI for a single finding; dashboards show live data during a scenario.

### B20 — PIR, problem, long-running jobs, memory governance
- **Create:** `workflows/pir.py`, `action_tracking.py`, `sla_watch.py`, `memory_consolidation.py` (cron), `pdi_keepalive.py` (cron); `graphs/pir.py` (PIR in the PIR-* doc format, problem record, memory proposals); MI Cockpit Memory review queue.
- **Done when:** after S3 resolves, a PIR draft and a PDI problem record exist; action items show in `/jobs` with next-reminder timers; approving a memory proposal makes it retrievable in the next run.

### B21 — A2A and Copilot Studio (optional; only if B04 = go)
- **Create:** `services/a2a` (agent card + skills, file 01, section 4.2; API-key auth; maps to Temporal queries and signals); route through Traefik on `PUBLIC_BASE_URL/a2a`.
- **Manual 🔶:** in Copilot Studio, create the "MI Assistant" agent → Add an agent → Connect to an external agent → Agent2Agent → endpoint + key; test in the test pane; publish to Teams for yourself or named users.
- **Done when:** asking the MI Assistant in Teams "status of the ERP outage" returns the live Commander summary; an approval via A2A follows the same OPA path.

### B22 — Evals, record/replay, chaos and demo hardening
- **Create:** `evals/` (datasets from scenario `ground_truth` + 20 historical MIs; scorers: root-cause accuracy, time-to-hypothesis, wrong-action proposals, comms factuality, policy violations executed = 0); `scripts/demo.sh`; MI Cockpit Demo Panel wiring for `labctl` and chaos.
- **Commands:** `make eval`; `LLM_MODE=record make demo SCENARIO=S3`; `make demo-reset`; `LLM_MODE=replay make demo SCENARIO=S3`
- **Done when:** evals green; all three scenarios run clean **three times in a row** in replay mode; the chaos drills (worker kill, NATS consumer restart, PDI → mock failover) pass; a backup screen recording exists.

---

### 4.1 v0.4 additions to the build steps
| Step | Add |
|---|---|
| B05 | `lab-sap-s4` (OData `API_SALES_ORDER_SRV` + CSRF), `lab-sap-db`, `lab-sap-batch` (`ZBILL_MONTHEND`), `lab-sap-basis` (`/basis/sm50`, `/sm12`, `/sm37`, `/st22`, `/db/blocking`), `lab-salesforce` (`/services/oauth2/token`, `/services/data/v64.0/query`, `/sobjects/Order`, `/limits`), `lab-cpi` (iFlow `SFDC_Order_to_S4`, `/api/v1/MessageProcessingLogs`). Done when: `labctl break sap --mode billing-job-lock` makes SAP OData return 503, CPI messages fail and the Salesforce backlog grow |
| B06 | **`mock-opsramp`**: `POST /tenancy/auth/oauth/token`, `GET /api/v2/tenants/{t}/alerts/search` (queryString subset: `states`, `startDate`, `endDate`, `resources`), `GET /alerts/{id}`, `POST /api/v2/tenants/{t}/alert`; `am-bridge` (Alertmanager → create-alert API); **`OpsRampPollWorkflow`**. Done when: alerts reach NATS only through the `alerts/search` pull, with no duplicates across a worker restart |
| B08 | Seed SAP/Salesforce/CPI CIs, groups (`ERP-SAP-Basis`, `ERP-SAP-SD`, `CRM-Salesforce`, `Integration-Ops`), and the S3 P2 template |
| B10 | MCP tools for SAP (`sap_*`), Salesforce (`sfdc_*`, incl. the real Trust API), CPI (`cpi_*`), Graph-shaped mail; an **API activity log** event for every connector call |
| B12 | `ITSMSyncWorkflow` with `priorityIN1,2` + paging; **`IncidentCoordinatorWorkflow`**, **`IncidentWatchWorkflow`**; task queues `mi-agents-p1/p2`; Redis token buckets (file 07, Part A). Done when: `tests/e2e/test_multi_incident.py` passes |
| B02 | Keycloak realm with **Entra ID identity provider** (OIDC, alias `entra`, behind `AUTH_ENTRA_ENABLED`) + local accounts (password policy, TOTP for `mim_manager`, brute-force detection, break-glass user in OpenBao). Done when: both sign-in paths issue tokens with identical role claims |
| B09a | **Models:** `models/models.lock.yaml`, `scripts/models_pull.sh`, `scripts/models_verify.py`; containers `mi-decide` (Laya, `laya[serve]` + wrapper `/decide/{id}`), `mi-embed`, `mi-rerank`; `decision_client` (live/record/replay/shadow). Done when: `make models` is reproducible from a clean clone, checksums verify, and D1–D9 answer through `mi-decide` |
| B09b | **Laya fine-tune and calibration** (file 10 §2.6): `synth/decisions/` dataset ≥ 2,000 examples per decision, fine-tune → `mi-laya-ft`, temperature calibration, thresholds. Done when: per decision, held-out accuracy and ECE meet targets and shadow agreement with `mi-reasoning` ≥ 95% at the chosen threshold |
| B19a | **Resilience** (file 11): `mi_common/resilience` (breakers, adaptive limiter, retry budget, criticality shedding), outbox, OpenFeature + flagd kill switches, `PlatformWatchdogWorkflow` + host cron heartbeat, reduced-intelligence mode. Done when: chaos experiments CX1–CX10 pass |
| B17 | **Summary agent** (`graphs/summary.py`, `mim.summary` versioned table, refresh hooks in `MajorIncidentWorkflow`, PDI attachment via Attachment API, Teams `@MIM-Agent summary`, A2A `incident_summary` backed by it); Comms agent reads only the latest summary facts. Done when: summary v1 appears ≤ 30 s after DECLARED; every stage change creates a new version with a diff; every statement links to event IDs (`tests/unit/test_summary_grounding.py`) |
| B20 | **RCA agent** (`graphs/rca.py`, `workflows/rca.py` with preliminary/final due timers and review reminders, MI Cockpit RCA workbench, PDI `problem` + `problem_task` writes after approval). Done when: for S1–S3, the eval scorer finds the trigger, root cause and ≥ 3 of the 4 contributing factors in ground truth, and the CAPA covers `expected_capa`; nothing is written to the PDI before Problem Manager approval |
| B18 | MI Cockpit portfolio (P1/P2, MI/watch/child), approvals sorted by priority and SLA risk, `/integrations` API activity log |
| B21 | Replaced by file 07, Part B (API-key A2A, step-up approval code, tunnels, `sap-basis-agent`, Copilot Studio steps) |

## 5. Test pyramid
| Level | What | Where |
|---|---|---|
| Unit | Pydantic models, mappers, OPA policies (`opa test`), graph nodes with stubbed LLM | `tests/unit`, `infra/opa/policies/*_test.rego` |
| Contract | Each MCP tool against PDI and mock: same request → same response shape | `tests/contract` |
| Integration | Compose up `core,lab`; lab fault → alert → NATS; approvals across surfaces | `tests/integration` |
| End-to-end | Scenario S1–S3 with `LLM_MODE=replay`; assertions on ground truth and timings | `tests/e2e` |
| Evals | Quality scoring with `LLM_MODE=live` | `evals/` |

## 6. Demo-day run sequence
```bash
make preflight                         # all PASS
make up PROFILE=core,lab,obs
make tunnel                            # confirm PUBLIC_BASE_URL unchanged (named tunnel recommended)
make demo-reset
LLM_MODE=replay make replay
./scripts/demo.sh S3                   # opens MI Cockpit, MIM Workbench, Teams, Grafana, Temporal UI tabs
```
