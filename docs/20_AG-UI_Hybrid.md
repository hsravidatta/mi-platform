# 20 · AG-UI in the Cockpit: a hybrid design

The Cockpit uses **AG-UI** (the Agent-User Interaction protocol) only where people work *with* agents, and keeps
plain REST everywhere else.

| Where | Protocol | Why |
|---|---|---|
| **Ask the Commander** (Home) and the MI's **Commander (live)** tab | AG-UI `POST /agui/commander` | an agent talks, uses tools and waits for a person: streaming text, tool calls, shared state and interrupts are what AG-UI is for |
| The MI's live panel: *What everyone sees*, *What the agents did* | AG-UI `GET /agui/mi/{n}/stream` | one standard stream of steps, tool calls, findings, approvals and state changes |
| Lists, forms, admin, reports, Governance, approvals page | REST `/api/...` | request/response data; nothing streams |
| Cockpit-wide live refresh (badges, timelines, toasts) | the existing `/stream` (SSE) | unchanged |
| Agents ↔ platform, agents ↔ tools | A2A, governed tool API / MCP | unchanged: AG-UI changes nothing in the agents |

## The Commander conversation (`POST /agui/commander`)

Input is an AG-UI `RunAgentInput` (`threadId`, `runId`, `messages`, `state`, `forwardedProps.incident` to scope it to
one MI, `resume`). Output is an AG-UI event stream (server-sent events), encoded with the official SDK
(`ag-ui-protocol`):

`RUN_STARTED` → `REASONING_*` (one line: what it is looking at) → `STATE_SNAPSHOT` (the MI) → `STEP_STARTED/FINISHED` →
`TOOL_CALL_START/ARGS/END/RESULT` (real governed tool calls as `agent-commander`: `sn.change.window`, `kb.ask` …,
in the audit ledger) → `TEXT_MESSAGE_START/CONTENT/END` → `RUN_FINISHED`.

It answers: what needs me (open MIs, decisions waiting), why/status (cause, confidence, ruled out, ETA), what
changed before, the exec summary, who is in the war room, and knowledge questions. Answers are composed from the
platform's facts; with `LLM_MODE=live` one rewrite in plain words keeps every fact and adds nothing.

**Decisions.** When an MI has approvals waiting, the run ends with `RUN_FINISHED` `outcome: {type: "interrupt",
interrupts: [{id: "approve:<approval id>", reason: "approval", message, responseSchema, metadata}]}`. The Cockpit
shows a card per interrupt (Approve, Reject, Later). The answer is a new run with `resume:
[{interruptId, status: "resolved", payload: {decision}}]` (others `cancelled`, which leaves them waiting). The
decision goes through `decide_as()`, the same function as the Approve button and Teams: tiers, roles,
impersonation ("approve as yourself"), ownership and escalation are unchanged.

## The live MI stream (`GET /agui/mi/{n}/stream`)

On connect: `RUN_STARTED`, `STATE_SNAPSHOT`, the current stage as `STEP_STARTED`, the last 30 MI events
(`CUSTOM` `mi.event`, `history: true`) and the last tool calls. Then, live: each MI event (`CUSTOM mi.event`), each
governed tool call from the ledger (`TOOL_CALL_*` with arguments and a 300-character result preview), stage
changes (`STEP_FINISHED` + `STEP_STARTED`), a new approval (`ACTIVITY_SNAPSHOT` `activityType: "approval"`), and
the shared state as `STATE_DELTA` (JSON Patch). At resolution, `RUN_FINISHED`.

## Operations

- nginx: `location /agui/` has buffering off and a 1 h read timeout, like `/stream`.
- The tool ledger (`mi_tool_call`) now keeps each call's arguments (keys named like secret or password are left
  out) and a 300-character result preview.
- Other AG-UI clients (CopilotKit, a Teams app, a mobile app) can use the same two endpoints with a signed-in
  session.
