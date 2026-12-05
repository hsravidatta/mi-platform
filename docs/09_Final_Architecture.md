# 09 · Final Architecture

| | |
|---|---|
| Version | 0.7 · December 2026 (§0 = as built; §1–§5 = target) |
| Companion | The **MI Final Architecture** diagram page (published artifact; HTML source `MI_Final_Architecture.html`) |
| Read with | All files 00–08; this file is the one-page consolidated view |

## 0. As built (v0.7)

```
 OpsRamp emulator ──alerts/search──┐                          ┌── mi-agent-erp ┐
 ServiceNow (emulator│PDI) ─Table API┤  pollers (Temporal)       ├── -network     │ A2A JSON-RPC
                                   ├─► NATS JetStream ─► intake ─┤   -security    │ X-API-Key
 SAP / Salesforce / CPI lab ──metrics → monitor → OpsRamp        └── -cloud ──────┘   │
                                   │                                        governed tool API
                                   ▼                                        (X-Agent-Key, allow-list, audit)
            Temporal: MajorIncidentWorkflow (one per MI) · ApprovalWorkflow (escalation ladder)
                 │ activities: triage · propose/declare · open war room · investigate (A2A) ·
                 │ runbook diagnostics · merge · emergency change · execute (approved only) ·
                 │ verify · resolve · summary vN · RCA report + problem
                 ▼
   Postgres (event log, MIs, approvals, summaries, war room, reports, ledgers) · Redis (live fan-out)
                 │
   MI API (FastAPI) ── SSE ──► MI Cockpit (dashboard · MI workspaces · war room · landscape · agents · history)
        │  ▲                    ▲ nginx TLS :443
        │  └─ Teams outgoing webhook (@MI, HMAC)   Entra ID (OIDC + PKCE) / local sign-in → config/access.yaml roles
        └──► Teams Workflows webhooks (cards: declared, war room, exec summary, RCA)
```

| Agent | As built in | Writes | Human gate |
|---|---|---|---|
| MI Commander | `mi/agents/commander.py` + workflow | proposal, declaration, war room, work notes | declaration (MIM manager / LOB lead) |
| Runbook agent | `mi/agents/runbook.py` | diagnostics, proposed steps | — (read-only) |
| ERP, Network, Security, Cloud | `mi-agent-*` repos (A2A) | findings | — (read-only) |
| Summary agent | `mi/agents/summary.py` | summary vN, exec card, work note | — |
| War-room Scribe | `mi/agents/scribe.py` | tags, `@mi` answers | — |
| RCA agent | `mi/agents/rca.py` | RCA report, ServiceNow problem | problem owner review |
| Executor | `execute_step` activity | remediation actions | approved approval of the right tier and domain |

