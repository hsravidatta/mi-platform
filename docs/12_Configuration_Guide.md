# 12 · Configuration guide: what you set, where, and why

Everything runs with synthetic data and **no configuration** beyond `make bootstrap`. This guide covers what you
set when you connect real things: ServiceNow, Teams (war room and exec channel), the agents, the on-call roster,
LiteLLM and sign-in. Every item says whether it needs an **admin** (most don't).

> **Since v0.8 most of this is done in the MI Cockpit: Admin** (sign in as `admin` or `priya.nair`):
> Connections (ServiceNow, OpsRamp, LiteLLM, Teams, Salesforce) with **Test connection**, Health, Sign-in (SSO and
> role mapping), Users, Roles, Network (proxy, CA certificates) and an Audit log. Values saved there override `.env`,
> secrets are encrypted in the database, and changes apply within about 10 seconds without a restart. `.env` and
> `config/access.yaml` remain the **initial** values (and the fallback). See §9 and §10.

## 0. Checklist

| # | What | Where | Admin needed? | Required for |
|---|---|---|---|---|
| 1 | ServiceNow developer instance (PDI) URL, user, password | `.env`: `ITSM_ADAPTER`, `SNOW_*` | No (you own the PDI) | Real ServiceNow instead of the emulator |
| 2 | Fields `u_external_id`, `u_open_actions` on the PDI | ServiceNow Studio / Dictionary | No (PDI admin is you) | Idempotent seeding, problem actions |
| 3 | Teams team + 2 channels: *MI War Room*, *MI Exec Updates* | Teams | No (you can create teams/channels) | Cards, war-room capture |
| 3a | **Teams via Microsoft 365 (recommended):** redirect URI `/auth/m365/callback`, delegated Graph permissions, `M365_MODE=live` | Entra app registration + Admin ▸ Teams | Posting: no. Reading channel messages / transcripts: **admin consent** | Per-MI war-room and exec channels, reading replies and transcripts (docs/14 §1) |
| 3b | ServiceNow fields `u_teams_warroom_url`, `u_teams_meeting_url` (your Teams flow fills them when it creates the war-room channel and schedules its meeting) | ServiceNow Dictionary | No (PDI) | Auto-binding each MI to its war-room channel and meeting |
| 3c | The executive-leadership channel's link | Admin ▸ Integrations ▸ Microsoft Teams (default), or per MI on its Teams channels tab | No | Approved exec updates |
| 4 | *Fallback:* 2 Workflows webhook URLs, trigger *Who can trigger* = **Anyone** | Admin ▸ Teams or `.env`: `TEAMS_WORKFLOW_URL_WARROOM`, `TEAMS_WORKFLOW_URL_EXEC` | No | Cards when no M365 token is connected |
| 4a | ServiceNow modules: roles for Change (`change_request`), Problem (`problem`), ITOM (`cmdb_read`, `evt_mgmt_user` for `em_alert`) on the integration user | ServiceNow | PDI admin is you | Context agent and linked changes (read), problem records (docs/14 §2) |
| 4b | Dynatrace API token · Splunk token · AppDynamics API client | Admin ▸ Integrations or `.env` (`DYNATRACE_*`, `SPLUNK_*`, `APPD_*`) | Read-only accounts in each tool | Context and investigating agents |
| 5 | Outgoing webhook "MI" in each team + its security token | Admin → Integrations → Teams or `.env`: `TEAMS_OUTGOING_HMAC_WARROOM`, `TEAMS_OUTGOING_HMAC_EXEC`, `PUBLIC_BASE_URL` (`TEAMS_APPROVERS` only for exceptions) | No (team owner), if your tenant allows outgoing webhooks | `@MI` commands and war-room capture from Teams |
| 6 | Public HTTPS URL for the outgoing webhook | tunnel or reverse proxy with a trusted certificate | Depends on your network | Teams → MI platform calls |
| 7 | On-call roster | `knowledge/oncall/roster.yaml` | No | Who is invited to each war room |
| 9 | Agent endpoints and keys | `.env` (generated) + `docker-compose.yml` | No | LOB agents over A2A |
| 10 | LiteLLM | `.env`: `LLM_MODE`, `LITELLM_*` | No | LLM wording (rules work without it) |
| 11 | People, roles, Entra ID mapping | `config/access.yaml`; `.env`: `COCKPIT_USERS`, `AUTH_ENTRA_ENABLED`, `ENTRA_*` | Entra: the app registration may need an admin | Sign-in and approvals |

After any `.env` change: `docker compose up -d` (Compose recreates the services whose settings changed).

---

## 1. ServiceNow (personal developer instance)

1. Get a PDI at developer.servicenow.com. Note the instance URL (`https://devNNNNNN.service-now.com`) and the
   `admin` password.
2. **Activate the Major Incident Management plugin** (*System Definition → Plugins*, search "Major Incident
   Management"). It adds `major_incident_state` to `incident`, and the MIM workbench.
3. **Create an integration user** `mi.integration` with roles `itil`, `major_incident_manager` and
   `problem_manager`. Tick *Web service access only*. The platform uses Basic auth on the Table API, so no OAuth
   application (client ID/secret) is needed.
4. **Add two fields** (*System Definition → Tables*):
   - `u_external_id` (String 100) on `task` (inherited by incident, problem, change_request), on `cmdb_ci`
     (inherited by every CI class and `cmdb_ci_service`) and on `cmdb_rel_ci`. The seed uses it to stay idempotent.
     Without it, every `mi seed` creates duplicates.
   - `u_open_actions` (String 1000) on `problem`. The RCA agent writes the preventive actions there.
5. Set in `.env`:
   ```ini
   ITSM_ADAPTER=pdi
   SNOW_INSTANCE_URL=https://devNNNNNN.service-now.com
   SNOW_USER=mi.integration
   SNOW_PASSWORD=...
   COMPOSE_PROFILES=            # remove mock-itsm so the emulator doesn't start
   ```
6. `make preflight` checks that the PDI answers, then run `make up` and `docker compose exec api mi seed`.

**How each piece uses ServiceNow**

| Action | API call |
|---|---|
| Poll new/changed incidents (watermark) | `GET /api/now/table/incident?sysparm_query=sys_updated_on>=…^ORDERBYsys_updated_on` |
| Propose / declare MI | `PATCH /api/now/table/incident/{sys_id}` `major_incident_state=proposed/accepted` |
| Declare from ServiceNow instead of the Cockpit | set *Major incident state = Accepted* on the P1: intake signals the approval |
| Work notes (summary versions) | `PATCH …/incident/{sys_id}` `work_notes` |
| Link children | `PATCH …/incident/{child}` `parent_incident` |
| RCA problem record | `POST /api/now/table/problem` |
| Resolve parent + children | `PATCH …/incident/{sys_id}` `state=6`, `close_code`, `close_notes` |

**Known gap (milestone 2):** the seed writes CMDB relationships (`cmdb_rel_ci`) with CI *names*. The emulator
accepts names; a real instance expects sys_ids in `parent`/`child` and a relationship-type reference. On a PDI,
either create the few relationships by hand (*CI Relationship Editor*) or wait for the seed's lookup step.

### 1.1 How major incidents are picked up from ServiceNow (MI intake agent)

The **MI intake agent** (Agents page; Temporal workflow `itsm-sync` + the intake router) reads ServiceNow; nothing
needs to be pushed from ServiceNow:

| Read | How often | What |
|---|---|---|
| Changes | every 5 s | every incident with `sys_updated_on` after the watermark (raw UTC, 2 minutes of overlap) |
| **Major-incident sweep** | every minute and at start-up | every incident matching *Which incidents are major incidents* (Admin ▸ Integrations ▸ ServiceNow). Default `active=true^major_incident_state=proposed^ORmajor_incident_state=accepted^NQactive=true^priority=1`: open P1s **and** anything proposed or accepted in the MIM Workbench, whatever its priority |

What happens to each incident:

| In ServiceNow | In the Cockpit |
|---|---|
| P1, or *proposed* in the MIM Workbench | MI workflow starts: triage, then the declaration approval (Cockpit, Teams or accepting it in ServiceNow) |
| **Accepted** in the MIM Workbench (any priority) | MI workflow starts **already declared** by that ServiceNow user: no second approval; war room, agents and comms start at once |
| Accepted / rejected while the Cockpit waits for the declaration | the pending declaration is approved / rejected |
| P2/P3 on the same CI or service as a running MI | linked as a child |
| Other P2 | watch mode |
| Rejected or watched in the Cockpit, later accepted in ServiceNow | reopened as a declared MI |

Because of the sweep, MIs that already existed before the platform started, P2s promoted in the MIM Workbench and
changes missed because of a time-zone mismatch on the integration user are still picked up within a minute.
If ServiceNow cannot be read (hibernating PDI, network, password), the agent keeps retrying with back-off instead
of stopping, and shows the error on the Agents page and in *Test & health* (steps **Major incidents query** and
**MI intake agent**). The Cockpit's demo **Reset** closes the demo MIs it was running in ServiceNow, so the sweep
doesn't bring them back.

**"MI intake agent has not polled yet" / "start-pollers not started".** The pollers are Temporal workflows
(`itsm-sync`, `opsramp-poll`, `health-check`, `teams-sync`). They are started by the one-shot `bootstrap` container
at `make up`, by every worker when it starts and every 5 minutes after, and by the **Start pollers** button (Admin ▸
Integrations ▸ ServiceNow ▸ Test & health, or on the MI intake agent's page). From the console:
`docker compose exec api mi start-pollers`. Why bootstrap didn't do it: `docker compose logs bootstrap` (before
0.9.2, a failed `mi seed`, for example a missing `u_external_id` field on the PDI, stopped it before the pollers).

**Incident numbers.** The Cockpit shows ServiceNow's own `number` for every incident (stored with its `sys_id` when
the incident is first read or created). *Test & health* step **Incident numbers match** reads the last 30 tracked
incidents back by `sys_id` and compares the numbers; on a PDI each MI also has **Open in ServiceNow ↗**.

**Resolution code.** When the platform resolves an incident it sets `close_code`. Newer ServiceNow releases use
*Solution provided*, older ones *Solved (Permanently)*; a code the instance doesn't know leaves the field empty and
the *close info mandatory* data policy then refuses the update. The platform reads the valid codes from `sys_choice`;
if the integration user can't read that table, set **Resolution code** under Admin ▸ Integrations ▸ ServiceNow.

If your company uses another rule for "major" (an assignment group, a category, a custom flag), change the query,
for example `active=true^u_major=true`. Test it in ServiceNow's incident list first: an unknown field in an
encoded query can match every incident.

### 1.2 Calling ServiceNow by your own name (alias)

Every integration has a **Display name (alias)** under Admin ▸ Integrations ▸ <product> ▸ Configuration, for example
ServiceNow → `IRIS` or `DSNow`, Microsoft Teams → your chat app's internal name. It replaces the product name
everywhere people read it: Cockpit pages, the timeline and ticker, agent names, Teams posts and ServiceNow work
notes, dialogs and drawers (for example *"This becomes the resolution note in IRIS"*), the RCA report, the
one-click approval page and the problem record's description. Without an alias the product name is used. Admin keeps
both (`IRIS (ServiceNow)`) so the connection is still recognisable. Up to 30 letters, digits,
spaces and `. & ( ) / + -`. Text written before the alias was set keeps the old name in the stored timeline.

## 2. Teams: cards, exec channel and the war room

> **New in 0.9:** the recommended path is Teams per MI with each MIM manager's Microsoft 365 (delegated) token.
> ServiceNow puts each MI's channel links in the incident record, the Cockpit binds them, and agents post and read
> through Microsoft Graph. That design, its permissions and the app registration are in **docs/14 §1**. What follows
> (Workflows webhooks, outgoing webhook) still works as a **fallback**.
>
> **Webhook returns 302 or 401?** The Workflows trigger is set to a *Who can trigger the flow* option that needs a
> Microsoft sign-in token. Set it to **Anyone** (the signature in the URL is the authentication), or use the M365 path.

Nothing here needs a Teams admin, provided your tenant allows Workflows and outgoing webhooks for team owners.

### 2.1 Channels
Create (or reuse) a team, for example *Major Incidents*, with two standard (not private) channels:
**MI War Room** and **MI Exec Updates**. Outgoing webhooks only work in public channels.

### 2.2 Cards into the channels (Workflows)
In each channel: **… → Workflows → "Post to a channel when a webhook request is received"** → name it → copy the
URL. In the trigger, set **Who can trigger the flow = Anyone**; otherwise every POST is redirected to sign-in (302).
Put the two URLs in Admin ▸ Teams (fallback URLs) or in `.env`:
```ini
TEAMS_WORKFLOW_URL_WARROOM=https://prod-…logic.azure.com/…   # MI declared + "Join war room", resolved
TEAMS_WORKFLOW_URL_EXEC=https://prod-…logic.azure.com/…      # exec summaries, RCA ready
PUBLIC_BASE_URL=https://mi.yourhost.example                 # links on the cards
```
Cards post as the *Workflows* app under your account. The Workflows flow belongs to you, the person who made it,
not to the team; if you leave, recreate it.

### 2.3 Talking to the agent from Teams (outgoing webhook)
Teams creates an outgoing webhook **per team**, each with its own security token, and the channels of one team cannot
be told apart by permissions. So keep the executive channel and the war-room channel in **two teams** (any names) and
create one webhook in each:

| Team (any name) | Callback URL | Token (Admin → Integrations → Teams, or `.env`) | `@MI` there |
|---|---|---|---|
| the team of your war-room channel | `https://<public host>/teams/outgoing/warroom` | *Outgoing webhook token: war-room team* (`TEAMS_OUTGOING_HMAC_WARROOM`) | status, summary, approve / reject, anything else is captured in the MI's war room |
| the team of your exec channel | `https://<public host>/teams/outgoing/exec` | *Outgoing webhook token: exec team* (`TEAMS_OUTGOING_HMAC_EXEC`) | read-only: status, summary `<INC>` |

1. In each team: **… → Manage team → Apps → Create an outgoing webhook**.
2. Name: `MI` (people will type `@MI`). Callback URL: from the table above.
3. Copy the **security token**; Teams shows it only once. Paste it in the matching field.
   One team for both channels (older setup): callback `https://<public host>/teams/outgoing`, token
   `TEAMS_OUTGOING_HMAC`. It stops answering once either two-team token is set.
4. Nothing to map for people who sign in to the Cockpit with the same Entra ID they use in Teams: their Entra object
   id is recorded at sign-in (or when they connect Microsoft 365) and Teams commands and channel messages are matched
   to their Cockpit login by it; a name that matches exactly one Cockpit user also works. Only someone whose Teams
   identity differs needs an entry in Admin → Integrations → Teams → *Teams name → Cockpit login (exceptions only)*
   (or `TEAMS_APPROVERS="Teams name:cockpit.login,…"`).

**Admin consent and sign-in.** *Ask for Teams permissions at Cockpit sign-in* asks only for permissions people can
approve themselves; `ChannelMessage.Read.All` and `OnlineMeetingTranscript.Read.All` are never asked at sign-in, so a
missing admin consent cannot block anyone from signing in. If Entra still refuses (e.g. user consent is turned off in
the tenant: "Need admin approval"), the sign-in is retried without Teams permissions, and Connect Microsoft 365 falls
back to posting only. Grant admin consent once (App registrations → API permissions → Grant admin consent), then
people reconnect to get reading as well.

Microsoft 365 connections are kept per mode: a connection made against the Teams emulator is never used (or refreshed
against Entra) in live mode — after switching to live, people connect again; *Test & health* lists any left over.

What people can type in any channel of that team:

| Message | Result |
|---|---|
| `@MI status` | Active MIs and stages |
| `@MI summary INC0010011` | Latest exec summary |
| `@MI approve INC0010011-R1` / `@MI reject … <reason>` | Decision, with the same role check as the Cockpit |
| `@MI INC0010011 seeing 503 on Fiori since 09:40` | **Captured into that MI's war room**; the Scribe tags it (observation, hypothesis, decision, action, customer impact) and the reply says what it captured |
| `@MI decision: roll back the DLP rule` (one MI active) | Same, into the only running MI's war room |

Limits to know (by Microsoft's design, not this platform's):
- Teams only sends messages that **@mention** the webhook. Ordinary chatter in the channel is not seen. Reading
  every message needs the Graph API with `ChannelMessage.Read.All`, which needs admin consent.
- Teams waits about 5 seconds for the reply. Every command is a quick lookup or a single write, so it answers in time.
- The callback must be **public HTTPS with a publicly trusted certificate**. The self-signed nginx certificate is
  fine for the Cockpit but not for this. Options: a tunnel (Cloudflare Tunnel, ngrok, Microsoft Dev Tunnels), or a
  reverse proxy with a real certificate in your DMZ.

### 2.4 The war room in the MI Cockpit
Each declared MI gets a war room automatically (`#/mi/<INC>/warroom`):
- **Invites:** the MIM manager and comms lead, plus the on-call people of every LOB the Commander engaged
  (`knowledge/oncall/roster.yaml`). Email and Exchange incidents also invite Messaging.
- **Joining:** anyone signed in can join; posting also joins you.
- **Mirroring:** the Commander posts key agent events (findings, approvals, actions, verification) into the room,
  so engineers don't have to watch the timeline.
- **Capture:** the Scribe agent tags every human message. Decisions and customer-impact notes flow into the next
  summary version (Teams exec card + ServiceNow work note). Hypotheses, decisions and actions go into the RCA report.
- **Ask the agent:** `@mi status`, `@mi cause`, `@mi approvals`, `@mi next`, `@mi summary`, `@mi who`.

A Copilot Studio agent in Teams is the upgrade path when you want the agent in meetings and chats too; that needs a
maker licence and, for publishing to the org, admin approval (docs/07).

## 3. Agents

| Setting | Where | Notes |
|---|---|---|
| `AGENT_KEY_ERP/NETWORK/SECURITY/CLOUD` | `.env` (generated by bootstrap) | Each LOB agent's key for the governed tool API (`X-Agent-Key`) |
| `AGENT_KEYS` | `.env` (generated) | The platform's list of valid agent keys |
| `A2A_API_KEY` | `.env` (generated) | Key the Commander sends to LOB agents (`X-API-Key`) |
| `AGENT_ERP_URL` … | `docker-compose.yml` | A2A endpoints; change if an LOB hosts its agent elsewhere |
| Tool allow-list | `mi/tools/registry.py` `POLICY` | What each agent may call. LOB agents are read-only |

**Adding an LOB agent** (for example Messaging):
1. Create `mi-agent-messaging` from any agent repo: edit `agent_profile.yaml` and `mi_agent/rules.py`, and add tests.
2. Add it as a submodule under `agents/`, a service in `docker-compose.yml`, `AGENT_KEY_MESSAGING` in `.env`,
   and an entry in `AGENT_KEYS`.
3. Add `messaging` to `settings.agent_urls` (`mi/config.py`), its allow-list in `POLICY`, its keywords in
   `mi/agents/commander.py` (`decide`), and its people in the roster.
4. It appears on the **Agents** page as soon as its agent card answers.

**Agent health** on the Agents page: LOB agents are probed live via `/.well-known/agent-card.json`. Platform agents
are healthy when a Temporal worker polls the `mi` task queue. "Busy" means the agent acted on a running MI in the
last 90 seconds.

## 4. On-call roster

`knowledge/oncall/roster.yaml`: `always` people join every war room; `lob.<name>` people are invited when that LOB
is engaged. Add `login:` (Cockpit user or Entra UPN) so that person's posts show their real name.
Production option: replace the file with ServiceNow On-Call Scheduling (`GET /api/now/on_call_rota/whoisoncall`).

## 5. (removed) Landscape

The Landscape page was removed (docs/17); there is nothing to configure. A CMDB-based *Service health* view may come later.

## 6. MI history

The dashboard trend, MTTR and the report library start with 16 synthetic historical MIs (`mi/history.py`,
flagged `historical`). They are re-seeded on reset. To use real history, import resolved major incidents from
ServiceNow (`incident?sysparm_query=major_incident_state=accepted^active=false`) into `mi_incident` with
`historical=true`.

## 7. LiteLLM

```ini
LLM_MODE=live             # rules | live | record | replay
LITELLM_BASE_URL=https://litellm.yourhost:4000
LITELLM_API_KEY=sk-...
LITELLM_MODEL_FAST=mi-fast            # aliases defined in your LiteLLM config
LITELLM_MODEL_REASONING=mi-reasoning
```
Rules mode needs no model: numbers, tags and decisions always come from code. The LLM only rewrites wording and may
add Scribe tags. For a repeatable demo run once with `record`, then use `replay`.

## 8. Sign-in, users and roles

**People, roles and the Entra mapping are managed in Admin → Users / Roles / Sign-in.** On first start they are
imported from `config/access.yaml` (people, roles, mapping) and `.env` `COCKPIT_USERS` (initial passwords, stored
hashed with scrypt). Later additions to `access.yaml` are imported too; edits made in the Cockpit are never
overwritten. The tables below describe the defaults.

| Role | Approves | Also |
|---|---|---|
| `mim_manager` (MIM manager) | Tier 1–3, all domains, MI declaration | pause/resume, mark resolved, war room, demo controls |
| `lob_engineer` (LOB on-call lead) | Tier ≤ 2, all domains, MI declaration | war room |
| `app_engineer` (Application engineer) | Tier ≤ 2, application (`sap.*`, `cpi.*`, `sfdc.*`) | war room |
| `infra_engineer` (Windows/Linux engineer) | Tier ≤ 2, infrastructure (`host.*`, `os.*`, `vm.*`, `linux.*`, `win.*`) | war room |
| `elt_viewer` (Executive viewer) | — | read-only |

**Demo users** (same generated password; `make bootstrap` prints it): `priya.nair`, `ryan.mitchell`,
`maxwell.okafor` (MIM managers), `arjun.mehta` (LOB lead), `wei.zhang`, `fatima.alsayed` (application engineers),
`diego.hernandez`, `aiko.tanaka` (Windows/Linux engineers), `maria.rossi` (executive viewer).

**Add a person:** Admin → Users → *Add a user* (login, name, team, Entra UPN, role, admin flag, optional local
password; Entra-only users need no password). Change a role, disable, reset a password: same page; it applies on the
person's next click. **Admin access** is a flag on the user, separate from the role (`admin` and `priya.nair` have it
by default). Locked out? On the host: `docker compose exec api mi admin list`, `… mi admin set-password <login>`,
`… mi admin grant-admin <login>`.

