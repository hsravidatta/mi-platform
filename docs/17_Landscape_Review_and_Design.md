# 17 · Landscape: requirement review and target design

Status: **decided — the Landscape menu is removed** (it does not fit the MIM story): the page, the dashboard KPI and
card, `GET /api/landscape`, `mi/landscape.py` and `knowledge/landscape/landscape.yaml` are gone. The *Service health*
design in §6 is **deferred** (to be rebuilt later). The "As built" section describes the page as it was at `faabc71`.

## 1. Why this review

The Landscape menu was designed in M1.1, when the demo was one SAP order-to-cash chain. Since then the platform has
gained the ServiceNow CMDB as the source of impact (Context agent), Linux/Windows hosts remediated through AWX, the
S1 (email) and S4 (Linux orders-api) scenarios, Dynatrace / OpsRamp / ITOM / AppDynamics signals, and the decision
that production systems, monitoring and automation live **outside** the platform. There was never a written
requirement for Landscape: it has one row in docs/05 (route table) and docs/12 §5 (how to edit the YAML); doc 01 has
no FR for it. This document writes the requirement down, checks the page against the current design, and asks
whether the platform needs it.

## 2. As built

| Aspect | Today |
|---|---|
| Menu | Top bar **Landscape**, badge = number of *critical* systems; help: "Health of the monitored systems (SAP, Salesforce, integration, infrastructure)" |
| Data | `knowledge/landscape/landscape.yaml`: **55 systems** — 40 SAP (S/4, ECC, BW, HANA DB, BTP, …), 7 Salesforce orgs, 6 integrations (iFlows/EDI); 34 PRD, 21 non-PRD. Fields: id, name, family, product, sid, env, region, criticality, owner, ci, host, monitor |
| Health | `monitor: lab:*` for **5** systems (S4P, its HANA DB, CPI, the Salesforce→S4 iFlow, the Salesforce org) from the SAP / Salesforce labs; **50 synthetic** (sine-wave metrics, always OK) plus 4 hard-coded standing warnings (`STANDING` in `mi/landscape.py`); a Dynatrace overlay turns a system red/amber when an open Dynatrace problem names its host or CI |
| MI link | a tile is outlined red when its `ci` is in a running MI's `impacted_cis` |
| Page | status counts (clickable), filters (family, environment, search, *My team's systems*), tiles grouped by family, drawer with metrics and CMDB/owner details; re-renders every 15 s (polling) |
| Elsewhere | Dashboard KPI *Landscape issues* (critical + warning) and a *Landscape health* card (per family + hot systems) |
| API | `GET /api/landscape` (whole snapshot) |

## 3. Findings against the current design

| # | Finding | Effect |
|---|---|---|
| F1 | **Coverage does not match the CMDB.** Of the 15 CIs seeded in ServiceNow, only 4 are in the Landscape (sap-s4-prd, sap-s4-db-prd, the CPI iFlow, sfdc-org-prod). Missing: the billing job CI, both SAP VMs, DNS resolver, WAN edge, Exchange tenant, mail gateway, lab-orders-api, lab-linux-1/2, win-app-01. 51 of the 55 Landscape CIs do not exist in the CMDB | S1 (email) and S4 (Linux) MIs never light anything up; the page contradicts the Context tab's impact view |
| F2 | **Second source of truth.** A YAML list in the platform repository duplicates what the CMDB (and, in production, the monitoring tools) already hold; `ci` has to be kept in sync by hand | drifts silently (F1 is the result) |
| F3 | **Synthetic health is shown as real.** 50 of 55 systems are generated values; the 4 standing warnings mean the *Landscape issues* KPI is never zero | in production the page would show invented green/amber; trust in the Cockpit suffers |
| F4 | **Narrow domain.** SAP/Salesforce/integration only; no network, messaging, Linux/Windows hosts, cloud, databases outside SAP — although the help text says "infrastructure" and the LOB agents and support groups cover them | Network-Ops, Messaging, Linux-Platform, Windows-Platform, Cloud-Platform engineers get no *My team's systems* |
| F5 | **Signals the platform already ingests are not used.** Only Dynatrace problems overlay the tiles; OpsRamp alerts, ServiceNow ITOM (`em_alert`), AppDynamics violations, open P1/P2 incidents and AWX host state are ignored | the page knows less than the Context agent does |
| F6 | **System-centric, not service-centric.** MIM works by business service (impact, comms, priority); the CMDB has 5 business services and their dependency graph, the Landscape has none | cannot answer "which services are degraded and is an MI already open for them?" |
| F7 | **No major-event view.** Several systems red at once is the main pre-MI signal (Incident Coordinator, FR-33), but the page shows tiles only | correlation stays with the Commander; humans don't see it forming |
| F8 | **Polling.** The page re-reads the whole snapshot every 15 s, while the rest of the Cockpit moved to the SSE event stream | inconsistent with the event-driven direction; load grows with systems × viewers |
| F9 | **Lab vs production not separated.** `mi_env` (lab / real) now marks hosts for remediation; the Landscape has its own `env` (PRD/QAS/…) and no notion of lab | lab hosts and production systems could appear mixed |
| F10 | Small: the header pill computes "integrations" as total − SAP − Salesforce; the drawer has no deep link to the CI in ServiceNow or the entity in Dynatrace | — |

## 4. Is the menu needed? (necessity)

**What MIM actually needs from a systems view**

| Need | Who | Covered elsewhere today? |
|---|---|---|
| N1 Blast radius of *this* MI (services, CIs, dependants) | MIM manager, engineers | **Yes** — MI → Context tab (CMDB two hops) |
| N2 Across all MIs: which services are degraded right now, and which already have an MI | MIM manager, exec, service desk | **No** — only partly by the Landscape (system tiles, wrong coverage) |
| N3 A major event forming (many CIs/services alerting together, no MI yet) | MIM manager | **No** (Commander only, invisible to people) |
| N4 "Is my system already in an MI / already known?" before raising one | engineers | **Partly** — Incidents list by CI; Landscape *My team's systems* (but F4) |
| N5 Detailed health metrics, dashboards, traces | engineers | **Yes, in production** — Dynatrace / AppDynamics / Splunk / ServiceNow Service Operations Workspace; the platform should link, not copy |
| N6 Demo storytelling ("42 SAP systems") | presenter | Yes, today's page |

**Assessment.** N1 and N5 must stay where they are (Context tab; the customer's monitoring tools). N2–N4 are real
MIM needs that no other screen meets, and they are cheap to meet from data the platform already has (CMDB, the
alerts the agents read, running MIs). N6 alone does not justify a menu in a product that is deployed against real
monitoring. So:

> **Keep a top-level page, but re-scope it** from "health of SAP systems" to **"Service health: what is degraded,
> what is already in an MI, what may be forming"**, sourced from the CMDB and existing signals. Drop synthetic
> health outside the demo profile. Do not build metrics dashboards — deep-link to the monitoring tool.

Necessity rating: **Should** (not Must). If the re-scope is not wanted, removing the menu is better than keeping
the current page in a production profile (F3).

## 5. Options

| Option | What | For | Against | Effort |
|---|---|---|---|---|
| A · Remove | drop the menu and the dashboard card; keep the Context tab | no misleading data; less to maintain | loses N2–N4; dashboard has no cross-MI health | S |
| B · **Re-scope (recommended)** | Service health from CMDB + signals; systems YAML becomes optional enrichment | meets N2–N4 with existing data; no second source of truth; works for any domain | needs CMDB service mapping to be decent at the customer | M |
| C · Patch | add the missing CIs to the YAML, keep the page | quickest | keeps F2, F3, F5–F8 | S |

## 6. Target design (option B) — proposed requirements

### 6.1 Requirements (proposed numbering, not in doc 01 until approved)

| ID | Requirement | Priority |
|---|---|---|
| FR-77 | **Scope from the CMDB.** The page lists business services (`cmdb_ci_service`) in scope and, under each, the CIs it depends on (same two-hop walk as the Context agent). A scope filter (support groups, service criticality, or an explicit service list) sets what is monitored; no YAML list is required | Should |
| FR-78 | **Status from signals already ingested**: open Dynatrace problems, OpsRamp alerts, ServiceNow ITOM alerts, AppDynamics violations, open P1/P2 incidents on the CI, running MIs. Status per CI = worst signal (critical / warning / ok / *no data*); a service takes the worst of its CIs. Every status shows **why** (the signal, its source and age) | Should |
| FR-79 | **No invented health.** Synthetic metrics only in the demo profile, labelled "simulated"; elsewhere a CI with no signal source shows *no data*, never *ok* | Must (if the page stays) |
| FR-80 | **MI overlay**: each service/CI shows the MI(s) it is in, with stage and owner; a service with critical signals and no MI is flagged **"degraded, no MI"** with *Raise / open incident* for authorised roles | Should |
| FR-81 | **Forming major event**: when ≥ N services or ≥ M CIs turn critical within T minutes without a running MI, show a banner with the group and the Commander's correlation (if any) | Could |
| FR-82 | **My services**: filter by the user's support group(s) from the CMDB (covers Network, Messaging, Linux, Windows, Cloud as well as SAP/CRM) | Should |
| FR-83 | **Deep links**, no dashboards: CI → ServiceNow record; host/entity → Dynatrace (or AppD/Splunk) URL from the integration settings | Should |
| FR-84 | **Event-driven refresh**: status changes arrive over the existing SSE stream (alert / problem / MI events); the page re-reads only on reconnect | Should |
| FR-85 | **Lab separation**: CIs marked lab (`mi_env: lab` in AWX, or a CMDB environment value) are shown only under a *Lab* toggle and never counted in production KPIs | Should |
| FR-86 | **Optional enrichment**: the systems YAML (SIDs, family, product, region) is kept only as optional attributes joined by CI name, e.g. to group SAP systems by family; families with a real health adapter (SAP Cloud ALM / Focused Run, Integration Suite message monitoring, Salesforce Trust) may add metrics to the drawer | Could |

### 6.2 Page layout

1. **Header**: counts — services degraded · in an MI · degraded without an MI · no data. Toggles: *My services*,
   *Production / Lab*.
2. **Banner** (FR-81) when a major event may be forming.
3. **Service list** (default view): one row per business service — status, criticality, the MI(s) and their stage,
   the worst signal with its age, owner group. Sorted: degraded-without-MI first, then in-MI, then the rest.
4. **Expand a service** → its CIs (two hops) with each CI's status and signals.
5. **Drawer** for a CI → signals (source, time, text), MI(s), owner, deep links (ServiceNow, monitoring tool),
   optional enrichment (SID, product, family metrics).
6. **Tile view** kept as an alternative for large CI lists (grouped by family or support group).

Dashboard: the *Landscape issues* KPI becomes **Services degraded without an MI**; the card lists them.

### 6.3 Data flow

```
ServiceNow CMDB (services, CIs, rels, support groups) ──► scope cache (refreshed hourly + on demand)
Dynatrace / OpsRamp / ITOM / AppD pollers or webhooks ──► signal events (already NATS/SSE) ──► CI status
Running MIs (mi_incident.impacted_cis, stage, owner)   ──► overlay
optional landscape.yaml (by CI name)                   ──► enrichment only
```
Status is computed in one module and pushed as `service_status` events; the page subscribes over SSE.

### 6.4 Non-goals
Metric charts, SLO dashboards, topology maps beyond two hops, a CMDB editor, alert acknowledgement (all stay in the
customer's monitoring and ServiceNow).

## 7. Decisions

1. Option: **A now (menu removed, 2026-12-08); B later** (Service health, deferred).

Still open for when Service health is picked up (items 2–7):
2. **Scope source** for production: support groups, service criticality, or an explicit list of business services?
3. **Signals to use first**: Dynatrace + ITOM + open P1/P2 (minimum), or all of them including OpsRamp and AppD?
4. **"Degraded, no MI"**: show only, or also offer *Raise incident* / *Propose MI* to the MIM manager?
5. **Forming major event** (FR-81): in scope now, or later?
6. Keep the **SAP systems YAML** as optional enrichment (FR-86), or drop it with the synthetic data?
7. Demo profile: keep the current 55-system synthetic landscape for presentations (clearly labelled), or demo from
   the seeded CMDB only?

## 8. Documents to correct once decided
docs/05 route table (Landscape row), docs/12 §5 (YAML guide), README (Landscape bullet, "42 SAP systems"), doc 01
(add the approved FRs), docs/14 (Dynatrace "Landscape overlay"). Doc 01 FR-13 still mentions "emergency CHG in PDI
for Tier 3", which was removed with FR-76 — corrected in this commit.