## 1. Layers (top to bottom)
| # | Layer | Components | Purpose |
|---|---|---|---|
| L1 | **Enterprise systems** (real vendor API paths) | ServiceNow PDI *(real)*, OpsRamp API, SAP S/4HANA + Basis, SAP Integration Suite, Salesforce *(emulated with real paths; Trust status API is real)*, Outlook/Graph mail *(emulated)*, Microsoft Teams *(real)*, Copilot Studio *(optional A2A client)* | Systems of record, signals and collaboration |
| L2 | **Edge and intake** | MI Cockpit (Next.js, SSE, Keycloak OIDC), Traefik + MI API (REST, SSE, webhooks, HMAC), `mi-a2a` (A2A agent card, JSON-RPC, API key), API pollers (ITSM, OpsRamp, Mail, CPI; watermarks), intake-router (dedup, signal-with-start), **NATS JetStream** (ALERTS, ITSM, MAIL, CHAT, LAB) | Everything enters by API pull or push; nothing from files |
| L3 | **Durable orchestration: Temporal OSS** | Incident Coordinator, MajorIncident (one per MI), IncidentWatch (P2), Approval (SLA ladder), CommsCadence, SLAWatch, **RCAWorkflow**, PIR → ActionTracking, MemoryConsolidation, ITSMSync/Pollers, PDI keep-alive | Time, state, approvals, retries and crash survival; multiple concurrent P1/P2 |
| L4 | **Agents: LangGraph workers** (task queues `mi-agents-p1` / `p2`) | MIM Commander (SPOC), ERP (SAP · Salesforce · CPI), Security, Network, Cloud, Runbook, **Summary**, Comms, **RCA**, Scribe/PIR, Chat responder, **Executor (deterministic, no LLM)**; `llm_client` (your LiteLLM; live/record/replay); A2A client (→ `sap-basis-agent`) | Reasoning, diagnosis, summaries, comms, RCA, PIR |
| L5 | **State, knowledge, models** | Redis 8 (short-term memory, checkpoints, dedup, locks), PostgreSQL 16 + pgvector (records, event log, audit, Temporal persistence, long-term memory: episodic, semantic, procedural), Knowledge repo (Markdown runbooks, KEDB, PIRs, templates), **your LiteLLM server** (Claude Haiku/Sonnet/Opus 5.5 by alias), **local models**: Laya decisions + Qwen3 embeddings/reranker (pinned HF revisions), Guardrails (Presidio, grounding, schemas) | What agents remember, know and think with |
| L6 | **Governed tool plane** | ContextForge MCP Gateway (virtual server per agent, audit), MCP servers (servicenow, opsramp, erp: SAP/SFDC/CPI, mail, teams, knowledge, remediation), **OPA** (policy as code), Keycloak + OpenBao (identities, secrets) | Every tool call authenticated, authorised by tier and audited |
| L7 | **Lab (same Linux host)** | Email (mail relay, Mailpit), Internet (CoreDNS, Squid, simulator), SAP S/4HANA lab (S/4 emulator, DB, `ZBILL_MONTHEND`, Basis), Salesforce + CPI, Monitoring (Prometheus → Alertmanager → am-bridge → OpsRamp create-alert API) | Real faults, real alerts, real runbook fixes |
| X | **Observability, resilience and evals** | OpenTelemetry → Grafana, Jaeger, Loki; Langfuse; eval harness; Toxiproxy chaos (CX1–CX10); OpenFeature + flagd kill switches; breakers, adaptive limits, prioritised shedding; watchdog | Trace any decision; stay up under failure; gate builds on quality |
| ID | **Identity** | Keycloak brokering **Microsoft Entra ID** + local accounts; client credentials for agents; OpenBao secrets | One role model for people and agents |
| Host | **Deployment** | Entire prototype on **one Linux host** (Compose profiles); ServiceNow, Microsoft and your LiteLLM stay external | Simple to run and demo |

## 2. Agent catalogue (final)
| Agent | Type | Writes | Human gate |
|---|---|---|---|
| MIM Commander | LangGraph | MI proposal, work notes, next-step decisions | MI declaration (Tier 2) |
| ERP / Security / Network / Cloud | LangGraph | Findings, hypotheses, proposed actions | — (read-only) |
| Runbook agent | LangGraph | Diagnostic results, proposed runbook + parameters | — (read-only) |
| **Summary agent** | LangGraph | Major Incident Summary vN (exec/full/handover/closure), PDI attachment | — (facts only, grounded) |
| Comms agent | LangGraph | War-room posts; stakeholder/exec messages | Stakeholder and exec comms (Tier 2) |
| **RCA agent** | LangGraph | Preliminary and final RCA; PDI problem + problem tasks | Problem Manager approval |
| Scribe / PIR agent | LangGraph | PIR, memory proposals | PIR review; memory review |
| Chat responder | LangGraph | Answers (Teams, Cockpit, A2A) | — (read-only) |
| Executor | Deterministic | Runbook execution, emergency CHG, verify results | Requires an approved action + OPA allow |

## 3. Main flows
1. **Detect:** lab fault → Prometheus → Alertmanager → OpsRamp API → poller → NATS; or a P1/P2 raised in ServiceNow → `ITSMSyncWorkflow` → NATS.
2. **Coordinate:** intake-router → Temporal; the Incident Coordinator decides: new MI, P2 watch, or child of an existing MI.
3. **Declare:** Commander triage → propose MI → human accepts (MI Cockpit, Teams, MIM Workbench or A2A with code) → **Summary v1** → Comms cadence starts.
4. **Diagnose:** LOB and Runbook agents in parallel through the MCP gateway (OPA on each call) → root-cause hypothesis with evidence and memory recall.
5. **Fix:** Tier-3 approval + emergency CHG → Executor runs the Ansible runbook against the lab ops APIs → verify → resolve.
6. **Learn:** Closure summary → **RCA** (preliminary → review → final, written to ServiceNow Problem) → PIR → problem tasks and action tracking (weeks) → memory proposals → human review → long-term memory.

