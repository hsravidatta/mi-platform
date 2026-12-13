# 14 · Teams, integrations, agents and the workflow

| | |
|---|---|
| Version | 0.10 · December 2026 |
| Read with | `12` (configuration), `07` (A2A), `13` (stack) |

This document covers:

1. **Teams per MI**: one war-room channel with its meeting (created by ServiceNow), an exec channel the MIM manager
   pastes, and everything posted or read with the MIM manager's own Microsoft 365 token.
2. **The integrations**: ServiceNow (four modules), OpsRamp, Dynatrace, Splunk, AppDynamics and Microsoft Teams.
3. **The agents**: what each does, the new **Context agent** and **Comms agent**, and registering agents hosted elsewhere.
4. **The workflow**: how agents are called, the update cadence, and who can edit it.
5. **White-labelling**.

---

## 1. Teams per major incident

### 1.1 One war-room channel, one exec channel

```
ServiceNow MI accepted ──► ServiceNow creates the MI's WAR-ROOM CHANNEL and schedules a MEETING in it
        │                    (links on the incident: u_teams_warroom_url, u_teams_meeting_url)
        ▼
MI Cockpit binds the MI to the channel and its meeting (also found from the invite posted in the channel)
        │   EXEC CHANNEL: the executive-leadership channel the MIM team keeps. The MIM manager pastes its link on
        │   the MI (Teams channels tab) or Admin sets a default; ServiceNow does not create it.
        ▼
Microsoft Graph, as the MIM manager (delegated token, stored encrypted, refreshed automatically)
   out:  agent findings, approvals, approved war-room updates ─► war-room channel
         approved exec updates, resolution, RCA link           ─► exec channel   (+ ServiceNow work note)
   in:   messages in the war-room channel ─► Cockpit war room (Scribe tags decisions, impact, questions)
         the meeting's transcript, after the meeting ends ─► war room ─► Summary, Comms updates, RCA
```

There is no separate bridge: SMEs and the MIM manager talk and meet in the same war-room channel.

- **Whose token:** for each MI, the person who bound the channel, then the declaration approver, then any MIM manager
  with a connected Microsoft 365 account. Posts appear under that person's name.
- **Signing in:** with Entra ID sign-in and *Ask for Teams permissions at Cockpit sign-in* on, nothing extra is
  needed. Otherwise **Connect Microsoft 365** in the profile menu or on the MI (with an optional work email).
- **Outbox:** every post goes to `mi_teams_outbox`; `TeamsSyncWorkflow` (every 10 s) sends it (Graph first, then the
  fallback webhook), reads new channel messages and fetches transcripts. A Teams outage never blocks the MI.
- **Transcripts:** Microsoft only makes a meeting transcript available **after the meeting ends**, and not for
  meetings in **private** channels: use standard (or shared) channels for war rooms. During the meeting the Cockpit
  works from the channel chat. Without the admin-consented permission, upload the transcript (.vtt, .docx, .txt) on
  the MI's Teams channels tab.

### 1.2 Permissions (delegated, Microsoft Graph)

| Permission | Used for | Consent |
|---|---|---|
| `User.Read`, `offline_access`, `openid`, `profile`, `email` | sign-in, refresh token, profile photo | user |
| `Team.ReadBasic.All`, `Channel.ReadBasic.All` | pick team/channel, show names | user |
| `ChannelMessage.Send` | **post to the war-room and exec channels** | user |
| `OnlineMeetings.Read` | find the war-room meeting from its join link | user |
| `ChannelMessage.Read.All` | read channel messages into the war room | **admin** |
| `OnlineMeetingTranscript.Read.All` | read the meeting transcript | **admin** |

Without admin consent, turn off *Read channel messages* and *Read war-room meeting transcripts* (Admin ▸
Integrations ▸ Microsoft Teams) and upload transcripts instead. The connecting person must be on the meeting invite
to read its transcript.

### 1.3 App registration (no client secret needed)

1. Redirect URI `https://<PUBLIC_BASE_URL>/auth/m365/callback` under *Mobile and desktop applications*, with
   **Allow public client flows = Yes** (PKCE; a secret is only sent if one is configured).