**Microsoft Entra ID** (needs an app registration; in many tenants that needs an admin):
1. *Entra admin center → App registrations → New registration*: name `MI Cockpit`, single tenant, redirect URI
   (platform **Web**) `https://<PUBLIC_BASE_URL host>/auth/entra/callback`.
2. *Certificates & secrets → New client secret*. Copy the value.
3. Roles, pick one way:
   - **App roles** (recommended): *App roles → Create* `MI.Manager`, `MI.LOBEngineer`, `MI.AppEngineer`,
     `MI.InfraEngineer`, `MI.Viewer`; then *Enterprise applications → MI Cockpit → Users and groups* and assign
     people or groups. They arrive in the `roles` claim.
   - **Groups**: *Token configuration → Add groups claim* (security groups). Map the group object IDs under
     `entra.groups` in `access.yaml`. Beyond 200 groups Entra sends an "overage" instead of the list; then use
     app roles.
4. Admin → Sign-in (SSO): turn on Entra ID, paste tenant ID, client ID and secret, map app roles/groups to MI roles,
   **Test connection** (checks the tenant and that the ID + secret are accepted), Save. Admin → Connections → General:
   *Public base URL* must match the redirect URI. (The same values can be set in `.env` as `AUTH_ENTRA_ENABLED`,
   `ENTRA_TENANT_ID`, `ENTRA_CLIENT_ID`, `ENTRA_CLIENT_SECRET`.)