## 4. Diagram source (Mermaid, for docs and wikis)
```mermaid
flowchart TB
  subgraph L1[Enterprise systems]
    SN[ServiceNow PDI]:::real
    OR[OpsRamp API]
    SAP[SAP S/4HANA + Basis]
    CPI[SAP Integration Suite]
    SF[Salesforce + Trust API]
    MAIL[Graph mail]
    TEAMS[Microsoft Teams]:::real
    CS[Copilot Studio]
  end
  subgraph L2[Edge and intake]
    UI[MI Cockpit]
    API[Traefik + MI API]
    A2A[mi-a2a]
    POLL[API pollers]
    IR[intake-router]
    NATS[(NATS JetStream)]
  end
  subgraph L3[Temporal OSS]
    COORD[Incident Coordinator]
    MIW[MajorIncident per MI]
    WATCH[IncidentWatch P2]
    APPR[Approval]
    CAD[CommsCadence]
    RCAW[RCAWorkflow]
    PIRW[PIR → ActionTracking]
  end
  subgraph L4[LangGraph agents]
    CMD[MIM Commander]
    LOB[ERP · Security · Network · Cloud]
    RB[Runbook]
    SUM[Summary]:::new
    COM[Comms]
    RCA[RCA]:::new
    PIR[Scribe/PIR]
    CHAT[Chat]
    EXE[Executor - no LLM]:::sec
  end
  subgraph L5[State and models]
    REDIS[(Redis 8 STM)]
    PG[(Postgres + pgvector LTM)]
    KB[Knowledge repo]
    LLM[Your LiteLLM]
  end
  subgraph L6[Governed tools]
    GW[ContextForge MCP Gateway]
    OPA[OPA]:::sec
    MCP[MCP servers]
  end
  subgraph L7[Lab - same host]
    LABS[Email · Internet · SAP · Salesforce · CPI]
    MON[Prometheus → Alertmanager → am-bridge]
  end
  SN & OR & MAIL & CPI --> POLL --> NATS
  TEAMS --> API --> NATS
  CS -- A2A --> A2A --> MIW
  NATS --> IR --> COORD --> MIW & WATCH
  MIW --> APPR & CAD & RCAW --> PIRW
  MIW <--> CMD & LOB & RB & SUM & COM
  RCAW <--> RCA
  PIRW <--> PIR
  L4 --> GW --> OPA
  GW --> MCP --> SN & OR & SAP & CPI & SF & MAIL & TEAMS
  MCP --> EXE --> LABS
  L4 <--> REDIS & PG & KB
  L4 --> LLM
  MON --> OR
  UI <--> API
  classDef new fill:#1a2e05,stroke:#a3e635,color:#fff
  classDef sec fill:#3b0a1a,stroke:#fb7185,color:#fff
  classDef real stroke:#34d399,stroke-width:2px
```

## 5. Production mapping (2027)
| Prototype | Production |
|---|---|
| ServiceNow PDI | Corporate ServiceNow (same Table API, MIM plugin, scoped app ported) |
| OpsRamp / SAP / CPI / Salesforce / Graph-mail emulators | Real tenants: change base URL and credentials only |
| Teams Workflows + outgoing webhook | Teams bot (M365 Agents SDK) + Graph; Copilot Studio published org-wide |
| Docker Compose agent workers | AgentCore Runtime or EKS; Temporal self-hosted on EKS or Temporal Cloud |
| ContextForge + OPA + Keycloak + OpenBao | AgentCore Gateway / Policy, Entra ID, Secrets Manager (or keep the OSS components) |
| Redis 8 / Postgres + pgvector / NATS | ElastiCache or MemoryDB / Aurora PostgreSQL + pgvector / EventBridge + SQS |
| OTel + Grafana + Jaeger + Loki + Langfuse | CloudWatch / X-Ray / Amazon Managed Grafana (+ Langfuse or AgentCore Evaluations) |
| Lab services + Ansible runbooks | Ansible Automation Platform / SSM against real landscapes, behind the same Executor and OPA gate |
