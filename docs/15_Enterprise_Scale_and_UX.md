# 15 · Enterprise scale, usability and AI usage

How the MI Cockpit behaves with **hundreds of running major incidents**, **war rooms of 50+ people**, many
viewers at once, and people who have had no training. Also: how AI usage (requests and tokens) is metered.

## 1. Design targets

| Load | Target | How |
|---|---|---|
| Running MIs | 500+ | Lists are paged and sorted in SQL; the dashboard computes aggregates in SQL and builds full cards for at most `DASH_CARDS` (12) MIs plus the viewer's own |
| Viewers | hundreds of open browsers | Dashboard shared and cached 3 s; live refresh throttled to one render per 4 s per browser; badges are one cheap query |
| War room | 60–500 people, thousands of messages | People grouped by team, searchable, folded; latest 150 messages, older pages on demand |
| Agent work per MI | parallel | Temporal: one durable workflow per MI; `WORKER_ACTIVITIES` per worker replica; replicas scale out |
| Comms / Context | hundreds of MIs every 20 s | Comms pass prepares MIs in parallel (`COMMS_WORKERS`); context refresh capped per pass (`CONTEXT_PER_TICK`, stalest first) |

Measured on one small VM with 200 synthetic running MIs and a 60-person war room with 1,500 messages
(`scripts/load_test.py`): every Cockpit endpoint answered in **2–12 ms**; the dashboard payload is ~36 KB and a list page ~43 KB
regardless of the number of MIs.

## 2. Where the controls are

Everything that can change while the platform runs is set in the **Admin** screens and applies within about 10 seconds;
`.env` only gives first-run defaults, and a value saved in Admin always wins.

| Control | Where | Live? |
|---|---|---|
| LLM mode, LiteLLM URL/key, model aliases, prices | Admin → AI models | yes — the LOB agents follow it too (sent with each request; their API key stays their own) |
| Comms parallelism, context packs per pass, dashboard cards | Admin → Performance & scale | yes |
| Update cadence (15 min first, then every 30 min or milestone) | Workflow editor → Comms step | yes |
| API processes, agent steps per worker, DB pool, Postgres connection limit | `.env` + `make up`; **shown** in Admin → Performance & scale with current load | no — they size the processes and Postgres themselves, so they are read once at start-up |

## 3. What changed, component by component

**API (FastAPI).** `API_WORKERS` uvicorn workers (default 2; one per core for big estates). Sessions are signed cookies, so
any worker serves anyone. Schema initialisation takes a Postgres advisory lock, so workers and replicas can start together.

**Database (Postgres).** `max_connections` raised to 300 (`PG_MAX_CONNECTIONS`); each process uses a pool of `PG_POOL_MAX`.
Rule of thumb: `API_WORKERS×PG_POOL_MAX + worker_replicas×PG_POOL_MAX + 40 ≤ PG_MAX_CONNECTIONS`. New indexes:
`mi_incident(created_at DESC)` for the default sort, `mi_event(actor, incident) WHERE actor_type='human'` for *My MIs*,
`mi_llm_call(incident, ts)` and `(ts)` for AI usage.

**Temporal worker.** `WORKER_ACTIVITIES` (default 64) concurrent activities and up to 100 concurrent workflow tasks per
replica; add replicas (`deploy.replicas`) rather than making one bigger.

**Dashboard.** KPIs, unowned/decision counts, a **stage × priority matrix**, median time to restore and the 12-week trend are
SQL aggregates (no Python loop over history). Each count in the matrix opens the Incidents list already filtered.

**Incidents list.** Server-side search, filters, paging (50) and sorting; only the list region re-renders.

**Approvals.** Bounded queries (pending oldest first, decided newest first, 40 shown); *I can decide* is the default view.

**War room.** People panel grouped by team with counts (joined/invited), joined first, search box, folding for large rooms;
messages load the newest 150, **Load earlier messages** pages back 100 at a time and keeps the reader's place.

**Activity ticker.** *Smart* (default): everything while ≤ 10 MIs run; otherwise only key events (declared, resolved,
approvals, owner changes, failures, posted updates) plus everything on MIs you own or have open. Also *all*, *my MIs*,
*key events* and *off* — remembered per browser.

## 4. Usability for people without training

* **Welcome by role** on first sign-in (MIM manager, LOB lead, application or infrastructure engineer, executive viewer):
  the four things that role does, with links. *Got it* hides it; **?** → *Show the welcome again* brings it back.
* **Help for every page**: the **?** button (or the <kbd>?</kbd> key) opens a panel explaining the page, its terms and
  shortcuts, and the user's role.
* **Shortcuts**: <kbd>?</kbd> help · <kbd>/</kbd> search incidents · <kbd>F</kbd> focus mode on an MI · <kbd>Esc</kbd> close/leave.
* **Every list says what it is** (one line under the title) and **every empty list says what to do next**.
* **Full-screen war-room chat** (`#/chat/<INC>`): Teams-like layout with hideable People and Captured panels; open in the same window or **pop out** to a second monitor.
* **Focus mode** on an MI (⛶ or <kbd>F</kbd>): hides the top bar and the activity ticker so only the incident remains;
  a small *Exit* control stays bottom-right; <kbd>Esc</kbd> leaves. It stays on while moving between MIs.

