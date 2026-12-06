# 07 · Multiple Concurrent P1/P2 Incidents and A2A without Admin

| | |
|---|---|
| Version | 0.9 · 6 December 2026 (§0 = as built) · 0.4 |
| Read with | `01` §10 (Temporal), `02` (flow), `06` (API reference) |

---

# Part A — Managing multiple P1/P2 incidents from ServiceNow

## 0. As built (v0.9)

| Blueprint item | As built | Still planned |
|---|---|---|
| Intake (A2) | `ITSMSyncWorkflow` every **5 s** with a watermark, **plus a sweep** every minute and at start-up of all open MIs (active P1s, MIM `proposed`/`accepted`; query editable in Admin). Pollers catch failures and never die; workers re-start any missing poller every 5 min, and Admin has **Start pollers** | Continue-as-new hourly, token bucket |
| Priority policy (A3) | P1 → full `MajorIncidentWorkflow`; human-proposed/accepted → joins at the right stage; P2 → **watch** mode; P2/P3 on the same CI/service as a running MI → **child** (linked, closed with the parent) | Watch → MI upgrade proposal by re-evaluation |
| Coordinator (A4) | Child linking on shared CI/service in the intake router | Scored relationships, merge proposals, major-event detection |
| Capacity (A5) | One workflow per MI; `WORKER_ACTIVITIES` per worker replica (default 64), 2 replicas; Comms pass in parallel with a per-pass context cap; AI usage metered per MI (budgets not enforced yet) | P1/P2 task queues, token budgets, rate limits |
| Human workload (A6) | **Ownership**: Take / Assign (MIM managers) / Release; auto-own on declare, approve, resolve, retry, comms post. **Views**: All active, My MIs (owned or acted on, resolved for 30 days), Unassigned, Needs a decision, Watched P2s, Child incidents, Resolved — server-side search, stage/priority filters, sortable columns (Opened newest first by default), 50 per page. Dashboard puts *yours and those needing you* first, with a stage × priority grid at scale. Approvals inbox defaults to *I can decide*. Per-MI exec updates by the Comms agent; MI owner approves | Shift handover variant, consolidated exec digest |
| Targets (A7) | Measured: 200 running MIs + 60-person war room, every Cockpit API call 2–12 ms (file 15) | — |
| A2A (Part B) | Commander ↔ LOB agents over A2A (agent card, JSON-RPC `message/send`, `X-API-Key`); agents discovered and registered at runtime in the **agent registry** with their own tool key and allow-list; LOB agents receive the context pack and Admin's LLM settings, and return their model usage with each finding | `mi-a2a` server for Copilot Studio |

---

## A1. What v0.3 already supported, and what v0.4 adds
- **Already structural in v0.3:** one `MajorIncidentWorkflow` per incident (`mi-{INC}`), per-incident Redis namespaces and per-incident SSE streams. Any number of incidents can run in parallel without sharing state.
- **Gaps closed in v0.4:**
  1. Sync now pulls **P1 and P2** (v0.3 polled P1 only).
  2. A **priority policy** decides full MI handling vs lightweight watch mode.
  3. An **Incident Coordinator** finds related incidents (child, duplicate, common cause), so one fault doesn't become several competing MIs.
  4. **Fair-share capacity**, so P2 work never starves P1 work.
  5. Human workload support: a portfolio view, approvals ordered by risk, and an exec digest across incidents.

## A2. Intake from ServiceNow
- `ITSMSyncWorkflow` (single long-running workflow, `id=itsm-sync`) polls the Table API every `SNOW_POLL_SECONDS`:
  `GET /api/now/table/incident?sysparm_query=active=true^priorityIN1,2^sys_updated_on>{watermark}^ORDERBYsys_updated_on&sysparm_limit=100&sysparm_offset={n}`
- It pages until it gets fewer than 100 rows, advances the watermark (kept in workflow state) and **continues-as-new** every hour.
- Each changed record → `events.itsm` with `{number, sys_id, priority, major_incident_state, state, cmdb_ci, business_service, parent_incident}`.
- It also detects **closures and downgrades** (`state` 6/7, priority > 2) and signals the workflow to wind down.
- **Throughput budget:** PDI calls go through a Redis token bucket (default 5 req/s shared by all connectors).

## A3. Priority policy
| Incoming | Workflow started | Behaviour |
|---|---|---|
| P1, not yet MI | `MajorIncidentWorkflow` (full mode) | Triage → propose MI (Tier 2) → full lifecycle |
| P1 or P2 with `major_incident_state=proposed/accepted` (human-proposed) | `MajorIncidentWorkflow` (full mode) | Joins at QUALIFYING/DECLARED |
| P2 | **`IncidentWatchWorkflow`** (watch mode) | Light triage, correlation, KB/runbook suggestions as work notes, **no MI comms**. Re-evaluates MI criteria every 5 min (demo-scaled). If met (e.g. >500 users, or a revenue-critical service), it **proposes upgrade to MI** (Tier 2) and hands over via `continue-as-new` into `MajorIncidentWorkflow` |
| Any priority that the Coordinator links to an active MI | No separate MI | Becomes a **child**: `parent_incident` set (Tier 1 if score ≥ 0.85, else Tier 2), child callers included in comms, child closed with the parent |