5. The login page shows **Sign in with Microsoft** immediately. Mapping order: listed user (by UPN) → app role →
   group → `default_role` (`elt_viewer`); set `allow_unlisted: false` to refuse unknown accounts.

Without a tenant, turn on *Show 'Simulate Entra sign-in'* in Admin → Sign-in (or `AUTH_ENTRA_SIMULATE=true`) to get **Simulate an Entra ID sign-in** on the login page: type a
UPN, groups and app roles and see the person and role the mapping produces. Keep it off outside demos.

## 9. Admin pages: what is where

Admin has a **left-hand menu**. All external products sit under one entry, **Integrations**: the right side shows
one tab per product (ServiceNow · Microsoft Teams · OpsRamp · Dynatrace · Splunk · AppDynamics), each with a
coloured health dot, and inside each product two tabs:

- **Configuration**: the settings form and **Save**.
- **Test & health**: **Test connection** (a step-by-step diagnosis using the values in the form, *including unsaved
  edits*: switching tabs keeps them), *Send test card* for Teams, *Run all checks now*, and the product's automatic
  health checks (status, last check, latency, last 30 checks). Links are bookmarkable:
  `#/admin/integrations/<product>/config|test`.

| Menu | Page | What you do there | Applies |
|---|---|---|---|
| Connections | **Integrations** ▸ ServiceNow | mode mock/pdi, URL, user, password, timeout, resolution code, major-incident query, **modules** (Change, Problem, ITOM) | within ~10 s |
| | Integrations ▸ Microsoft Teams | integration `live`/`emulator`/`off`, read messages/transcripts, ask at sign-in, ServiceNow field names, default channels, fallback Workflows URLs, outgoing token, name → login map | within ~10 s |
| | Integrations ▸ OpsRamp | URL, client, secret | within ~10 s |
| | Integrations ▸ Dynatrace | environment URL, API token | within ~10 s |
| | Integrations ▸ Splunk | management URL (8089), token, index | within ~10 s |
| | Integrations ▸ AppDynamics | controller URL, account, API client, secret | within ~10 s |
| Monitoring | Integration health | every integration on one page, *Diagnose*, interval, alerts | next check |
| Access | Sign-in (SSO) | Entra ID on/off, tenant/client/secret, simulator, default role, mappings | immediately |
| | Users | add, edit, admin flag, enable/disable, local password, delete | next click |
| | Roles | tier, domains, capabilities (declare, pause, resolve, war room, demo, **workflow_admin**) | next click |
| | Impersonation | on/off, who, whom, consent, max minutes, decisions; session log (docs/14 §4.4) | within ~10 s |
| Agents | Agent registry | register (from the agent card), edit triggers/tools, test, rotate keys, enable/disable, delete (docs/14 §3) | next MI |
| Platform | Agent behaviour | War-room Action agent on/off, acknowledge, auto-Monitoring | within ~10 s |
| | General & branding | public base URL, product name, logos (dark/light), time zone for update times, demo speed | within ~10 s |
| | AI models | LiteLLM mode, URL, key, model aliases | within ~10 s |
| | Demo lab | the simulated SAP and Salesforce/CPI systems behind the scenarios (test only) | — |
| | Network | proxy, no-proxy, TLS verification, extra CAs | within ~10 s |
| | Audit log | settings, users, roles, agents, workflow versions, connection tests | — |
| Elsewhere | Workflow editor | top nav ▸ **Workflow** (docs/14 §4) | next MI |