2. Add the delegated permissions above; ask an admin to grant consent for the two read permissions if wanted.
3. Admin ▸ Integrations ▸ Microsoft Teams: *Teams integration* = `live`; tenant and client ID under Sign-in (SSO);
   optionally the default exec channel link.

### 1.4 ServiceNow fields

Two string fields on `incident` (length 1000): `u_teams_warroom_url` and `u_teams_meeting_url`, filled by your Teams
integration flow when it creates the war-room channel and schedules its meeting. Other names: change them under
Admin ▸ Integrations ▸ Microsoft Teams. If the meeting field is empty, the meeting is taken from its invite in the
channel.

### 1.5 Emulator mode (default)

`M365_MODE=emulator` runs a Graph emulator on **8600** (token endpoint, teams, channels, messages, meetings,
transcripts, profile photos). On acceptance, the ServiceNow emulator creates the war-room channel and its meeting;
a standing *MI Exec Updates* channel stands in for the exec channel. Scenario SMEs talk in the channel and a meeting
transcript is published.

---

## 2. Integrations

All under **Admin ▸ Integrations**, one tab each, with *Configuration* and *Test & health*. Each can carry your own
**alias** (e.g. ServiceNow = IRIS). LiteLLM (AI models) and the demo lab are under **Platform**.

| Integration | Used for | Account it needs |
|---|---|---|
| **ServiceNow** · Major Incident Management | intake (P1s, MIM Workbench proposed/accepted), declaration, resolution, work notes | one integration user (Basic auth) |
| · Change Management | changes on the impacted CIs (Context agent); changes linked to an MI (read only) | read `change_request` |
| · Problem Management | open problems / known errors; the RCA problem record | read/create `problem` |
| · ITOM (CMDB + Event Management) | CMDB relationships; ITOM Health alerts (`em_alert`) | `cmdb_read`, `evt_mgmt_user` |
| **OpsRamp** | the alert hub (SolarWinds, AWS CloudWatch, Azure Monitor data arrive here) | API integration (client ID/secret) |
| **Dynatrace** | problems with their root-cause entity; host entities | API token: `problems.read`, `entities.read` |
| **Splunk** | log searches on the impacted hosts and apps | authentication token with search rights (port 8089) |
| **AppDynamics** | health-rule violations on applications and tiers | OAuth API client with a read-only role |
| **Microsoft Teams** | §1 | delegated Graph permissions |

ServiceNow modules can be switched off individually; the test checks each module's table with the integration user.
SolarWinds is no longer called directly: its data reaches the platform through OpsRamp. The SAP and Salesforce/CPI
"systems" in the demo are a **demo lab** (simulated backends for the scenarios), not integrations. In a real estate
the ERP agent works from Dynatrace, AppDynamics and Splunk, and reads SAP internals only where it can.

Emulators (no external system needed): ServiceNow :8100, OpsRamp :8200, Teams/Graph :8600, and Dynatrace + AppDynamics +
Splunk on **:8700** (`/dynatrace`, `/appd`, `/splunk`), all with the real API paths and auth. The observability
emulator derives its data from the same alerts the scenarios raise, so every source agrees.

---

## 3. Agents

### 3.1 Platform agents

| Agent | What it does |
|---|---|
| **MI intake agent** | Watches ServiceNow (changes every 5 s, open MIs every minute), starts one workflow per MI |
| **Context agent** (new) | Builds the MI's **context pack**: CMDB impact (two hops, plus the application's other dependencies), changes on those CIs in the 72 h before (flags those implemented or ended within 48 h, and emergency changes; ignores changes raised after the incident or by the platform itself), open problems / known errors, alerts from OpsRamp, ServiceNow ITOM, Dynatrace and AppDynamics on the scope, Splunk errors on the hosts, similar past MIs and knowledge. Refreshed every 10 minutes. Shown on the MI's **Context** tab; sent to every investigating agent in its A2A request; cited in the RCA. |
| **MI Commander** | Triages **from the context pack**, recommends declaring, picks investigating agents, merges findings |
| **Summary agent** | Versioned summary of the facts at each stage |
| **Comms agent** (new) | The war-room and executive updates, §4.2 |
| **Runbook agent**, **Executor** | Matching runbook and diagnostics; only the Executor runs approved steps — through **AWX** job templates for host actions (four checks, dry run before approval, canary and batches, verify, rollback: docs/16), or the built-in executor for lab and SaaS API actions |
| **Scribe**, **RCA agent** | War-room tagging; post-incident report, fishbone and upload to the problem record |
| **War-room Action agent** (new) | Reads every war-room message (Cockpit and Teams) and proposes the next step to the MI owner: *resolve* ("service restarted, ticket can be closed", "users confirm it works"), *Monitoring* ("rolled back, watching"), a *remediation action* ("can someone restart…"), an *update* ("send an update to leadership"), *bring in a team* ("we need a DBA"). Negations and questions ("not resolved yet", "should we close?") are ignored. One open proposal per kind; shown on the MI and in the full-screen chat; acknowledged in the war room. **Nothing happens until the owner (or a resolver / admin) confirms**, except moving to Monitoring when Admin → Agent behaviour allows it. |

