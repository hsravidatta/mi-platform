# 05 · MI Cockpit — UI Spec and ELT Demo Walkthrough

| | |
|---|---|
| Version | **0.9 · 6 December 2026 (as built: §0 and §5b)**. §1–§9 keep the 0.6 target design for the larger Next.js Cockpit |
| Read with | `01` (architecture), `02` (technical flow), `03` (scenarios, lab, knowledge), `04` (build step B18) |
| Audience | Build team (UI), demo presenter |

---

## 0. As built (v0.9): what the running Cockpit does today

The running Cockpit is one page (`mi/api/static/index.html`, vanilla JS, live over SSE) served by the MI API. It
implements the "command centre" model: **many MIs at once, each in its own workspace**, with the stage stepper
inside the MI, not across the top of the app.

### 0.1 Pages
| Route | Page | What it shows |
|---|---|---|
| `#/` | **Dashboard** | Role-based **welcome** on first sign-in; KPIs (running MIs, **waiting on you**, agents healthy/busy, landscape issues, median time to restore, median detect → declare); up to 6 running-MI cards, **yours and those needing you first**; with more than 6 running, a **stage × priority grid** whose counts open the filtered list, plus *N without an owner* and *N need a decision*; a card per running MI (stage bar, *Needs you* / *Waiting on people* / *Agents working* banner, inline Approve, war-room and linked counts, hypothesis); agent fleet; landscape health by family; MI trend (12 weeks); recently resolved with reports |
| `#/mis[/<view>]` | **Incidents** | Left menu of views with counts: **All active MIs**, **My MIs** (owned by you, or unowned MIs you acted on; resolved ones for 30 days), **Unassigned**, **Needs a decision**, Watched P2s, Child incidents, Resolved (30 days); one-line explanation under each title and a next-step empty state. Server-side search (number, title, service, CI, owner — the caret never jumps), stage and priority filters, **sortable columns** (Incident, Stage, Owner, **Opened · elapsed**, newest first by default, click again to reverse), 50 per page, `/` focuses search. Each row: stage, owner (**Take** / assign ⇄), what it is doing or waiting for, inline Approve, opened date and elapsed. Built for hundreds of MIs |
| `#/mi/<INC>[/<tab>]` | **MI workspace** | **Focus mode** (⛶, `F`, `Esc`) hides the top bar and ticker; **sticky header** with the incident number in large type, stage, elapsed time and **owner** (Take ownership · Assign/Reassign for MIM managers · Release) that stays on screen while scrolling; Stage stepper with times; now/next banner; approval cards (why, blast radius, rollback, change, domain, who can decide); **left menu**: *Incident* — Overview · **Context** (the Context agent's pack) · War room · **Teams channels** (bindings, Connect Microsoft 365, sync, test post, transcript upload) · Timeline; *Agents* — Investigation · **Workflow run** (why each agent was called, A2A calls, tool calls) · Actions & approvals · **AI usage** (requests and tokens of this MI's agents); War room: people grouped by team and searchable, latest 150 messages with *Load earlier*; *Communications* — **Updates** (Comms agent drafts: edit, approve & post, regenerate, discard; history) · Summary · RCA report; **Post update now** and an *Update ready for approval* banner in the header |
| War-room write access | Anyone whose role can post, **or the MI's owner**; decided on the server, and a read-only war room says why (role, or MI resolved). Role changes made in Admin apply within 2 minutes or when the tab regains focus, without signing out |
| `#/chat/<INC>` | **Full-screen war-room chat** | Teams-like: header and ticker hidden, chat in the middle, **People** (grouped, searchable) on the left and **Captured** (decisions, actions, impact, hypotheses, live) on the right as panels you show or hide (remembered; on phones they slide over the chat). Open with **⤢ Full screen** on the War room tab (`Esc` or ✕ returns), or **↗ Pop out** into its own window for a second monitor (✕ closes it; *MI* opens the workspace in the main window) |
| `#/approvals` | Approvals | **I can decide** (default) / All pending, filter box, grouped by MI, decide buttons only where your role allows; last 40 decided |
| `#/landscape` | **Landscape** | 42 SAP systems, 7 Salesforce orgs, 6 integrations: status counts, filters (family, environment, status, search, *my team's systems*), tiles outlined red when in a running MI, detail drawer (metrics, owner, CI, host) |
| `#/agents[/<id>]` | **Agents** | Left menu of platform and registered investigating agents; per agent: what it does, when it is called, tools it may use, whether it is in the active workflow, health, busy/idle, version, tool calls (24 h), last action |
| `#/workflow` | **Workflow** | The MI workflow left to right with active agents; version history; **Edit** for admins and `workflow_admin` (docs/14 §4) |
| `#/history` | History & reports | Searchable resolved MIs (16 synthetic historical + live), duration, root cause, report link |
| `#/governance` | Governance | Tool-call ledger (allowed/denied, tier) and outbound API calls (real paths) |
| `#/admin/<tab>[/<product>/<config\|test>]` | **Admin** (admin flag only) | Left menu: **Integrations** (one entry; on the right a tab per product: ServiceNow, Microsoft Teams, OpsRamp, Dynatrace, Splunk, AppDynamics, each with *Configuration* and *Test & health* tabs), Integration health, Sign-in (SSO), Users, Roles, Agent registry, General & branding, AI models, **AI usage**, **Performance & scale**, Network, Demo lab, Audit log. See docs/12 §9 and docs/15 |
| `#/usage` | **My AI usage** (everyone) | Requests, input/output tokens, cost and latency of the agents on the MIs you handled, by MI, agent and model; 7/30/90/365 days |
| `#/profile` | **Profile & settings** (everyone) | Photo (sync from Microsoft 365, upload, remove), theme (Dark / Light / System), Microsoft 365 connection, access. Also reachable from the **avatar menu** at the top right. See docs/12 §9.1 |
| `/reports/<INC>` | RCA report | Printable post-incident report drafted by the RCA agent |
| `/approvals/<ID>` | Approval deep link | One-click decision page used from Teams cards |

**Feedback after every action:** an action tracker toast follows the platform's response live (e.g. *approved →
decision recorded → MI declared → war room opened → agents investigating*, or *approved R1 → executor ran R1 →
next approval / verification*). New approvals, proposals, war-room decisions and RCA drafts raise toasts; a ticker
under the header shows the last agent actions (scope: smart, all MIs, my MIs, key events or off). The **?** button
or key opens help for the current page.