### 9.1 Your profile menu (everyone)

The avatar at the top right opens a menu for every signed-in person (not only admins):

- **Profile & settings** (`#/profile`): photo, theme, Microsoft 365 connection, your access.
- **Your access and role**: what your role can approve and do, and what every other role can.
- **Theme**: Dark, Light or System (follows the device). Saved to your profile, so it follows you to other browsers,
  and applied before the page draws (no flash).
- **Profile photo**:
  - **Sync photo from Microsoft 365** reads `GET /me/photo/$value` with your own delegated token. `User.Read` is
    enough, so no admin consent is needed. If you are not connected yet, it starts *Connect Microsoft 365* first.
    The first time you connect, your photo is synced automatically if you have none.
  - **Upload a photo**: PNG, JPEG, GIF or WebP up to 2 MB. The file type is checked from its content; SVG is
    refused.
  - **Remove photo**: your initials are shown instead.
- **Connect Microsoft 365** (or the account you are connected as) and **Sign out**.

Photos and themes are stored in Postgres (`mi_profile`) and served at `/api/profile/photo/<login>` to signed-in
people only.

Notes:
- Secrets are encrypted with a key derived from `SESSION_SECRET` (or `SETTINGS_KEY` if set). If you change that
  value, re-enter the secrets in Admin.
