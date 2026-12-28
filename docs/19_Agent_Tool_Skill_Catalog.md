# 19 · Agent, tool and skill catalog; agents in the MI workflow

Three catalogs under **Agents** (tabs *Agents · Tools · Skills*), and the **Workflow** page to put them to work.

| What | Is | Added by | Used by |
|---|---|---|---|
| **Agent** | A registered A2A agent (LOB repo or external) or a platform agent | Admin → Agents (register) | the investigation; **agent steps** at any stage |
| **Tool** | A read-only lookup: built-in, **HTTP** (REST call) or **MCP** (from an MCP server) | admins, Agents → Tools | agents (allow-list), workflow steps, skills |
| **Skill pack** | SKILL.md: instructions, the tools it needs, optional checks, when it applies | admins, Agents → Skills | agents (always), workflow steps |
| **A2A skill** | What an agent says it can do on its agent card | the agent's owner | an agent step picks which one to call |

## Agents in the workflow (agent steps)

Workflow admins add an agent at six points of the MI with **+ Add agent** (Workflow → Edit workflow):

| Hook | Stage | Typical use |
|---|---|---|
| `after_triage` | Qualifying | enrich the declaration decision: business impact, compliance check |
| `after_declare` | Declared | vendor bridge, regulator check, customer-impact count |
| `investigate` | Investigating | investigate alongside the LOB agents; the finding goes into *Merge findings* |
| `before_remediate` | Mitigating | review the plan: risk, change freeze, blast radius (advice) |
| `before_resolve` | Monitoring | confirm recovery from another angle |
| `after_resolve` | Resolved | lessons learned, problem review, compliance record |

A step names: the agent (a registered A2A agent, or the platform's **Task agent**), the **A2A skill** to call
(`investigate`, or `run-skills` for "only the skill packs"), its **skill packs**, **extra tools**, a plain-words
task, conditions (keywords, services, priorities), a time limit, and whether to post the result in the war room.
Steps are part of the versioned workflow definition: a running MI keeps the version it started with. Steps at
the same hook run in parallel; a slow or unreachable agent gives an "inconclusive" result and the MI goes on.
Temporal patch `agent-steps-v1`: MIs started before it replay unchanged.

The built-in **Parallel investigation** step also takes skill packs and tools (*Skills & tools…*): every agent
it calls gets them for that incident. Note that each of those agents runs the packs' checks.

**Task agent** (platform): runs the checks of the step's skill packs with the granted tools, then reports (LLM
optional, from the results only). It has no tools of its own.

## Tools

* **HTTP tool**: method (GET; POST only when you confirm it is a search/query API), URL template `{{param}}`,
  query and headers, a credential from the Vault (bearer, basic, custom header or query parameter: never in a
  header field), inputs with types, and the response fields to keep (`regions.*.status`). Cloud metadata and
  link-local targets are blocked; answers over 64 KB are cut.
* **MCP server**: streamable HTTP, bearer or custom-header token from the Vault. *Sync* lists its tools with their
  annotations. A tool with `readOnlyHint: true` can be added; one without it only with your confirmation that it
  only reads; one with `destructiveHint` never. Added tools are named `mcp.<server>.<tool>`.
* Every catalog tool is tier 0 (read-only). Changes in other systems stay with AWX and the Executor after approval.
* **Who may call a tool**: an agent's allow-list (Admin → Agents), or a **grant**: the tools of the step an agent
  runs and the tools its skill packs need, for that incident only, for 3 hours (`mi_tool_grant`). Every call goes
  through `mi.tools.registry.call`: the audit ledger says `granted by step <id>` (Governance → Agent tool calls).
* *Test* runs a tool once with sample inputs (audited).

## Skill packs (SKILL.md)

```markdown
---
id: edge-outage-check
name: Edge outage check
description: Checks the edge platform and the TLS certificate of the public host.
tools: [edge.status, mcp.edge-platform.cert_expiry]
when:
  keywords: [5xx, cdn, edge, down]
steps:
  - tool: edge.status
    label: Edge platform status, all regions
    args: {}
  - tool: mcp.edge-platform.cert_expiry
    label: TLS certificate of the public host
    args: {host: "orders.northwind.example"}
---
# Instructions in plain markdown …
```

Arguments can use the incident's facts: `{{number}} {{title}} {{priority}} {{stage}} {{symptoms}} {{impacted_cis}}
{{impacted_services}} {{hosts}} {{service}}`, `.0` for the first item, `|fallback` for an empty value. A value
that is only one placeholder keeps its type (a list stays a list). `when` empty = always; otherwise the pack is
skipped (and reported) when the incident matches none of its keywords or services. Saving makes a new version;
*Try it on an MI* runs the checks with the Task agent; *SKILL.md* downloads it. Three packs come with the platform
(`knowledge/skills/`): recent change correlation, Linux service down, observability sweep.

**At run time** the agent receives `skills` (the packs), `granted_tools`, `task`, `step`, `hook` and the facts in
its A2A request. The LOB agents (`agents/mi-agent-*`, `mi_agent/skillrun.py`) run the checks in their *gather*
node and add the results to their evidence; with an LLM they follow the instructions in *narrate*. A2A skill
`run-skills` runs only the packs, without the LOB rules.

## API

Read (signed in): `GET /api/catalog/agents`, `/api/catalog/tools`, `/api/catalog/skills`, `/api/catalog/skills/{id}`
(+ `/SKILL.md`). Admin: `POST /api/admin/tools`, `PATCH|DELETE /api/admin/tools/{name}`, `POST /api/admin/tools/{name}/test`,
`POST /api/admin/mcp-servers` (+ `/{id}/sync`, `/{id}/import`, `DELETE /{id}`), `POST /api/admin/skills` (+ `/import`),
`PUT|PATCH|DELETE /api/admin/skills/{id}`, `POST /api/admin/skills/{id}/try`, `PUT /api/admin/agents/{id}/skills`,
`POST /api/admin/catalog/refresh-cards`. Workflow admins: `PUT /api/workflow` with `changes.add_steps`,
`changes.remove_steps`, `changes.steps.<id>`.

## Lab

`mi.mocks.tools_app` (port 8970): REST `GET /api/v1/edge/status`, `/api/v1/certs` and an MCP server at `/mcp`
(`edge_status`, `cert_expiry`, `dns_lookup` read-only; `cache_purge` destructive). Token `emu-tools-token`
(`TOOLS_EMU_TOKEN`). `POST /_lab/degrade {"region": "eu-west", "clear": true}` clears the degraded region.