### 0.1.1 Ownership, dialogs, and many MIs at once

- **Ownership.** Anyone who can post in war rooms can **take** an MI; MIM managers and admins can **assign** it to
  someone or **release** it. The owner is shown on cards, rows and the MI header, recorded in the timeline and as a
  ServiceNow work note, and drives **My MIs**. An MI nobody owns is given **automatically** to the person who declares
  it or marks it resolved (an existing owner is never replaced), so no MI is closed without an owner.
- **Dialogs** (Mark resolved, Reject, deletes, password) use the Cockpit's own themed dialog, not the browser's.
- **Many MIs.** Lists read one batch of queries for any number of MIs (no per-MI workflow queries), the dashboard is
  computed at most every 3 s for all viewers, the database uses a connection pool, and live updates re-render at
  most every 4 s and never while you type or have a dialog open. Measured (v0.9): 200 running MIs and a 60-person war
  room, every Cockpit call 2–12 ms (docs/15).
- **Resolving.** *Mark resolved* resolves at once (the human has confirmed recovery). If ServiceNow refuses the
  update (data policy, ACL, instance asleep) the MI shows **Couldn't resolve in ServiceNow** with the reason and a
  **Retry resolve** button, and retries every 2 minutes. If the MI's workflow has stopped, the MI says so, shows the **failed step and its error**, and offers
  **Resume workflow** (MIM managers, admins: the failed step runs again and everything already done is kept) or
  *Mark resolved*, which resolves it directly and drafts the RCA. *Mark resolved* shows for anyone who may resolve on
  every declared MI that is not closed — it is the primary button when the MI waits for people or has stopped; if
  agents are still working, the dialog says they will be stopped (docs/14 §4.3).
- **Mark resolved** is also there for the MI's **owner**, whatever their role (an MI can be handed over to an
  engineer), besides MIM managers and admins.
- **@mentions.** In the war-room composer and the war-room / exec update editors, `@` lists people — war-room
  members first, then everyone with a Cockpit login, and `@mi` (the agent) — filtered as you type; ↑ ↓ and
  Enter / Tab insert the handle (the Cockpit login, e.g. `@arjun.mehta`). Mentions are highlighted in messages
  (yours in yellow) and the person mentioned gets a notification in the Cockpit with a link to the war room.
- **Live, pushed notifications.** Personal notifications arrive over the Cockpit's live stream (SSE) the moment
  they happen, and only to the person they are for (the server filters; impersonated sessions get none): a
  **popup** for War-room Action agent proposals to the MI owner (with no owner: to MIM managers) — e.g.
  "@mi close this incident, resolved with a manual step" → *Mark resolved…* with the message as the note —,
  ownership requests and answers, @mentions, impersonation requests and answers. On reconnect the page catches up
  once; nothing polls for them.
- **Agent proposals.** The War-room Action agent's proposals (resolve, Monitoring, action, update, bring in a team)
  sit above the stepper and in the full-screen chat with **Do it** / **Dismiss**; *resolve* opens the resolve dialog
  prefilled with the war-room message.
- **Report tab.** Fishbone diagram in the report; a pill shows the ServiceNow problem it was written to, with
  **Upload to problem** to write it again.
- **Impersonation.** Profile menu → *Act as another user…* (when allowed); an orange banner with **Stop** while acting;
  targets get an Allow/Deny prompt; war-room messages show *by <impersonator>* (docs/14 §4.4).