### Incidents list
* Columns **Incident, Stage, Owner, Opened · elapsed** sort with one click (▼ newest first is the default; click again for
  ▲ oldest first). The *Opened* column shows the date and time, with the elapsed time under it.
* Typing in search keeps the caret and focus: the list below refreshes, the search box is never rebuilt.
* **My MIs** = MIs you own **plus** unowned MIs you acted on as a person from any channel (resolved, approved, pushed an
  update…); resolved ones stay for 30 days. Approving any step on an unowned MI also makes you its owner.

### Phones and tablets
The Cockpit is responsive: below 900 px the top navigation becomes a scrollable row, side menus become scrollable
chips, forms stack and the war room becomes one column; below 640 px the Incidents list shows one card per MI, KPI
tiles go two per row, wide tables scroll inside their card, the drawer takes the full width and the demo controls are
hidden. Checked at 390 × 844 (phone) and 820 × 1180 (tablet) with no sideways scrolling on any page.

## 5. AI usage metering

Every model call is one row in `mi_llm_call`: time, **incident, agent, model alias and name, input tokens, output tokens,
latency, success** and **estimated cost**. Platform agents meter themselves in `mi.clients.llm`; the LOB agents (A2A)
return their calls with the finding (`llm_usage`) and the platform meters them under `agent-<lob>`.

Standard metrics everywhere: **Requests**, **Input tokens**, **Output tokens**, **Total tokens**, **Est. cost**,
**Avg latency**, failed calls.

| Who | Where | Scope |
|---|---|---|
| Anyone who can open the MI | MI → **AI usage** tab | That MI's agents: by agent, by model |
| Each user | Profile menu → **My AI usage** (`#/usage`) | Only MIs they handled (owned, or acted on while unowned): by MI, agent, model; 7/30/90/365 days |
| Admin | **Admin → AI usage** | Everything: totals, tokens per day, by agent, model, alias and MI; filters by MI, agent, model; 24 h–1 year |

Prices: **Admin → AI models → Prices for cost estimates** (`LLM_PRICES`), USD per 1M tokens, input and output, by model
name or alias, `"*"` for the rest, e.g. `{"mi-fast": [0.25, 1.25], "mi-reasoning": [3, 15]}`. Empty = no cost shown.

**LiteLLM emulator** (`mock-litellm`, port 8800) is used when `LITELLM_BASE_URL` is empty. It returns real
OpenAI-format responses with a `usage` block; "rewrite" prompts get the given text back unchanged and tag prompts get
keyword tags, so it never invents facts. Set **Admin → AI models → LLM mode** to *live* to meter; in `rules` mode no model is called and the pages
say so.

## 6. Load test

```bash
LOAD_PASSWORD=<priya's password> python scripts/load_test.py --mis 200 --people 60 --messages 1500
python scripts/load_test.py --clean        # removes exactly what it created (numbers LOAD…)
```

## 7. Scaling across hosts (assessment — not yet built)

**Already horizontal:** Temporal workers (any number of replicas; each MI is a durable workflow, a step left by a
dead worker is picked up by another); pollers (Temporal workflows with fixed IDs, so exactly one of each runs);
Cockpit API (signed-cookie sessions, live updates and config changes via Redis, uploads in Postgres, advisory-locked
schema init); LOB agents (stateless).

**Application changes needed:**
1. **Intake router** — the NATS JetStream consumers use fixed durable names; a second copy would conflict. Use a
   queue group (`deliver_group`) or a pull consumer shared by replicas. Duplicate delivery is already harmless
   (workflow ID `mi-<INC>`).
2. **Lab monitor** — demo singleton; keep one replica or disable outside demos.
3. **In-process caches** (dashboard 3 s, agent fleet) — correct but duplicated per replica; move to Redis at very large scale.
4. **nginx** — upstream pool over API replicas with long timeouts for SSE (no sticky sessions needed).
5. **LLM record/replay files** — local folder; use shared/object storage, or `live` mode only in production.
6. **Readiness and liveness probes** for API, worker, intake and agents.

**Infrastructure (the real single points today):**

| Component | Today | For scale-out and HA |
|---|---|---|
| Temporal | `start-dev`, SQLite, one node | Temporal cluster (frontend, history, matching, worker) on Postgres/Cassandra, or Temporal Cloud |
| Postgres | one container | Primary + replicas (Patroni or managed), **PgBouncer**, read routing for history/reports |
| Redis | one node | Sentinel or managed (low risk: notifications only) |
| NATS JetStream | one node | 3-node cluster, stream replicas = 3 |
| nginx | one container | 2+ behind a load balancer / Kubernetes ingress |
| Orchestration | Docker Compose on one host | Kubernetes (Helm): Deployments, HPA on CPU (API) and Temporal task-queue backlog (workers), anti-affinity, secrets from a vault |

Emulators are demo-only and stay single (or are removed in production). Rough effort: application changes 1–2 days;
Temporal cluster 2–4, Postgres HA + PgBouncer 1–2, NATS cluster 1, Helm + autoscaling 3–5 days.