Why a separate Context agent: the intake agent stays thin (detect and route), the Commander only decides, the
lookups happen once per MI instead of in every agent, and ServiceNow read access sits with one agent.

### 3.2 Investigating agents (A2A, own repos)

| Agent | Called when the incident mentions… | Reads (tools) |
|---|---|---|
| **ERP** (SAP + Salesforce) | sap, s4, erp, sfdc, salesforce, cpi, order | Dynatrace problems, AppDynamics violations, Splunk errors on SAP/CPI hosts; SAP work processes, locks, jobs, dumps and CPI/Salesforce queues where reachable; recent changes |
| **Network** | dns, proxy, wan, firewall, switch, router, vpn · every P1 | OpsRamp network alerts (incl. SolarWinds), ServiceNow ITOM alerts on network CIs, Dynatrace problems with a network root cause, changes, CMDB |
| **Security** | security, edr, phish, ransom, iam, login · every P1 | OpsRamp and ITOM security alerts, Splunk authentication failures and denials |
| **Cloud** | vm-, host, aws, azure, k8s, linux · every P1 | OpsRamp host alerts (CloudWatch, Azure Monitor), Dynatrace resource problems, AppDynamics node health |

All read-only; each gets the context pack (changes, problems, Dynatrace problems) with its request.

### 3.3 Registering a new agent (hosted anywhere)

Any service that speaks **A2A** can be registered:

- an agent card at `<url>/.well-known/agent-card.json`
- JSON-RPC `message/send`

Steps:
1. Admin ▸ Agents ▸ **Agent registry** ▸ *Register an agent*.
2. Paste the URL and select **Read agent card**. Name, description and functions are filled from the card.
3. Set:
   - **Triggers**: keywords, services, *every P1*, *every MI*.
   - **Tools it may use**: its allow-list.
   - **Timeout**.
4. Select **Register**. Two keys are shown **once**:
   - `X-API-Key`: the platform sends it on every A2A call. The agent must check it.
   - `X-Agent-Key`: the agent sends it to `POST <platform>/tools/<tool>`. The tool gateway enforces the allow-list and records every call (Governance page).
5. **Test** calls the card and a sample investigation. **New keys** rotates both keys.

The reply contract is the one the four repos use. It returns a list of findings, each with these fields:
- `verdict`: `root_cause`, `contributing` or `ruled_out`
- `confidence`
- `summary`
- `evidence[]`
- `remediation[]`: optional runbook steps for the Runbook agent

`mi-agent-network` is a small working template to copy.

### 3.4 How agents are called

1. **Context**: the Context agent builds the pack.
2. **Triage**: the MI Commander reads it and selects agents whose triggers match **and** which are enabled in the
   active workflow (reason stored, e.g. "matched sap, s4" or "rule-out on every P1").
3. **Investigate**: the selected agents run in parallel over A2A with the Runbook agent's diagnostics.
4. **Merge**, then **Remediate**: each step approved; the Executor runs it.

Each MI's **Agents ▸ Workflow run** tab shows the selection reasons, every A2A call and every tool call.

---

## 4. The workflow

### 4.1 Editing

- **Workflow** (top nav) shows the MI workflow left to right with the active agents; everyone can see it.
- Admins and roles with **workflow_admin** can **Edit**: declaration tier and escalation ladder; War room, Summary,
  Comms and RCA steps on/off; which agents take part; Runbook agent; the quiet period; and
  the **update cadence** (§4.2).