### 0.2 Roles and what each person sees and can do

| Role (`config/access.yaml`) | Demo users | Approves | Can also | Sees |
|---|---|---|---|---|
| `mim_manager` · **MIM manager** | Priya Nair, **Ryan Mitchell**, **Maxwell Okafor** | Every tier (1–3), every domain, incl. MI declaration | Pause/resume agents, *Mark resolved* (human-led MIs), post in war rooms, demo controls (Start/Reset) | Everything |
| `lob_engineer` · LOB on-call lead | Arjun Mehta (Network) | Tier ≤ 2, every domain, incl. MI declaration | Post in war rooms | Everything; Tier 3 cards say who can decide |
| `app_engineer` · **Application engineer** | **Wei Zhang** (SAP), **Fatima Al-Sayed** (Salesforce) | Tier ≤ 2 **application** steps (`sap.*`, `cpi.*`, `sfdc.*`) | Post in war rooms | Everything; Landscape opens on *my team's systems*; declaration, Tier 3 and infra steps show "who can decide" |
| `infra_engineer` · **Windows / Linux engineer** | **Diego Hernández** (Linux), **Aiko Tanaka** (Windows) | Tier ≤ 2 **infrastructure** steps (`host.*`, `os.*`, `vm.*`, `linux.*`, `win.*`) | Post in war rooms | Everything; application steps show "Waiting on people · who can decide" instead of "Needs you" |
| `elt_viewer` · Executive viewer | Maria Rossi (CFO) | — | — | Everything read-only; no composer, no buttons |

- The API enforces the same rules (HTTP 403 with "who can" in the message); the UI only hides what you can't do.
- *Needs you* appears only when **you** can act; otherwise the banner reads *Waiting on people* and names the roles.
- The header chip opens **Your access**: role, approval tiers and domains, sign-in method, and where the role came from.
- War-room posts carry the person's name and team (local or Entra sign-in alike).
- **Admin** is a separate flag on a person (default: `admin` and `priya.nair`); it shows the Admin menu.
- When an integration is down, **every** user sees a red banner and the dashboard's *Integrations healthy* tile.

### 0.3 Sign-in as built
- **Local accounts:** people, roles and passwords (scrypt-hashed) are managed in Admin → Users. First start imports
  them from `config/access.yaml` and `.env` `COCKPIT_USERS`; a user without a database password falls back to `.env`.
- **Microsoft Entra ID:** direct OpenID Connect (authorization code + PKCE) to
  `login.microsoftonline.com/{tenant}/v2.0`, ID token validated against the tenant's keys. The token's
  `preferred_username` is matched to `users[].upn`; unlisted people get a role from **app roles** (`MI.Manager`,
  `MI.LOBEngineer`, `MI.AppEngineer`, `MI.InfraEngineer`, `MI.Viewer`), then **groups**, then `default_role`.
  Keycloak brokering (§2 below) stays the target when more apps share the login.
- **Demo without a tenant:** `AUTH_ENTRA_SIMULATE=true` adds *Simulate an Entra ID sign-in*: type a UPN, groups and
  app roles and see which person and role the mapping gives.

### 0.4 Demo walkthrough as built (two MIs, about 12 min)
1. Presenter (any MIM manager) picks **S1 + S3 together** → Start. Two P1s appear on the dashboard: SAP (event-led)
   and email (user-raised). Children and the Salesforce P2 link to the SAP MI.
2. Approve both declarations on their cards; follow the tracker. Open the SAP **war room**: SMEs (synthetic) post,
   the Scribe tags decisions and impact; ask `@mi approvals`.
3. Sign in as **Wei Zhang** in a second browser: R1 (Tier 3) says *Waiting on people · MIM manager*; after the
   MIM manager approves R1, Wei approves R2 (Tier 2 application). **Diego** sees R2 but can't approve it.
4. SAP verifies and resolves; the **RCA report** opens with five whys, war-room notes and a ServiceNow problem.
5. Email MI has no runbook: once the SMEs report the queue drained, the MIM manager clicks **Mark resolved**.
6. Close on **Landscape** (42 SAP systems), **Agents** (10 agents, health and work done) and **History**.

---

## 1. Purpose
The MI Cockpit is the single screen where people and AI agents work a major incident together. For the ELT demo it must make four things visible:
1. **What the agents are doing and why**: findings, evidence, hypotheses, the runbook steps they run.
2. **Where humans stay in control**: approvals, overrides, memory sign-off.
3. **That it really fixes things**: live runbook output and service health recovering on real lab services.
4. **That it's durable, governed and auditable**: long-running jobs, policy decisions, full history.

**Design rule:** the MI Cockpit is a **view and a control surface, not a system of record**. It reads the event log, Temporal queries, the PDI (through the API) and Prometheus. It writes only via API → Temporal signals.

**Record links:**
- INC, CHG, PRB, KB and action records open in the **ServiceNow PDI** (major incidents in the **MIM Workbench**).
- Workflows open in the **Temporal UI**.
- Agent steps open in **Jaeger/Langfuse**.
- Knowledge docs open in the **Knowledge viewer** (rendered Markdown with front-matter).