## A4. Incident Coordinator (`IncidentCoordinatorWorkflow`, singleton `mi-coordinator`)
**Holds:** a registry of active incidents (number, priority, mode, CIs, services, alert cluster IDs, root-cause hypothesis, state).

**On every new or updated incident it computes a relationship score with each active MI:**

| Signal | Weight |
|---|---|
| CMDB graph overlap: shared CI or business service within 2 hops of `cmdb_rel_ci` | 0.35 |
| Alert cluster overlap: same OpsRamp alert IDs or resources | 0.25 |
| Time proximity: opened within ±30 min | 0.15 |
| Semantic similarity of descriptions (pgvector) | 0.15 |
| Same root-cause hypothesis CI | 0.10 |

**Outcomes:**
| Outcome | Action |
|---|---|
| `independent` | Run its own workflow |
| `child` | Link as child |
| `duplicate_mi` | Two MIs share a root cause → propose **merge** (Tier 2): keep the older MI as master and convert the other to a child |
| `major_event` | ≥ 3 MIs share a root cause → raise to the MIM Manager and Head of IT Ops; single comms stream |

**Queries:** `get_portfolio` (used by the MI Cockpit Executive Overview and `/api/incidents`).

## A5. Capacity and fairness
| Control | Prototype setting |
|---|---|
| Temporal task queues | `mi-orchestration` (workflows), `mi-agents-p1`, `mi-agents-p2`. Worker slots: P1 = 8 concurrent agent activities, P2 = 3 |
| LLM budget | Per-incident token budget tracked in Redis; per-agent virtual keys and budgets on your LiteLLM server; P2 uses alias `mi-fast` by default |
| Tool rate limits | Redis token buckets per connector (PDI 5 rps, Basis emulator 10 rps); ContextForge rate limiting per agent |
| Isolation | Workflow per incident; Redis keys `mi:inc:{INC}:*`; NATS subjects carry the incident key; SSE per incident + `/stream/portfolio` |
| Starvation guard | If P1 queue latency > 10 s, P2 watch workflows pause their periodic re-evaluation |

## A6. Human workload across incidents
- **Portfolio (Executive Overview):** all active P1/P2 with mode (MI / watch / child), SLA risk and commander.
- **Approvals inbox:** sorted by **priority → SLA risk → age**; one-click switch between incidents.
- **Per-MI roles:** each MI has its own Commander agent and an optional human Incident Commander (assigned in the MI Cockpit). The MIM Manager oversees all.
- **Shift handover:** the Summary agent's *handover* variant per MI (open items, pending approvals, who's who).
- **Exec digest:** built from each MI's latest **exec summary** (file 08). With 2+ active MIs, `#mi-exec-updates` gets one consolidated update per cadence instead of N separate ones.

## A7. Non-functional targets
| ID | Target |
|---|---|
| NFR-M1 | 5 concurrent incidents (3 P1 + 2 P2) on `core,lab` without missed SLAs on the Cockpit (≤ 1 s events) |
| NFR-M2 | A new P1 is picked up within one poll interval + 5 s, regardless of other active incidents |
| NFR-M3 | Coordinator decision within 10 s of a new incident event |

## A8. Demo use (multi-incident)
Run **S3 (SAP, P1)** as the hero. At +4 min Sales Ops raises a **P2 "Salesforce orders not syncing to SAP"** in ServiceNow. The Coordinator links it as a **child** of the SAP MI (shared CI path Salesforce → CPI iFlow → `sap-s4-prd`; same alert cluster).

In parallel, start **S1 (Email) as P2** in watch mode. When the user-impact count crosses 500, the agent **proposes upgrading it to MI**. The audience sees two MIs managed side by side, one P2 absorbed as a child, and one consolidated exec update.

## A9. Tests
- `tests/e2e/test_multi_incident.py`: S3 + linked P2 + S1, asserting: child link set in the PDI; S1 upgraded after its threshold; no cross-incident event leakage; exec digest contains both MIs.
- Load test: inject 5 incidents within 60 s and assert NFR-M1–M3.

---

# Part B — A2A integration without administrator or client ID/secret

