# 11 · Resilience Patterns (inspired by Netflix and Uber)

| | |
|---|---|
| Version | 0.9 · 6 December 2026 (status of each pattern below) · 0.6 |
| Why | The MI platform is used **when everything else is on fire**. It must be the most stable system in the estate: degrade gracefully, protect P1 work, survive its own failures, and prove it with chaos experiments. |
| Read with | `01` (components), `07` (multi-incident fairness), `10` (models), `04` (build step B19a) |

---

## 1. Patterns adopted
| # | Pattern | Proven at | How the MI platform applies it | Build in | Status (v0.9) |
|---|---|---|---|---|---|
| R1 | **Durable execution** | Uber (Cadence, which Temporal grew out of) | All long-running work (incidents, approvals, cadences, RCA, PIR tracking) in Temporal workflows; workers are stateless and replaceable | already (B12+) | ✅ built |
| R2 | **Prioritised load shedding** | Netflix (Zuul, then service-level) | Requests carry a **criticality class**: `C0` P1 approvals and comms → `C1` P1 diagnosis → `C2` P2 work → `C3` background (memory consolidation, evals, analytics). Under overload, the API middleware and `llm_client` shed or defer C3, then C2, and **never C0** | B19a | ○ |
| R3 | **Adaptive concurrency limits** | Netflix (`concurrency-limits`), Uber (Cinnamon auto-tuner) | Per-connector **adaptive in-flight limit** (gradient/Vegas-style: shrink when latency rises above the baseline, grow when it's healthy) for LiteLLM, the PDI, vendor emulators and `mi-decide`, instead of fixed limits | B19a | ○ |
| R4 | **Circuit breakers + bulkheads** | Netflix (Hystrix lineage) | Breaker per connector (open after an error/latency threshold, half-open probes); bulkheads = separate worker pools and task queues (`mi-agents-p1`, `mi-agents-p2`, `mi-background`), separate HTTP connection pools per connector | B19a | ◐ per-MI workflows; per-connector breakers planned |
| R5 | **Retry budgets, not retry storms** | Netflix (retry-storm mitigation in its load-shedding work) | Temporal retry policies with exponential backoff + jitter; a **global retry budget** per connector (retries ≤ 10% of calls in a 1-minute window); no retries on 4xx or on idempotency conflicts; `Retry-After` honoured | B19a | ◐ every MI step retries with backoff (2 s → 30 s) for up to 30/60 min, so restarts of Postgres, the API or workers no longer fail an MI; pollers catch failures; **Resume workflow** restarts a failed MI from the failed step |
| R6 | **Graceful degradation ladder** | Netflix fallbacks | Each dependency has a defined fallback (section 2). The platform keeps declaring, coordinating and communicating even if the LLM, the PDI or Teams is down | B19a | ◐ LLM → rules templates; ServiceNow resolve retry + direct fallback; Teams outbox |
| R7 | **Chaos engineering, automated** | Netflix (Chaos Monkey, ChAP) | A chaos-experiment catalogue (section 3) runs nightly and before every demo build, with a steady-state hypothesis and automatic abort; **Toxiproxy** (MIT) injects latency and errors on every connector | B22 | ◐ `make chaos-worker`, load test |
| R8 | **Canary and shadow for agent changes** | Netflix automated canary analysis (Kayenta-style) | New prompts, models or Laya checkpoints run in **shadow** on replayed incidents; promoted only if eval scores ≥ baseline and the escalation rate is stable | B22 | ○ |
| R9 | **Distributed tracing everywhere** | Uber (Jaeger originated there) | OTel trace context through API → NATS → Temporal → LangGraph → MCP → vendor APIs; one trace per decision | B19 | ○ (API/tool/AI ledgers instead) |
| R10 | **RAG copilot with feedback** | Uber Genie (chose RAG over fine-tuning for speed to market; addressed hallucination) | Chat responder and Runbook agent ground on the knowledge repo and history; thumbs up/down in the MI Cockpit and Teams feeds evals and knowledge fixes | B14, B18 | ◐ grounding on KB and history |
| R11 | **Transactional outbox + idempotent consumers** | Common at both | Every external write (PDI, Teams, mail) goes through an **outbox table** drained by a worker with idempotency keys; inbound consumers deduplicate in Redis | B11, B12 | ◐ Teams outbox + `TeamsSyncWorkflow`; dedup in intake |
| R12 | **Backpressure on intake** | Both (overload protection) | NATS JetStream `max_ack_pending` and consumer rate limits; alert storms collapse in the correlation window; the poller page size adapts to lag | B12 | ◐ durable consumers, bounded Comms/context passes |
| R13 | **Kill switches / feature flags** | Netflix dynamic configuration (Archaius) | **OpenFeature + flagd** (Apache 2.0): per-agent enable, per-tier autonomy, Laya per decision, chaos on/off; changed live from the MI Cockpit Governance page | B19a | ◐ live settings in Admin (agents, workflow steps, scale); flagd planned |
| R14 | **SLOs and error budgets for the MI platform itself** | SRE practice (both) | SLOs: P1 pickup ≤ 15 s (99%); approval card delivered ≤ 5 s (99%); comms on time (99%); MI Cockpit event lag ≤ 1 s (99%). Burn-rate alerts go to a **separate** channel | B19 | ○ |
| R15 | **Self-monitoring and dead man's switch** | Common | `PlatformWatchdogWorkflow` checks every component each minute. If the platform can't run its own checks, an external cron on the host posts "MI platform degraded" straight to Teams via the Workflows webhook | B19a | ◐ `HealthCheckWorkflow` + banner + Teams alert; pollers self-heal every 5 min |
| R16 | **Blast-radius isolation (cells)** | Both | One workflow, Redis namespace, budget and SSE stream per incident; a failing incident can't starve others (file 07, A5) | already | ✅ workflow per MI |
| R17 | **Incident roles and tasks** | Netflix Dispatch (archived; design reference only) | Commander/Scribe/Comms roles, task tracking and reminders mirrored in our agent roles and Temporal timers | already | ✅ Commander/Scribe/Comms roles, owner |

---

## 2. Degradation ladder
| Dependency fails | Detected by | Platform behaviour |
|---|---|---|
| **Your LiteLLM / LLM provider** (timeouts, 429, 5xx) | Breaker + adaptive limit | 1) Shed C3/C2. 2) Route `mi-reasoning` → `mi-fast` (or an open-weight alias, if configured). 3) **Laya + deterministic rules + templates**: alerts still correlate, incidents are still proposed (Laya D3 + thresholds), the holding-statement comms template is sent after human approval, approvals still work. 4) MI Cockpit shows a "reduced intelligence mode" banner |
| **`mi-decide` (Laya)** | Breaker | Escalate those decisions straight to `mi-fast` (costlier, slower, still correct) |
| **ServiceNow PDI** | Breaker on `servicenow-mcp` | Writes queue in the outbox (replayed in order when healthy); reads come from the last synced snapshot in Postgres; the operator can switch `ITSM_ADAPTER=mock` |
| **Teams** (Workflows webhook failing) | Outbox delivery failures | Posts queue in the outbox; the MI Cockpit and email become primary; the exec digest goes by email |
| **NATS** | Health + consumer lag | Pollers keep watermarks in Temporal and simply resume; no event loss |
| **Redis** | Health | Working memory is rebuilt from the event log; dedup falls back to Postgres unique keys; slower, but correct |
| **Postgres** | Health | Platform pauses intake (Temporal holds its state); the MI Cockpit shows read-only cached state; this is the one hard dependency on a single host |
| **A worker crashes** | Temporal | Activities retry on other workers; heartbeats resume LangGraph steps |