- Locked steps (intake, Context, triage, merge) can't be changed. Human approval of declaration and of each
  remediation step is always required. Each save is a new version; a running MI keeps the version it started with
  (the update cadence applies to running MIs too).

### 4.2 Updates to the war room and executive leadership (Comms agent)

| When | What |
|---|---|
| Declaration | **Initial notification**, due within **15 min** |
| Then | a new update every **30 min**, or at the next **milestone**, whichever comes first: cause identified, fix approved, fix applied, service recovering |
| Resolution | **Final update** |
| Any time | **Post update now** (MI owner or any MIM manager) |

Each update is a draft with two texts from the same facts: a **technical** war-room update (status, current
understanding with confidence, what's ruled out, changes worth a look, signals per source, done / in flight,
decisions, open questions, next update time) and a **business** exec update (status, impacted services, business
impact in numbers, cause in one sentence, next steps, expected restoration, next update time).

**Wording is fixed by templates** (Admin → Agents → **Message templates**), not written by the AI: war room and
executive channel × *MI declared*, *Update*, *Resolved*, plus the executive *RCA draft* notice. Placeholders
(`{{cause}}`, `{{impact}}`, `{{next_update}}`… 34 of them) are filled from facts the platform computes; a line whose
placeholder is empty is left out, `{{name|text}}` falls back to *text*; unknown placeholders are refused on save.
Each template can be previewed against a real MI, switched off, or reset to the default. *Agent behaviour → AI
rewrites the executive update* (off by default) lets the AI polish the executive text, keeping numbers and names.

- The **MI owner approves** on the MI's **Communications ▸ Updates** tab, and may **edit** either text, untick a channel,
  **Regenerate** from the latest facts or **Discard**. With no owner, a MIM manager may approve (and becomes owner).
  Viewers can read drafts, not post them.
- **Approve & post**: war-room text → war-room channel; exec text → exec channel and a ServiceNow work note. Missing
  exec channel: the war-room part is posted and the page asks for the exec link.
- A banner on the MI shows *Update ready for approval · due …*; when it's overdue the owner is reminded in the timeline.
- A milestone arriving while the owner is editing a draft never overwrites the edit; the draft is marked
  *newer information available*.
- Nothing is posted without a human unless the workflow sets **Auto-post after N min** (default 0 = never).
- Times in updates use **Admin ▸ General ▸ Time zone for update times** (e.g. Asia/Kolkata).

---

### 4.3 When the agents can't fix it
If no runbook matches, or the agents' fix does not pass verification, the workflow records *remediation failed* and
waits for people: engineers lead the fix in the war room and the MIM Manager presses **Mark resolved** (primary
button) with what fixed it. **Mark resolved** is available at any point after declaration: if agents are still
working, the platform stops the workflow, withdraws pending approvals, records an *override* event and resolves the
MI directly; the RCA follows as usual. (Running workflows keep their old behaviour through a Temporal patch,
`verify-fail-manual-v1`.)

### 4.2a Questions to @mi in the war room
A war-room message to `@mi` that is a question (ends with `?`, or starts with how/what/where/why/which/kb/find/search)
and is not about the MI's own status is answered by the Scribe agent from knowledge (the RAG agent — docs/16 §8), with numbered sources. Off with `kn_in_qa`.

### 4.3a MI ownership: handover, request, take-over
| How | Who | What happens |
|---|---|---|
| **Take** | anyone who may own MIs | only when nobody owns it |
| **Hand over…** | the owner (admins too) | delegates at once with a note; the new owner is told |
| **Request ownership…** | anyone who may own MIs | the owner gets an Allow / Decline prompt in the Cockpit (and on the MI) |
| **Take over…** | a MIM manager whose request got no answer within *Owner's time to answer* (default 10 min); admins at any time | with a reason; the previous owner is told |
| **Reassign…** | MIM managers, admins | a reason is required when it replaces an owner |
| **Release** | the owner; MIM managers with a reason | |
| automatic | — | declaring or resolving an unowned MI makes you its owner |

Every change is a row in `mi_owner_change` (from, to, how, by, reason, request, impersonator), an `owner_changed`
event on the timeline and a ServiceNow work note; requests are in `mi_owner_request`. The MI's **History** button and
Admin → Access → **MI ownership** list them. Ownership changes count as decisions while impersonating.