## B1. What needs admin, and what doesn't
| Piece | Admin / client secret needed? |
|---|---|
| Our A2A server (`mi-a2a`) | **No.** We run it; auth is an **API key we generate** |
| Exposing it (tunnel) | **No Entra admin.** Cloudflare quick tunnel needs no account; a named tunnel needs a free Cloudflare account; Microsoft Dev Tunnels uses your own login. Corporate network policy may still restrict tunnels, so check |
| Any non-Microsoft A2A client (A2A Inspector, our CLI, another framework's agent) | **No** |
| Copilot Studio calling our agent | **No client ID/secret.** Copilot Studio's A2A connection offers **None** or **API key** (header or query parameter) besides OAuth 2.0. Choose **API key** |
| Using Copilot Studio at all | Needs your **Copilot Studio access** (licence + maker role in an environment, usually the default environment). That's licensing, not admin approval |
| Making the Copilot agent available to the whole org in Teams | **Yes**, admin approval in the Teams / M365 admin centre. **Not needed for the demo**: use the Copilot Studio test pane or your own Teams install |
| Power Platform DLP blocking the connection | Tenant policy; if blocked, use the non-Microsoft A2A demo (B4) |

## B2. Steps: our side
1. **Build `services/a2a`** with the `a2a-sdk` (Python):
   - Agent card `name: "Northwind MI Commander"`
   - Skills: `incident_status`, `incident_summary`, `list_active_incidents`, `ask`, `list_pending_approvals`, `approve_action` (the last one requires an approval code, see step 4)
   - Each skill maps to a Temporal query or signal through the MI API
2. **Serve the agent card** at `/.well-known/agent-card.json` (the a2a-sdk also serves the deprecated `agent.json` path for older clients).
3. **API-key middleware:** require `X-API-Key` on every route except the agent card. The key is generated by `make a2a-key` (32-byte random) and stored in OpenBao. Add rate limiting (10 req/min per key) and audit logging of every task to `mim.event` (actor `a2a:{client}`).
4. **Step-up for approvals.** An API-key connection doesn't prove *which human* is asking. So `approve_action` needs a **6-digit one-time approval code**, shown to the named approver in the MI Cockpit or posted to them in Teams, valid for 5 minutes. Read-only skills need no code.
5. **Expose it.** Pick one:
   - **Cloudflare quick tunnel (zero accounts):** `cloudflared tunnel --url http://localhost:8095` → `https://<random>.trycloudflare.com` (the URL changes on every start, so update Copilot Studio each time).
   - **Cloudflare named tunnel (stable URL; free personal Cloudflare account and a domain):** `cloudflared tunnel login` → `cloudflared tunnel create mi` → DNS route → `cloudflared tunnel run mi`.
   - **Microsoft Dev Tunnels (stable URL; your own Microsoft or GitHub login):** `devtunnel user login` → `devtunnel create mi-a2a --allow-anonymous` → `devtunnel port create mi-a2a -p 8095` → `devtunnel host mi-a2a`. Anonymous access is fine because the API key protects the endpoint.
6. **Self-test with no Microsoft at all:**
   ```bash
   curl -s $PUBLIC_BASE_URL/a2a/.well-known/agent-card.json | jq .name
   curl -s -X POST $PUBLIC_BASE_URL/a2a/ -H "X-API-Key: $A2A_API_KEY" -H "Content-Type: application/json" \
     -d '{"jsonrpc":"2.0","id":"1","method":"message/send","params":{"message":{"role":"user","messageId":"m1","parts":[{"kind":"text","text":"List active incidents"}]}}}'
   ```
   Or use the open-source **A2A Inspector** UI against the same URL.

## B3. Steps: Copilot Studio (your login, no admin)
1. Open **copilotstudio.microsoft.com** and select your environment (usually the default one).
2. **Create** an agent "MI Assistant". Instructions: *"For any question about IT incidents, outages, major incidents or approvals, delegate to Northwind MI Commander."*
3. **Agents** → **Add an agent** → **Connect to an external agent** → **Agent2Agent**.
4. Endpoint: `https://<tunnel-host>/a2a/`. Name and description: "Northwind MI Commander – live status of P1/P2 and major incidents."
5. **Authentication: API key** → header name `X-API-Key`, value = your key → **Create** the connection → **Add and configure**.
6. **Test pane:** "Which major incidents are active?" → "Summarise INC00xxxxx" → "Approve A-004" (it should ask for the approval code).
7. *(Optional)* **Channels → Teams and Microsoft 365 Copilot** → make it available **to yourself / named users**. If your tenant forces admin approval even for that, demo from the test pane. The A2A call is identical.

## B4. Fully admin-free A2A showcase (no Microsoft dependency)
To show A2A interoperability even if Copilot Studio isn't available:
- Add **`sap-basis-agent`**: a small separate agent (own container) built with plain `a2a-sdk`. It plays an "SAP vendor/Basis expert agent" with skills `analyse_wp_exhaustion` and `recommend_job_parallelism`.
- The **MI Commander calls it over A2A** during S3. The Commander is the A2A *client* (LangGraph tool `call_a2a_agent(url, skill, payload)`), and the response appears as evidence in the timeline.
- This demonstrates the 2027 pattern: **vendor and LOB agents join a major incident over A2A**, wherever those vendors support the protocol.

## B5. Security checklist for A2A
- [ ] API key in OpenBao, rotated before the demo; never in Copilot Studio exports
- [ ] Only read skills without step-up; approvals need the one-time code; OPA still enforces tier rules
- [ ] Tunnel up only during rehearsal and demo
- [ ] Payloads contain synthetic data only
- [ ] All A2A tasks audited and visible in MI Cockpit `/governance`

## B6. Build placement
Replaces build step **B21** in file 04: `services/a2a`, `make a2a-key`, tunnel options, `sap-basis-agent`, Copilot Studio steps B3 (manual 🔶), tests `tests/e2e/test_a2a.py` (card discovery, auth required, read skills, approval code flow).