## 3. Chaos experiment catalogue (ChAP-style, automated)
Each experiment has a steady-state hypothesis (SLOs from R14 hold), a blast radius (demo environment only), automatic abort, and results in the MI Cockpit Jobs page.

| ID | Inject | Tool | Expected |
|---|---|---|---|
| CX1 | Kill one agent worker mid-diagnosis | `docker kill` | Incident continues; no duplicate posts |
| CX2 | 3 s latency + 20% 5xx on LiteLLM | Toxiproxy | Adaptive limit shrinks; C3 shed; P1 approvals unaffected |
| CX3 | LiteLLM fully down for 5 min | Toxiproxy | Reduced-intelligence mode; MI still proposed (Laya + rules); holding statement offered |
| CX4 | PDI unreachable for 3 min | Toxiproxy | Outbox queues; replay in order; no lost work notes |
| CX5 | Teams webhook 500s | Toxiproxy | Cockpit + email primary; backlog delivered later, deduplicated |
| CX6 | Alert storm 2,000 alerts/min | scenario engine | Correlation holds; intake backpressure; one MI, not many |
| CX7 | 5 concurrent incidents (3 P1 + 2 P2) | scenario engine | P1 SLOs hold; P2 deferred under pressure (file 07, NFR-M1) |
| CX8 | Restart NATS | `docker restart` | Pollers resume from watermarks; no gaps |
| CX9 | Laya container down | `docker stop` | Decisions escalate to `mi-fast`; latency up, correctness kept |
| CX10 | Clock skew on one worker | `faketime` | Temporal timers unaffected (server time) |

## 4. Additions to the stack
| Component | Purpose | License |
|---|---|---|
| **Toxiproxy** | Fault injection on connector traffic (latency, errors, timeouts) | MIT |
| **OpenFeature SDK + flagd** | Feature flags and kill switches | Apache 2.0 |
| Resilience library (in `mi_common/resilience/`) | Breakers, adaptive limiter, retry budget, criticality-aware shedding (small, tested in-house module) | ours |
| `PlatformWatchdogWorkflow` + host cron heartbeat | Self-monitoring and dead man's switch | ours |

## 5. Demo moment
In the walkthrough (file 05 §8, step 7) use **CX3** instead of, or as well as, the worker kill. Cut the LLM connection live:
- The MI Cockpit shows "reduced intelligence mode".
- The platform still coordinates, using Laya decisions plus rules.
- When the connection returns, it catches up.

The message for leadership: *the major-incident process never depends on a single AI service being up.*