### 4.4 Impersonation ("act as another user")
For demos of several personas and for support. Admin → Access → **Impersonation**:

| Setting | Meaning | Default |
|---|---|---|
| Allow impersonation | master switch | **off** |
| Who may impersonate | admin logins; empty = every admin | empty |
| Whom | `non_admins` · `demo_users` (local accounts) · `all` | non_admins |
| Consent | `consent` (the person accepts in the Cockpit within 10 min, unless they pre-consented in their profile) · `notify` · `none` | consent |
| Maximum duration | minutes; the session then returns to the admin's own identity | 30 |
| Allow decisions | approve / reject / declare / resolve / post updates while impersonating | **off** |

Microsoft 365 connect, Teams channel binding and e-mail sharing are always blocked while impersonating. An orange
banner shows on every page with **Stop**. Traceability: timeline events (`mi_event.impersonator`, summary suffix
"[X — impersonated by Y]"), war-room messages (`impersonator`, shown as *by Y*), approvals (`decided_via`) and the
settings audit (`impersonator`) all carry the impersonator; every request, consent, start and end is in
`mi_impersonation` and listed on the admin page.

## 5. White-labelling

Admin ▸ Platform ▸ **General & branding**: product name, *Show the name next to the logo*, and a logo for the
**dark** and the **light** theme (PNG, JPEG, WebP or SVG, up to 1 MB; about 30 px high). The logo replaces the MI
mark at the top left and on the sign-in page; the name is used in the browser tab. Logos are served at
`/brand/logo/<dark|light>` with a script-blocking Content-Security-Policy.

## 6. API summary

| Method | Path | Who |
|---|---|---|
| GET/PUT/DELETE | `/api/mi/{n}/teams` (PUT `{purpose: warroom\|exec\|meeting, link}`), POST `/teams/sync`, `/teams/test`, `/transcript` | war-room posters |
| GET | `/api/mi/{n}/context` · POST `/api/mi/{n}/context/refresh` | all · war-room posters |
| GET | `/api/mi/{n}/comms` (drafts, history, cadence, your rights) | all |
| POST | `/api/mi/{n}/comms/new` | MI owner, MIM managers |
| POST | `/api/comms/{id}/post` (`warroom_text`, `exec_text`, `channels`), `/save`, `/regenerate`, `/discard` | MI owner (or a MIM manager when unowned), admins |
| GET | `/api/agents/registry`, `/api/mi/{n}/trace` | all |
| POST/PATCH/DELETE | `/api/admin/agents…` | admin |
| GET / PUT | `/api/workflow` | all / admin or workflow_admin |
| GET | `/api/brand`, `/brand/logo/{mode}` · POST/DELETE `/api/admin/brand/logo/{mode}` | anyone · admin |

### Checking that Teams posting works
- Setting a war-room or exec channel (paste the link or *Pick from my teams*) immediately posts a short
  "this channel is now connected" note and tells you whether it arrived; each channel has **Send test message**.
- If posts fail, the MI's *Teams channels* tab shows a banner with the cause in plain words (nobody connected who can
  post, not a member of the team / consent missing (403), channel not found (404), sign-in expired (401), throttling)
  and the raw Graph error; *Sent to Teams* lists every post with its result.
- Who posts: whoever set the channel, else the **MI owner**, else the MIM manager who declared it, else any connected
  MIM manager — each with their own Microsoft 365 connection (`ChannelMessage.Send`).
- **Diagnose** (on a failed post, or the Teams tab banner) checks one by one with the poster's own sign-in: Microsoft 365
  mode (a real channel link while in *emulator* mode is refused when you paste it — the usual cause of HTTP 404),
  poster, **tenant** of the link vs the poster's tenant, **team** (`GET /teams/{groupId}`), **membership**
  (`/me/joinedTeams`), **channel** (`GET /teams/{id}/channels/{id}`, standard/private/shared). A link to the *team*
  instead of the channel is refused with an explanation.
- Nothing is posted for an MI until it has a channel: with a real ServiceNow that doesn't fill
  `u_teams_warroom_url`, paste the channel link on the MI.
