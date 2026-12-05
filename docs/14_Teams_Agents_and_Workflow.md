# 14 · Teams per MI, SolarWinds, the agent registry and the workflow editor

| | |
|---|---|
| Version | 0.9 · December 2026 |
| Read with | `12` (configuration), `07` (A2A), `13` (stack) |

This release changes four things:

1. **Teams per MI with a delegated Microsoft 365 token.** This replaces Workflows webhooks as the main path. Webhooks are kept as a fallback.
2. **SolarWinds Orion** for network device health.
3. **An agent registry**, so investigating agents can be added at runtime and hosted anywhere.
4. **A versioned MI workflow** that a workflow admin can edit.

---

## 1. Teams: why the webhook gave a 302

A Workflows trigger ("When a Teams webhook request is received") has a *Who can trigger the flow* setting. If it is set to anything other than **Anyone**, every POST must carry a Microsoft sign-in token. Without one the platform gets a redirect to login.microsoftonline.com (302) or a 401. The health check now reports exactly that.

You can still set the trigger to *Anyone* and use the webhook as a fallback. The better design does not need a webhook at all.

### 1.1 The design

```
ServiceNow MI accepted ──► Teams channels created (ServiceNow flow / Teams spoke)
        │                      links written to incident fields u_teams_warroom_url, u_teams_exec_url, u_teams_meeting_url
        ▼
MI Cockpit (MajorIncidentWorkflow) ──► binds the MI to the channels (source = servicenow)
        │                               or a person pastes the links on the MI ▸ Teams channels tab (source = manual)
        ▼
Microsoft Graph, as the MIM manager (delegated token, stored encrypted, refreshed automatically)
   out:  agent updates, approvals, summaries ─► war-room channel;  exec summaries, RCA ─► exec channel
   in:   new channel messages ─► Cockpit war room (Scribe tags decisions, impact, hypotheses) ─► Summary + RCA
         bridge-meeting transcript ─► war room (source "transcript") ─► Summary + RCA
```

- **Whose token is used?** For each binding, the platform tries these in order:
  1. The person who bound the channel.
  2. The person who approved the declaration.
  3. Any MIM manager with a connected Microsoft 365 account.

  Posts appear as that person in Teams.