---

## 2. Sign-in: Microsoft Entra ID **and** local accounts *(v0.6)*

**Design:** the MI Cockpit authenticates only against **Keycloak** (realm `mi`). Keycloak **brokers Microsoft Entra ID** as an OpenID Connect identity provider and also holds **local accounts**. This gives one token format, one role model and one integration point for the Cockpit, the API and A2A step-up.

**Login page:** a **"Sign in with Microsoft"** button (Keycloak `kc_idp_hint=entra`, so it goes straight to Entra), plus **"Sign in with a local account"** (username + password, optional TOTP).

| Item | Entra ID (primary) | Local accounts (alternative / break-glass) |
|---|---|---|
| Where configured | Keycloak → Identity providers → **OpenID Connect v1.0**, alias `entra` | Keycloak realm `mi` users |
| Discovery / issuer | `https://login.microsoftonline.com/{tenant-id}/v2.0/.well-known/openid-configuration` | — |
| Redirect URI to register in Entra | `https://{PUBLIC_BASE_URL}/realms/mi/broker/entra/endpoint` | — |
| Scopes | `openid profile email` (plus `User.Read` only if you want the photo) | — |
| Needs | An **Entra app registration** (client ID + secret or certificate). Many tenants let users register apps and consent to these basic sign-in scopes themselves. **If yours doesn't, an admin creates it once** (sign-in only, no API permissions) | Nothing external; always available |
| Account linking | First login → Keycloak "first broker login" flow → auto-link by verified email to a pre-created persona, or create a user with role `elt_viewer` by default | — |
| Roles | Assigned in Keycloak (`elt_viewer`, `mim_manager`, `lob_engineer`, `secops_lead`, `problem_manager`). Optional: map the Entra **groups** claim (configured in the app registration's token configuration) to Keycloak roles with an IdP mapper | Assigned in Keycloak |
| Security | MFA enforced by Entra Conditional Access | Password policy (12+ chars), brute-force detection, **TOTP required** for `mim_manager`; break-glass account sealed in OpenBao |
| Session | Keycloak SSO session 8 h, access token 5 min, refresh rotation | same |

**Implementation:**
- **MI Cockpit:** Next.js with **Auth.js (`next-auth`) Keycloak provider**. Role-based UI uses the `realm_access.roles` claim.
- **API:** validates Keycloak JWTs (JWKS cache) and enforces roles per endpoint. Approvals check the role **and** the approver's mapping to the PDI MIM-Managers group.
- **Identity on approvals:** a decision taken in the MI Cockpit carries the **Entra or local identity**, so the audit trail shows who approved, and how they authenticated.
- **ServiceNow PDI identity:** the person who approves in the Cockpit is mapped to a PDI user by email; the API writes approvals to `x_mim_ai_action` with that user in `approved_by`.
- **Feature flag `AUTH_ENTRA_ENABLED`:** if the app registration isn't ready yet, the Cockpit runs with local accounts only. No code change is needed when Entra is switched on.

## 2b. Personas and roles (Keycloak realm `mi`)
| Role | Persona (demo user) | Sees / can do |
|---|---|---|
| `elt_viewer` | Maria Rossi (CFO) | Executive Overview, incident summaries; no approvals |
| `mim_manager` | **Priya Nair** (presenter) | Everything; approves Tier 2/3; memory approvals; overrides |
| `lob_engineer` | Arjun Mehta (ERP-SAP-Basis) | Own LOB lane, evidence, chat; approves Tier 2 within own LOB |
| `secops_lead` | Ken Wu | Security details; Security approvals |

---

## 3. Information architecture
```
/                       Executive Overview
/incidents/:inc         Live War Room  (hero screen)
/approvals              Approvals Inbox  (+ /approvals/:id deep link from Teams)
/runbooks               Runbook Runs (live and past executions, step output)
/knowledge              Knowledge viewer (search + rendered docs)
/history                Past Major Incidents (+ /history/:inc Replay + PIR)
/rca/:inc               RCA workbench (preliminary → review → final)
/insights               Analytics: trends, before vs with AI
/jobs                   Durable Jobs (Temporal-backed long-running work)
/memory                 Memory review queue + browse + live working memory
/governance             Tool-call ledger, OPA decisions, separation of duties, LLM usage
/integrations           Integration status + manual triggers
/agents                 Agent roster, autonomy tiers, performance
/demo                   Demo Control Panel (presenter only)
```
**Global chrome:** incident switcher; **business clock** + wall clock; badges for `LLM_MODE`, `ITSM_ADAPTER` (pdi/mock) and `TEAMS_MODE`; lab health dots (Email · Internet · ERP); role switcher.

---

## 4. Screens

### 4.1 Executive Overview (`/`)
- **Service health strip:** Email & Messaging · Internet Access · SAP S/4HANA Order-to-Cash, live from Prometheus, plus other services from the PDI.
- **Portfolio of all active P1/P2** (mode: MI / watch / child) with SLA risk; consolidated exec digest when 2+ MIs are active.
- **Active MI cards:** title, P1, impacted service(s), **business impact line** (e.g. "Order entry down: ~300 orders/min blocked during month-end close"), stage, SLA countdown, ETA range with confidence, Commander (agent or human).
- **Today/this month:** MIs, average MTTR, comms on time, approval turnaround.
- **Before vs with AI:** baseline (from synthetic history) vs demo runs: mobilisation time, time to first stakeholder comms, time to root cause, MTTR. Clearly labelled *synthetic / prototype*.

### 4.2 Live War Room (`/incidents/:inc`): hero screen
**Header:** INC (PDI link) · title · P1 · `major_incident_state` · stage stepper (Detected → Qualifying → Declared → Mobilising → Investigating → Mitigating → Monitoring → Resolved → PIR) · SLA timers · Commander chip · **Pause / Take over / Hand back**.

**Left: situation**
- **Impact map** (React Flow from the PDI CMDB): business service → app → DB/host, plus dependencies such as DNS. The root-cause CI pulses once identified; impacted services shaded; ruled-out CIs greyed with a "ruled out" tag.
- **Live service health:** small sparklines for the scenario's key signals, e.g. S3: SAP order success ratio, dialog WP utilisation, enqueue lock waits, CPI failures, Salesforce backlog. You can watch recovery happen.
- **Alerts:** storm count → correlated clusters; noise suppressed; red herring flagged.
- **Linked records:** child user incidents (PDI), emails, the culprit CHG, the emergency CHG, PRB after PIR.

**Centre: the story**
- **Unified timeline** of all events with actor avatar (agent per LOB / Runbook agent / human / system), business time, summary, and **evidence chips**: alert, metric (opens a chart), log line (Loki), CHG, knowledge doc (opens RB/KE in the Knowledge viewer), **memory** (opens the memory item), trace.
- Filters: All · Agents · Humans · Runbooks · Comms · Approvals · Alerts · Policy.
- **Reasoning drawer** per agent step: *Observed → Hypothesis → Evidence → Confidence → Next step*. Structured, not raw chain-of-thought.

**Right: action**
- **LOB lanes** (only engaged LOBs): status (Engaged / Investigating / Ruled out / Root cause / Fixing), top hypothesis + confidence, assigned human (on-call), last update.
- **Runbook panel:** the selected runbook (ID, title, link), diagnostic steps with ✓ and a one-line result, remediation steps with tier badges and state (proposed / awaiting approval / running / done / failed), verify checks turning green.
- **Pending approvals:** tier, what/why/blast radius/rollback, emergency CHG number, escalation countdown, **Approve / Reject / Edit**.
- **Comms:** next update countdown, drafts awaiting approval, sent history by audience and channel.
- **Teams mirror:** live `#mi-war-room` content, including @mentions, A2A/Copilot questions (tagged "via Copilot") and agent replies.
- **Ask the agent:** grounded chat.

### 4.3 Approvals Inbox (`/approvals`)
- Pending / Decided / Expired tabs; filters by incident, tier, approver; time-to-decision; escalation path taken.
- Deep-link page `/approvals/:id?d=approve&t=…`: shows the full proposal; a confirm button applies the decision (never on GET); then "Decision recorded · workflow resumed · synced to ServiceNow".

### 4.4 Runbook Runs (`/runbooks`)
- List of executions: runbook ID, step, incident, approval ID, executor, start/end, result.
- **Live console** for a running step: streamed Ansible task output (from NATS `LAB`), then verify results with PromQL values.
- One click opens the runbook document, the playbook source (read-only) and the OPA decision.

### 4.5 Knowledge viewer (`/knowledge`)
- Semantic + keyword search over `knowledge/`; filters by type (RB/KE/PIR/SVC/ARCH/POL), service, LOB.
- Rendered doc with front-matter shown as a structured side panel (diagnostics, remediation with tiers, verify).
- "Used in incidents" list and the last 5 runs of this runbook with outcomes.

### 4.6 Past Major Incidents (`/history`) and Replay (`/history/:inc`)
- Table and semantic search over historical MIs (PDI + analytics); facets: service, LOB, root-cause category, SLA met, AI-assisted.
- **Replay:** the War Room in read-only mode with a **time scrubber**, reconstructed from the event log.
- **PIR tab:** timeline, 5-whys, actions with owner/due/status (overdue in red), link to the PDI problem record.

### 4.7 Insights (`/insights`)
- MTTR / MTTA / time-to-first-comms trends (24 months + demo runs); MIs by service and root-cause category; change-induced %; repeat incidents (e.g. ERP month-end).
- **AI contribution:** root causes first found by agents; runbook success rate; approvals accepted/rejected; decision latency; alerts suppressed; comms on time.
- Overdue PIR actions by LOB (feeds the long-running tracking jobs).

### 4.8 Durable Jobs (`/jobs`)
- Running workflows per incident in plain English: "Waiting for MIM Manager approval of A-004 (terminate batch sessions) · escalates to Head of IT Ops in 3 min"; "Next stakeholder update in 12 min"; "PIR action 'Cap batch threads at 8' · reminder in 2 days".
- "View in Temporal" links; a **survived restarts** counter (chaos demo).

### 4.9 Memory (`/memory`)
- **Review queue:** proposed memories (episodic / semantic / procedural / stakeholder) with provenance, PII-scrub result and expiry. **Approve / Edit & approve / Reject.**
- **Browse:** by service, CI, failure mode; usage counts.
- **Working memory (live):** Redis hot context for the open incident, with TTLs.

### 4.10 Governance (`/governance`)
- **Tool-call ledger:** agent identity, tool, tier, OPA decision + rule, approval ID, latency, trace.
- **Denials highlighted.** Demo example: in S3 an LOB agent tries `execute_runbook` directly and OPA denies it ("only svc-executor with an approved action").
- **Separation of duties** view; **LLM usage** per agent (tokens, latency, model alias) from `llm_client` telemetry, plus your LiteLLM server's spend if you expose it.

### 4.11 Integrations (`/integrations`)
| Integration | Status | Controls |
|---|---|---|
| ServiceNow PDI | reachable, release, sync watermark, lag; adapter pdi/mock | **Fail over to mock**, Open MIM Workbench, Reseed, Reset demo records |
| Lab monitoring → OpsRamp format | alerts/min, Alertmanager status | **Fire alert**, **Upload alert JSON** |
| Lab services | Email / Internet / ERP health | (break/fix only in the Demo Panel) |
| Mail (mock) | inbox/outbox counts, Power Automate send on/off | **Inject email**, **drop `.eml`** |
| Teams | Workflows last post; outgoing webhook last call; tunnel | **Send test card** |
| Copilot Studio / A2A | last A2A call, caller | — |
| Your LiteLLM server | reachable, aliases present, mode | — |
| Platform | NATS, Temporal, Redis, Postgres, ContextForge, OPA, Keycloak, OpenBao | Grafana links |

**API activity log:** a live table of every connector call (time, connector, real/emulated, method, path, status, latency), e.g. `GET /api/v2/tenants/{t}/alerts/search`, `GET /basis/sm50/workprocesses`, `GET /api/v1/MessageProcessingLogs`, `PATCH /api/now/table/incident/{sys_id}`. It shows the audience the real endpoint names (file 06 §5).

Each manual trigger carries a note: *"Production (2027): OpsRamp webhook / Graph mail / Teams bot"*.

### 4.12 Agents (`/agents`)
Card per agent (Commander, ERP, Security, Network, Cloud, Runbook, Comms, Scribe/PIR, Chat, plus the non-LLM Executor): role, allowed tools, autonomy tier, assignments, last-30-days stats.

### 4.13 Demo Control Panel (`/demo`, presenter only; second screen or tablet)
- Scenario picker **S1 Email / S2 Internet / S3 ERP** → **Start** (runs `pre_state`, `labctl break`, timeline) · **Pause business clock** · speed slider · **Reset**.
- Injectors: exec email, user-reported incident, extra noise alert.
- Chaos: kill worker / restart worker; PDI → mock failover.
- Modes: `LLM_MODE`, `TEAMS_MODE`, `ITSM_ADAPTER`.
- Ground truth (presenter only): injected fault, expected root cause, expected runbook.

---

### 4.14 Major Incident Summary panel *(v0.5)*
- A **Summary** tab in the War Room and a card on the Executive Overview: the latest version, variant switch (**Exec / Full / Handover / Closure**), version history with **"changed since vN"** highlighting, and a "generated at · next refresh" label.
- Every sentence has hover provenance (event IDs).
- Buttons: **Refresh now**, **Copy for email/Teams**, **Download (Markdown/PDF)**. "Attached to INC…" opens the PDI attachment.

### 4.15 RCA workbench (`/rca/:inc`) *(v0.5)*
- **Evidence timeline** (alerts, changes, metrics windows, logs, actions) aligned on one axis, with the trigger and the moment of user impact marked.
- **Causal chain** graph (React Flow): trigger → mechanism → symptom → impact.
- **5-whys** panel; **fishbone** with contributing factors by category, each with evidence chips.
- **Recurrence** panel: similar past incidents and open/overdue problem actions (e.g. PRB0040012 #2).
- **CAPA table:** type, action, owner group, due date, linked change. Editable by the reviewer.
- Confidence, open questions, and a **review bar** (Approve preliminary / Request changes / Approve final). Approval writes the PDI problem and problem tasks.

## 5. Real-time and data contracts
| Need | Source | Transport |
|---|---|---|
| Timeline events | `mim.event` | SSE `/stream/incidents/:inc` (backfill + live, Redis pub/sub fan-out) |
| Incident state, pending approvals | Temporal queries | REST `/api/incidents/:inc/state` |
| Records | PDI (or mock) through API | REST |
| Service health sparklines | Prometheus | REST `/api/metrics/query` (server-side PromQL allow-list) |
| Runbook output | NATS `LAB` | SSE `/stream/runbooks/:run` |
| Approvals / overrides | API → Temporal signal | POST |
| Knowledge, history, memory search | pgvector | REST |
| Jobs | Temporal visibility API | REST |

## 5b. Scale, guidance and AI usage (added)

* Incidents lists sort by **Opened** (default newest first), stage, owner and number; search keeps the caret; *My MIs*
  includes unowned MIs the user acted on, resolved ones for 30 days.
* Dashboard shows a stage × priority matrix when more than 6 MIs run; each count opens the filtered list.
* MI workspace: **Focus mode** (⛶ / F / Esc), **AI usage** tab; war-room people grouped by team and searchable, messages paged.
* Role-based welcome, **?** help on every page, activity ticker scope (smart / all / mine / key / off).
* **My AI usage** (profile menu) and **Admin → AI usage**. Details: [docs/15](15_Enterprise_Scale_and_UX.md).

## 6. Visual design
- **Projector-first:** 1920×1080; body ≥ 14 px; light theme default.
- **Colour encodes meaning only:** severity, health, agent vs human.
- **Agents vs humans** always distinguishable (agent icon + "AI" tag; human initials).
- **Every agent claim has an evidence chip.** Every write action shows its approval and policy decision.
- **Purposeful motion only:** root-cause pulse, new timeline items, countdowns, sparkline recovery.
- **Stack:** Next.js + TypeScript + Tailwind + shadcn/ui + React Query + React Flow + Recharts; auth via Keycloak OIDC (`next-auth` Keycloak provider).

## 7. Acceptance criteria
| ID | Criterion |
|---|---|
| UI-01 | New event visible within 1 s of being written |
| UI-02 | Approval decided in Teams or PDI reflected within 2 s / 12 s, and vice versa |
| UI-03 | Impact map highlights the scenario's `ground_truth.root_cause_ci` and impacted services |
| UI-04 | Replay reconstructs state at any timestamp from the event log alone |
| UI-05 | After a worker kill/restart: no timeline gaps or duplicates; Jobs shows resumed workflows |
| UI-06 | Role switch to `elt_viewer` hides approve buttons and technical log detail |
| UI-07 | Readable from the back of a meeting room (projector test) |
| UI-08 | Full reset returns every screen to a clean pre-demo state |
| UI-09 | Runbook console streams playbook output live and shows verify checks turning green |
| UI-11 | Summary refreshes within 30 s of a stage change and shows a diff against the previous version |
| UI-13 | Both sign-in paths work: Entra ID (via Keycloak broker) and local account; roles apply identically; `AUTH_ENTRA_ENABLED=false` hides the Microsoft button |
| UI-14 | "Reduced intelligence mode" banner appears within 10 s of the LLM breaker opening (file 11) |
| UI-12 | Approving an RCA writes the problem and problem tasks to the PDI and updates the view from the PDI response |
| UI-10 | Every PDI-backed record opens the correct record in the PDI (MIM Workbench for MIs) |

---

## 8. ELT demo walkthrough (hero: S3 ERP service down, about 16–18 min)

**Before the room fills:**
- PDI logged in (same morning); MIM Workbench tab open as `priya.nair`.
- MI Cockpit Executive Overview on the main screen; Teams `#mi-war-room` on the second screen.
- Temporal UI and Grafana tabs ready; Demo Panel on a tablet.
- `LLM_MODE=replay`, `TEAMS_MODE=both`, `ITSM_ADAPTER=pdi`, `DEMO_SPEED=30`; backup video ready.

| # | Time | Presenter does | ELT sees | Message |
|---|---|---|---|---|
| 0 | 0:00 | Frames today's pain: slow mobilisation, inconsistent comms, repeat incidents | Executive Overview, all green; "before AI" metrics | Every P1 minute costs revenue and trust |
| 1 | 1:00 | Demo Panel → **Start S3 (ERP)**: "It's month-end; the SAP billing job ZBILL_MONTHEND was changed yesterday" | ERP tile turns red; order-success sparkline drops; alerts → "57 alerts → 1 incident"; user incidents start arriving in ServiceNow | Agents cut the noise to one incident |
| 2 | 2:30 | Opens the War Room | Impact map: SAP S/4HANA Order-to-Cash → sap-s4-prd → sap-s4-db-prd, with Salesforce → CPI iFlow feeding in; business impact line; a P1 auto-created in ServiceNow (show the PDI tab) | Business impact in business terms, in the real ITSM |
| 3 | 3:30 | The agent sets **Proposed** in ServiceNow. Presenter **accepts in the real MIM Workbench** | MI Cockpit → DECLARED; Teams war-room post; ERP + Cloud on-call engaged; first stakeholder draft ready | AI proposes, a human decides, in the tool you'll own in 2027 |
| 4 | 5:00 | Narrates the lanes | Cloud agent: "DB host CPU is a symptom, not the cause". Network ruled out. The ERP agent reads Dynatrace, AppDynamics and Splunk on the SAP and Salesforce services: Salesforce is healthy, so the problem is downstream in SAP. The Context agent has already flagged CHG0031902 (ended 20 h before). **Runbook agent** runs RB-SAP-002 diagnostics ✓✓✓✓: SM50 shows 20/20 dialog WPs busy, SM12 shows 1,840 VBAK locks owned by ZBILL_MONTHEND, SM37 shows the job running with 32 tasks, and CPI logs show HTTP 503; links **CHG0031902**. **Memory chip:** "Repeat of INC0009120; PIR action #2 overdue" | Evidence-based diagnosis that learns from history, and spots repeat failures |
| 4b | 6:15 | Points at the portfolio | A **P2 "Salesforce orders not syncing to SAP"** raised by Sales Ops is **auto-linked as a child** of the SAP MI. Demo Panel → start **S1 Email as P2**: it runs in watch mode and, once impact passes 500 users, the agent proposes upgrading it to an MI | Many incidents at once, without duplicate MIs |
| 5 | 7:00 | CFO email arrives: "ETA? Extend the close?" | Comms agent drafts the reply with an ETA *range* and business impact; presenter approves; it appears in the outbox and `#mi-exec-updates` | Consistent, approved leadership comms within minutes |
| 6 | 8:30 | **Tier-3 approval** "Cancel job ZBILL_MONTHEND" + emergency CHG auto-raised. Presenter **waits** | Escalation countdown → reminder → escalation shown on the timeline | Durable SLAs: nothing falls through the cracks |
| 7 | 9:30 | **Chaos:** kill the agent worker, then cut the LLM connection (CX3, file 11): the Cockpit shows **reduced intelligence mode** and Laya + rules keep coordinating | Worker offline; Temporal UI shows the workflow waiting; worker returns and resumes exactly; no duplicate posts | Built to survive failure |
| 8 | 10:30 | Co-presenter approves from **Teams** (`@MIM-Agent approve A-004`) or the card | **Runbook console** streams the Ansible output: cancel ZBILL_MONTHEND → restart dialog WPs → reschedule the job at 22:00 → replay the Salesforce backlog via CPI; **verify checks turn green**; order-success sparkline recovers | It really fixes things, safely, with approval and rollback |
| 9 | 12:00 | Shows `/governance` | Ledger: every tool call with OPA decisions; a highlighted **denial** (an LOB agent tried to execute directly) | Guardrails are real and auditable |
| 10 | 13:00 | Incident resolves; shows the **closure summary**, then opens the **RCA workbench** | Preliminary RCA: evidence timeline, causal chain, 5-whys, fishbone (change, process: overdue PIR action, monitoring, capacity), CAPA with owners. Presenter approves → PDI problem + problem tasks created; PIR draft assembled from it; PDI problem updated; overdue action flagged; action-tracking jobs on `/jobs`; **memory proposals** waiting in `/memory` → presenter approves one | Learning loop, with humans curating what the AI remembers |
| 11 | 14:30 | `/insights` before vs with AI; *(optional)* Copilot in Teams: "What was today's ERP outage?" → answer via A2A | Mobilisation, comms and MTTR deltas (synthetic) | What this could mean at scale |
| 12 | 15:30 | Close: roadmap (prototype → ServiceNow 2027 → AgentCore) | — | Clear, low-risk path to production |

**Q&A fallback moves:**
- **"Is it scripted?"** → switch `LLM_MODE=live` and run **S2 (Internet)** fast. Show the bad DNS change being found and rolled back after approval. Ask a free-form question in Teams.
- **"What if the agent is wrong?"** → reject R2; the Commander proposes the alternative (pause batch + restart workers only).
- **"What about email?"** → run **S1**. The Security agent rules out a phishing block from SMTP reject codes, and the spool runbook clears the backlog.
- **"What's real and what's simulated?"** → `/integrations`: ServiceNow and Teams real; services real but in a lab; OpsRamp format real, fed by lab monitoring; mail mock.
- **"How do you trace a decision?"** → trace icon → Jaeger end-to-end.

**Presenter golden rules:** never wait on a spinner; pause the business clock while talking; keep the backup video one click away.

---

## 9. Build order (within build step B18, file 04)
1. SSE timeline + War Room header + Keycloak login
2. Impact map, LOB lanes, evidence/memory chips, service-health sparklines
3. Approvals inbox + deep links; Runbook panel + Runbook Runs console
4. Comms, Teams mirror, overrides, Governance ledger
5. Integrations + Demo Panel; Knowledge viewer; Memory
6. Executive Overview, History + Replay + PIR, Jobs, Insights, Agents
7. Projector test, reset and failover drills
