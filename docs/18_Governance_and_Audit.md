# 18 · Governance and audit

What the platform records about people and changes, how it proves the records were not rewritten, and where to
search them.

## What is recorded

| Record | Where it is written | Who can see it |
|---|---|---|
| **Audit log**: every configuration change, who, when, old → new (settings, users, roles, hosts, credentials, Vault secrets (event only), runbooks, templates, workflow, agents, tests, impersonation) | `mi_setting_audit` | admins |
| **Sign-ins**: every local and Entra ID sign-in, failed attempt (with the reason), lock-out, unlock and sign-out, with method, IP address and browser | `mi_signin` | admins |
| **Incident decisions**: every approval asked of a person on an MI and its outcome, by whom, via whom (impersonation) | `mi_approval` | everyone |
| **Agent tool calls**: each tool call through the governed tool API, tier, allowed or denied | `mi_tool_call` | everyone |
| **Outbound API calls**: each call to an integration, real endpoint path, status, latency | `mi_api_call` | everyone |

The IP address is the first `X-Forwarded-For` hop when the platform runs behind a reverse proxy, else the peer address.

## Lock-out (local accounts)

After `SIGNIN_LOCK_AFTER` failed sign-ins in a row (default 5) a local account is locked for `SIGNIN_LOCK_MINUTES`
(default 15), counted from the last failure. A successful sign-in or an admin's **Unlock** (Governance → Log
integrity & SIEM) resets the count. Entra ID accounts are protected by Entra's smart lock-out; their failures (no
Cockpit role, consent errors, rejected tokens) are still recorded.

## Tamper evidence

* **Append-only.** A trigger refuses `UPDATE`, `DELETE` and `TRUNCATE` on `mi_setting_audit` and `mi_signin`.
* **Hash chain.** Each row stores `hash = SHA-256(table, previous hash, time, content)` and the previous row's hash.
  Editing a row, deleting one or inserting one out of order breaks the chain from that row on.
  **Governance → Log integrity** re-computes the chain and names the first broken row. The latest hash ("head") can
  be noted in a report or ticket: any later rewrite of the history before it is provable.
* **Limits.** A database owner can still drop the triggers or the table. The chain makes an edit visible, and
  forwarding to a SIEM keeps an independent copy. For regulated use, forward to the SIEM and restrict who owns
  the database.

## SIEM forwarding

`AUDIT_SIEM_URL` (Admin → Platform → Audit & sign-in) turns it on. New audit and sign-in rows are posted in order:
`json` sends an array of records (`Authorization: Bearer <token>`), `splunk_hec` sends HTTP Event Collector events
(`Authorization: Splunk <token>`, sourcetypes `mi:audit`, `mi:signin`). If the SIEM is unreachable, rows wait
behind a watermark (`mi_audit_forward`) and are sent, in order, when it answers again. Governance → Log integrity
shows what is waiting and the last error; **Send now** retries at once.

## Searching

**Governance** has a left-hand menu with one section per record type. The search box at the top of the menu
searches every section, and the menu shows the number of matches next to each one. Each section has its own
filters (words, who, MI, dates, and choices such as result, method, area, connector, outcome), paging, matched words
highlighted and **Export CSV** (up to 50,000 rows with the current filters). Exports of the audit log and sign-ins
are themselves written to the audit log.

API: `GET /api/governance/records/{kind}`, `GET /api/governance/export/{kind}`, `GET /api/governance/search?q=`,
`GET /api/governance/integrity`, `POST /api/governance/unlock`, `POST /api/governance/forward`.