- **Signing in:**
  - If the Cockpit sign-in is Entra ID and *Ask for Teams permissions at Cockpit sign-in* is on, the same sign-in gives the Teams token. Nothing extra is needed.
  - Otherwise each MIM manager selects **Connect Microsoft 365** (account drawer, or the MI's Teams tab). They can type the account (email/UPN) to use, which is passed as `login_hint`. That account does not have to match the Cockpit login, so a local Cockpit user can still post as their M365 identity.
- **Outbox:** every post goes to `mi_teams_outbox` first. `TeamsSyncWorkflow` (Temporal, every 10 s) does three things:
  - Flushes the outbox: Graph first, then the fallback webhook if Graph is not possible.
  - Pulls new channel messages.
  - Pulls meeting transcripts.

  A Teams outage never blocks the MI.
- **Transcripts without admin consent:** on the MI ▸ Teams channels tab, upload the transcript that Teams saves after a call. Accepted formats are `.vtt`, `.docx` or `.txt`, or you can paste the text. It is parsed into speaker lines and goes through the same Scribe → Summary → RCA path.

### 1.2 Permissions (delegated, Microsoft Graph)

| Permission | Used for | Consent |
|---|---|---|
| `User.Read`, `offline_access`, `openid`, `profile`, `email` | sign-in, refresh token | user |
| `Team.ReadBasic.All`, `Channel.ReadBasic.All` | pick team/channel, show names | user |
| `ChannelMessage.Send` | **post to the war-room and exec channels** | user |
| `OnlineMeetings.Read` | resolve the bridge meeting from its join link | user |
| `ChannelMessage.Read.All` | read channel messages into the war room | **admin** |
| `OnlineMeetingTranscript.Read.All` | read bridge-meeting transcripts | **admin** |

Posting works with user consent only. The two reading permissions need one-time tenant admin consent. If you cannot get it:

- Turn off *Read channel messages* and *Read bridge-meeting transcripts* under Admin ▸ Teams.
- Upload transcripts by hand.
- Capture Teams chatter with the outgoing webhook (`@MI`), as described in docs/12 §2.3.

### 1.3 App registration (no client secret needed)

Use the same Entra app as Cockpit sign-in, or a separate one.

1. **Authentication**: add the redirect URI `https://<PUBLIC_BASE_URL>/auth/m365/callback`.
   - To work **without a client secret**, add it under *Mobile and desktop applications* and set **Allow public client flows = Yes**.
   - The platform uses PKCE and only sends a secret if one is configured.
2. **API permissions**: add the delegated permissions in the table above. Ask an admin to *Grant admin consent* for the two read permissions if you want them.
3. In the Cockpit, go to Admin ▸ Teams:
   - Set *Teams integration* = `live`.
   - Enter the Entra tenant ID and client ID under Sign-in (SSO).
   - Optionally set default war-room and exec channel links.

### 1.4 ServiceNow fields

Create three string fields on `incident` (length 1000), using Studio or *System Definition ▸ Tables ▸ incident ▸ New column*:

- `u_teams_warroom_url`
- `u_teams_exec_url`
- `u_teams_meeting_url`

How they get filled:
- **Real PDI:** your Teams integration flow (for example the Microsoft Teams spoke, or a business rule on `major_incident_state = accepted`) writes the channel links into these fields.
- **Lab:** the ServiceNow emulator creates the channels in the Graph emulator and fills the fields automatically.

If your fields have other names, change them under Admin ▸ Teams.

The links are the normal *Get link to channel* URLs (`https://teams.microsoft.com/l/channel/<id>/<name>?groupId=<team>…`).

### 1.5 Emulator mode (default)

`M365_MODE=emulator` runs a Graph emulator on port **8600**. It has the token endpoint, teams, channels, messages, online meetings and transcripts, with the same paths as Graph.

The consent page lets you tick or untick the admin-consent permissions, so you can see how the platform behaves without them.

The S3 and S1 scenarios use it like this:
- SMEs "talk" in the Teams channel, and those messages are read into the war room.
- A bridge transcript is published and ingested.

---

## 2. SolarWinds Orion (network device health)

- Admin ▸ Connections ▸ **SolarWinds**: server URL `https://<orion>:17774`, a **read-only** Orion account, and *Test connection*. The test runs DNS, TCP, a SWQL query on `Orion.Nodes` and active alerts.
- The calls go to SWIS REST `/SolarWinds/InformationService/v3/Json/Query` with Basic auth.
- Tools for the network agent:
  - `solarwinds.nodes`: status, CPU, memory, response time, packet loss.
  - `solarwinds.interfaces`: utilisation, errors, status.
  - `solarwinds.alerts`: active alerts.
- Landscape: the *Network devices (SolarWinds)* family.
- Emulator on port **8700** (18 nodes; `wan-edge-01` shows 0.1 % loss). You can change a device's state with `POST /lab/node/<caption>`.

---

## 3. Agents

### 3.1 What each investigating agent does

| Agent | Owner | Called when the incident mentions… | Reads (tools) | Concludes |
|---|---|---|---|---|
| **ERP** (SAP + Salesforce) | ERP-SAP-Basis | sap, s4, erp, sfdc, salesforce, cpi | SAP work processes, enqueue locks, jobs, dumps, DB blocking; Salesforce order backlog and trust status; CPI failed messages | the blocking job/lock/interface, with evidence |
| **Network** | Network-Ops | dns, proxy, wan, firewall, switch, router, vpn · also every P1 | OpsRamp network alerts, **SolarWinds nodes/interfaces/alerts**, recent network changes, CMDB relationships | root cause (a device in scope down), contributing, or ruled out |
| **Security** | SecOps | security, edr, phish, ransom, iam, login · also every P1 | security alerts, recent changes, similar past MIs | compromise / ruled out; never acts |
| **Cloud** | Cloud-Platform | vm-, host, aws, azure, k8s, linux · also every P1 | host/VM alerts, changes, CMDB | capacity or platform cause, or ruled out |

All agents are read-only. Fixes go through the Runbook agent and human approval, and only the Executor runs them.

### 3.2 Registering a new agent (hosted anywhere)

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

### 3.3 How agents are called

1. **Triage**: the MI Commander reads impact, CMDB, alerts and similar MIs. It then selects agents whose triggers match **and** which are enabled in the active workflow. The reason is stored, for example "matched sap, s4" or "rule-out on every P1".
2. **Investigate**: the selected agents run in parallel over A2A, together with the Runbook agent's diagnostics.
3. **Merge**: the best-supported cause and plan.
4. **Remediate**: each step is approved, and the Executor runs it.

Each MI has an **Agents ▸ Workflow run** tab. It shows the selection reasons, every A2A call (duration and verdict) and the tool calls each agent made.

---

## 4. The workflow editor

- **Workflow** (top nav) shows the MI workflow left to right: Detected → … → Resolved.
  - It shows which steps are agents, approvals or system steps, and which agents are active.
  - Everyone can see it; viewers only see the active agents.
- **Who can edit:** Admins, and roles with the **workflow_admin** capability (Admin ▸ Roles). They select **Edit** and can change:
  - Declaration approval tier (2/3) and escalation ladder (minutes).
  - War-room/Teams, Summary and RCA steps on/off.
  - Which registered agents take part, whether the Runbook agent runs, and whether *newly registered agents join automatically*.
  - Whether Tier 3 steps raise an emergency change.
  - The quiet period before resolving.
- Locked steps (intake, triage, merge) cannot be changed. Human approval of declaration and of every remediation step is always required.
- Each save is a **new version** with a note, and is recorded in the audit log. A running MI keeps the version it started with; new MIs use the latest version.

## 5. API summary

| Method | Path | Who |
|---|---|---|
| GET | `/auth/m365/connect?login_hint=` | signed-in user |
| GET/POST | `/auth/m365/callback`, `/auth/m365/emulator` | OAuth |
| GET | `/api/m365/me`, `/api/m365/teams` · POST `/api/m365/disconnect` | signed-in user |
| GET/PUT/DELETE | `/api/mi/{n}/teams`, DELETE `/api/mi/{n}/teams/{purpose}` (PUT body `{purpose: warroom\|exec\|meeting, link}`) | war-room posters |
| POST | `/api/mi/{n}/teams/sync`, `/api/mi/{n}/teams/test` | war-room posters |
| POST | `/api/mi/{n}/transcript` (file or `text`) | war-room posters |
| GET | `/api/agents/registry`, `/api/mi/{n}/trace` | all |
| POST/PATCH/DELETE | `/api/admin/agents…` (discover, register, test, rotate-keys) | admin |
| GET / PUT | `/api/workflow` | all / admin or workflow_admin |