- LOB agent containers still read their LiteLLM settings from `.env` (they're separate repos); the platform's own
  services take everything from Admin.

**Automatic health checks.** A durable Temporal workflow (`health-check`) checks every integration every
60 s (configurable): ServiceNow, OpsRamp, LiteLLM, Teams (both channels and the outgoing webhook), Entra ID, the four
LOB agents over A2A, the platform (Postgres, Redis, NATS, Temporal, and whether the checks themselves are running) and
the lab. After 2 failed checks in a row (configurable) a connector is marked **down**: an `integration_down` event is
logged, a red banner appears on every Cockpit page for every user, the dashboard shows *Integrations healthy x/y*,
admins get a pop-up, and a card is posted to the Teams war-room channel. Recovery is announced the same way.
`docker compose exec api mi health` runs all checks once from the shell.

## 10. Troubleshooting ServiceNow ("it works in Postman")

Run **Admin → Connections → ServiceNow → Test connection**. It stops at the first failing step and says why:

| Failing step | Usual cause | Fix |
|---|---|---|
| DNS / TCP/TLS | The containers can't reach the internet directly; Postman on your laptop uses the corporate proxy | Admin → Network → HTTPS proxy (e.g. `http://proxy.corp:8080`) |
| TLS: certificate not trusted | Corporate TLS inspection; Postman uses the laptop's certificate store or has SSL verification off | Admin → Network → paste the corporate root CA (PEM) |
| Proxy: 403 / ProxyError | The proxy doesn't allow `*.service-now.com` from this host | Ask for an allow rule |
| Authenticate: 401 | Wrong user/password, locked account, or the password has `$`/`#` which Docker Compose mangles in `.env` | Enter the password in Admin (stored encrypted, no `.env` parsing) |
| Authenticate: hibernating | PDIs sleep when unused | Wake the instance at developer.servicenow.com |
| Authenticate: not JSON | Wrong URL (path included), SSO login page, or a proxy error page | Use `https://devNNNNNN.service-now.com` only |
| Read incidents: 403 | Missing role | Grant `itil` (and `major_incident_manager`) |
| User time zone: warning | Integration user not on GMT | Set its time zone to GMT |
| Field incident.major_incident_state: missing | MIM plugin not active | Activate *Major Incident Management* |
| Field u_external_id / u_open_actions: missing | Custom fields not created | §1 step 4 |
| Change records (read): warning | `change_request` not readable by the user | Grant `itil`: the Context agent and linked changes read it |

Fixed in v0.8 (these broke real instances even with correct credentials):
- New and changed incidents are polled with the **raw UTC** `sys_updated_on` as the watermark
  (`sysparm_display_value=all`). Before, the display value (integration user's time zone and date format) was used,
  so "changed since" queries drifted or failed on a real PDI; the emulator hid this.
- Proxy and CA settings now apply to every outbound call (ServiceNow, OpsRamp, Entra ID, Teams, LiteLLM).
- ServiceNow errors are reported in plain words (401/403/404, hibernation, HTML instead of JSON) in logs, Health and
  the test, instead of a bare HTTP error.

## Scale and AI usage settings

Live controls are in **Admin → Performance & scale** and **Admin → AI models** (saved values win over `.env`). Only the process sizes (first four rows) need `.env` and a restart.

| Variable | Default | Meaning |
|---|---|---|
| `API_WORKERS` | 2 | Cockpit API processes (one per CPU core for large estates) |
| `WORKER_ACTIVITIES` | 64 | Concurrent activities per Temporal worker replica |
| `PG_POOL_MAX` / `PG_MAX_CONNECTIONS` | 16 / 300 | DB pool per process / Postgres limit |
| `COMMS_WORKERS` / `CONTEXT_PER_TICK` | 8 / 10 | Comms agent parallelism / context packs refreshed per 20-s pass |
| `DASH_CARDS` | 12 | Full MI cards on the shared dashboard |
| `LLM_PRICES` | empty | USD per 1M tokens for cost estimates, e.g. `{"mi-fast":[0.25,1.25]}` (also Admin → AI models) |
| `LITELLM_BASE_URL` | bundled emulator | Empty = `mock-litellm:8800`; set your LiteLLM to use real models |

See [docs/15](15_Enterprise_Scale_and_UX.md).

## 10a. New settings (agents, RCA upload, impersonation)
- **Admin → Platform → Agent behaviour**: `warroom_action_enabled` (on), `warroom_action_ack` (acknowledge in the war room, on), `warroom_action_auto_monitoring` (off).
- **Admin → ServiceNow**: `rca_problem_mode`, `rca_problem_fields`, `rca_problem_attach` (file 08 §B6b).
- **Admin → Access → Impersonation**: see file 14 §4.4. Each person can pre-consent under **Profile → Impersonation**.

## 11. E-mail (sharing RCA reports)

**Admin → Integrations → E-mail.** People share an RCA report from the MI's *RCA report* tab → **Share by e-mail**:
they pick registered people or type addresses, add a message, and the mail carries a summary, a link and the full
report attached (HTML, printable to PDF).

| Setting | Meaning |
|---|---|
| Send e-mail with | `smtp` (your relay or Exchange Online SMTP AUTH; one service address, the sender as Reply-To), `graph` (each sender's own Microsoft 365 mailbox, delegated `Mail.Send`; people reconnect Microsoft 365 once to consent), `off` |
| Allowed recipient domains | comma-separated, `*.example.com` for subdomains. **Empty = the e-mail domains of registered users.** Any other address is refused on the server, whoever sends it |
| SMTP host / port / security / user / password, From | your relay; STARTTLS on 587 or SSL on 465 recommended |

Every message is logged (`mi_email`), shown under the report ("Shared: …"), written to the MI timeline and the audit
log. The demo uses the **mail emulator** (`mock-mail`): SMTP on 2525, mailbox at `http://<host>:8025`.

## 12. Telemetry (OpenTelemetry)

**Admin → Monitoring → Telemetry.** The platform exports its own traces, metrics and logs over **OTLP** (HTTP/protobuf
or gRPC) to an OpenTelemetry Collector or any vendor endpoint (Grafana Cloud, Datadog, Dynatrace, Splunk Observability,
New Relic, Elastic, Honeycomb, Azure Monitor …). Changes apply live (about 10 s); *Test* sends a test span and metric.

| Signal | What |
|---|---|
| Traces | services `mi-api`, `mi-worker`, `mi-intake` (namespace `mi-platform`): incoming HTTP, outgoing HTTP to every integration, Postgres, Redis, Temporal workflows and activities with context propagated across them; sample ratio configurable |
| Metrics | HTTP server/client, DB client, plus `mi.incidents.active` (priority, stage), `mi.incidents.unowned`, `mi.approvals.pending`, `mi.integration.healthy` (integration, status), `mi.llm.requests`, `mi.llm.tokens` (agent, model, direction), `mi.llm.latency`, `mi.events` (kind), `mi.emails` |
| Logs | Python logs at INFO+ with trace correlation (off by default) |

Headers carry vendor keys (stored encrypted), e.g. `Authorization=Api-Token …` or `DD-API-KEY=…`. The demo has a
collector emulator at `http://mock-observability:8700/otlp` (page `:8700/otlp`).

## 12a0. MI ownership
Admin → Access → **MI ownership**: `owner_request_timeout_min` (default 10): how long the owner has to answer an
ownership request before a MIM manager who asked may take over; the log of every change of owner.

## 12a. Remediation: AWX and vault
Admin → Remediation → **AWX** (mode, URL, API path, token or vault secret name, inventory, organization, job timeout),
**Vault & credentials** (provider and its settings; secrets; machine credentials), **Hosts & target groups**,
**Action mapping**, **Guard rails** (dry run, canary, batch size, stop and roll back, allow Real hosts — off,
CMDB impact check — `real_only`: Lab hosts may run when the CMDB names none of the group's hosts).
Environment equivalents: `AWX_MODE`, `AWX_URL`, `AWX_API_PREFIX`, `AWX_TOKEN`, `AWX_TOKEN_VAULT`, `AWX_INVENTORY`,
`AWX_ORGANIZATION`, `VAULT_PROVIDER`, `VAULT_ADDR`, `VAULT_AUTH`, `VAULT_TOKEN`, `VAULT_ROLE_ID`, `VAULT_SECRET_ID`,
`VAULT_KV_MOUNT`, `VAULT_PREFIX`, `AZURE_KV_*`, `REM_*`. Lab hosts: `LAB_LINUX_REAL=1` with the compose profile `lab`.
Details: docs/16.

### Change records
None to set: change control is your ServiceNow process. The platform reads `change_request` only (Context agent,
changes linked to an MI); the integration user needs `itil` read access.

## 12b. Knowledge (Admin → Connections → Knowledge (RAG agent))
| Setting | Meaning |
|---|---|
| `rag_mode` (live · emulator · off) · `rag_url` · `rag_protocol` (a2a/rest) · `rag_api_key` · `rag_top_k` | your RAG agent |
| `kn_in_context` · `kn_in_qa` · `kn_in_rca` | where knowledge is used: context pack, `@mi` questions, RCA |
*Test RAG agent* and a search box show what the agents would get. Env: `RAG_URL`. Confluence, SharePoint and other
documentation are indexed by your RAG agent; the platform has no connection to them.

## 12e. Message templates (Admin → Agents → Message templates)
What the platform posts to the war room and the executive channel: *MI declared*, *Update*, *Resolved* for both, and
the executive *RCA draft* notice. Edit the wording, preview it with a real MI, untick **send** to stop a message, or
reset to the default. `comms_exec_ai` (Agent behaviour, off): let the AI rewrite the executive update.

## 12d. AWX catalog (Admin → Remediation → AWX catalog)
`awx_catalog_label` (mi-remediation; empty = every readable template), `awx_catalog_delta_s` (60: activity stream),
`awx_catalog_full_hours` (24: full pass), `awx_catalog_webhook_secret` (the `X-MI-Token` AWX's webhook notification
sends; required with a real AWX). The AWX user needs read on job templates, projects and the activity stream
(auditor on the organization is enough) and execute on the templates it launches.

## 12c. Runbooks in Git (Admin → Connections → Runbooks in Git)
`rbgit_mode` (off · **emulator** · live), `rbgit_url`, `rbgit_branch` (main), `rbgit_path` (runbooks),
`rbgit_username`, `rbgit_token` or `rbgit_token_vault`, `rbgit_ssh_vault`, `rbgit_push` (direct · branch),
`rbgit_author_name/email` (fallback author), `rbgit_webhook_secret`. With Git on, `knowledge/runbooks` in the platform
repository is not read; the working copy lives in the state folder (`/app/state/runbooks-git`).

## 13. Database & cache (managed Postgres / Redis)

**Admin → Platform → Database & cache** shows the current PostgreSQL and Redis/Valkey connection (host, port,
database, user, SSL mode, CA file; Redis db, ACL user, TLS) prefilled from `.env`, with **Test** (connect, version,
TLS, pgvector, create rights, MI schema present, max_connections; Redis PING, version, read/write/pub-sub).

- **Save** is accepted only if the test with exactly those values passes. Values are written to
  `/app/state/datastore.json` (volume `mistate`, shared by all platform containers; passwords encrypted) because the
  database can't store its own address. They win over `PG_DSN` / `REDIS_URL`.
- **Restart platform services** (Docker deployments) asks every API, worker and intake process to restart; Docker
  starts them with the new settings. Running MIs continue (durable workflows). Native mode: restart yourself.
- Moving to an **empty** database creates the schema but doesn't copy settings, users or history: restore a
  `pg_dump` there first. Temporal keeps its own storage.
- Recovery from the host: `mi admin datastore-reset` (or delete the file) → back to `.env`.
