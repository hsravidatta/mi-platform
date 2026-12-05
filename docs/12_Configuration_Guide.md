# 12 · Configuration guide: what you set, where, and why

Everything runs with synthetic data and **no configuration** beyond `make bootstrap`. This guide covers what you
set when you connect real things: ServiceNow, Teams (war room and exec channel), the agents, the on-call roster,
the SAP/Salesforce landscape, LiteLLM and sign-in. Every item says whether it needs an **admin** (most don't).

## 0. Checklist

| # | What | Where | Admin needed? | Required for |
|---|---|---|---|---|
| 1 | ServiceNow developer instance (PDI) URL, user, password | `.env`: `ITSM_ADAPTER`, `SNOW_*` | No (you own the PDI) | Real ServiceNow instead of the emulator |
| 2 | Fields `u_external_id`, `u_open_actions` on the PDI | ServiceNow Studio / Dictionary | No (PDI admin is you) | Idempotent seeding, problem actions |
| 3 | Teams team + 2 channels: *MI War Room*, *MI Exec Updates* | Teams | No (you can create teams/channels) | Cards, war-room capture |
| 4 | 2 Workflows webhook URLs | `.env`: `TEAMS_WORKFLOW_URL_WARROOM`, `TEAMS_WORKFLOW_URL_EXEC` | No | MI cards, exec updates, RCA link in Teams |
| 5 | Outgoing webhook "MI" + its security token | `.env`: `TEAMS_OUTGOING_HMAC`, `TEAMS_APPROVERS`, `PUBLIC_BASE_URL` | No (team owner), if your tenant allows outgoing webhooks | `@MI` commands and war-room capture from Teams |
| 6 | Public HTTPS URL for the outgoing webhook | tunnel or reverse proxy with a trusted certificate | Depends on your network | Teams → MI platform calls |
| 7 | On-call roster | `knowledge/oncall/roster.yaml` | No | Who is invited to each war room |
| 8 | Landscape (your SAP SIDs, Salesforce orgs, iFlows) | `knowledge/landscape/landscape.yaml` | No | Landscape page, dashboard health |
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
| Emergency change for Tier 3 steps | `POST /api/sn_chg_rest/change/emergency` |
| RCA problem record | `POST /api/now/table/problem` |
| Resolve parent + children | `PATCH …/incident/{sys_id}` `state=6`, `close_code`, `close_notes` |

**Known gap (milestone 2):** the seed writes CMDB relationships (`cmdb_rel_ci`) with CI *names*. The emulator
accepts names; a real instance expects sys_ids in `parent`/`child` and a relationship-type reference. On a PDI,
either create the few relationships by hand (*CI Relationship Editor*) or wait for the seed's lookup step.

## 2. Teams: cards, exec channel and the war room

Nothing here needs a Teams admin, provided your tenant allows Workflows and outgoing webhooks for team owners.

### 2.1 Channels
Create (or reuse) a team, for example *Major Incidents*, with two standard (not private) channels:
**MI War Room** and **MI Exec Updates**. Outgoing webhooks only work in public channels.

### 2.2 Cards into the channels (Workflows)
In each channel: **… → Workflows → "Post to a channel when a webhook request is received"** → name it → copy the
URL. Put the two URLs in `.env`:
```ini
TEAMS_WORKFLOW_URL_WARROOM=https://prod-…logic.azure.com/…   # MI declared + "Join war room", resolved
TEAMS_WORKFLOW_URL_EXEC=https://prod-…logic.azure.com/…      # exec summaries, RCA ready
PUBLIC_BASE_URL=https://mi.yourhost.example                 # links on the cards
```
Cards post as the *Workflows* app under your account. The Workflows flow belongs to you, the person who made it,
not to the team; if you leave, recreate it.

### 2.3 Talking to the agent from Teams (outgoing webhook)
1. Team **… → Manage team → Apps → Create an outgoing webhook**.
2. Name: `MI` (people will type `@MI`). Callback URL: `https://<public host>/teams/outgoing`.
3. Copy the **security token**; Teams shows it only once. Put it in `.env` as `TEAMS_OUTGOING_HMAC`.
4. Map Teams display names to Cockpit logins, so Teams approvals are checked against the right role:
   `TEAMS_APPROVERS="Priya Nair:priya.nair,Arjun Mehta:arjun.mehta"`.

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

## 5. Landscape (40+ SAP systems, Salesforce orgs, integrations)

`knowledge/landscape/landscape.yaml` lists every monitored system: `id`, `name`, `family`, `product`, `sid`, `env`,
`region`, `criticality`, `owner`, `ci` (must match the CMDB CI name, so systems light up when they're in an MI),
`host` and `monitor`.

`monitor` decides where health comes from:

| monitor | Source in the prototype | Real source to wire later |
|---|---|---|
| `lab:sap`, `lab:sapdb` | the local SAP lab (S4P and its HANA DB) | SAP Cloud ALM health monitoring API, Focused Run, or Solution Manager |
| `lab:cpi`, `lab:iflow` | the local Salesforce/CPI lab | Integration Suite message processing logs (`/api/v1/MessageProcessingLogs`) |
| `lab:sfdc` | the local Salesforce lab | Salesforce Trust API + org limits (`/services/data/vXX.X/limits`) |
| `synthetic` | generated, slowly moving values | any of the above |

Replace the file with your real 40+ SIDs; the page groups and filters by family, environment, status and search.
Standing synthetic warnings (so the demo isn't all green) are in `mi/landscape.py` `STANDING`.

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

**People and roles live in `config/access.yaml`**; passwords for local sign-in live in `.env` (`COCKPIT_USERS`).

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

**Add a person:** add a line under `users:` in `config/access.yaml`, run `make users` (adds them to `.env` with the
demo password, or `bash scripts/sync_users.sh <password>`), then restart the API (`docker compose up -d api`).
Change a role: edit `access.yaml` only; it wins over the role in `COCKPIT_USERS`.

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
4. `.env`:
   ```ini
   AUTH_ENTRA_ENABLED=true
   ENTRA_TENANT_ID=<directory (tenant) ID>
   ENTRA_CLIENT_ID=<application (client) ID>
   ENTRA_CLIENT_SECRET=<secret value>
   PUBLIC_BASE_URL=https://mi.yourhost.example      # must match the redirect URI
   ```
5. Restart the API. The login page shows **Sign in with Microsoft**. Mapping order: listed user (by UPN) → app role →
   group → `default_role` (`elt_viewer`); set `allow_unlisted: false` to refuse unknown accounts.

Without a tenant, set `AUTH_ENTRA_SIMULATE=true` to get **Simulate an Entra ID sign-in** on the login page: type a
UPN, groups and app roles and see the person and role the mapping produces. Keep it off outside demos.
