# 16. Remediation through AWX, with secrets from a vault

Runbook steps that touch servers run as **AWX / Ansible Automation Platform job templates** on the customer's
controller. The platform never opens SSH or WinRM itself: AWX reaches the hosts directly (Linux over SSH, Windows
over WinRM) with a machine credential whose key or password comes from a **vault**. What the platform adds is the
control around each run: which hosts, checked how, approved by whom, in what order, verified, rolled back.

## 1. The path of one step

```
runbook step (action linux.service.restart)
  │  mapped in Admin → Remediation → Action mapping?  no → built-in executor (lab and SaaS API actions), as before
  ▼  yes
four checks on every host of the mapped target group            awx_plan activity, before anyone is asked
  1 CMDB impact     host (or its CI) in the MI's impact (context pack, two hops). Setting "CMDB impact check":
                    real_only (default) — when the CMDB names none of the group's hosts for this MI (e.g. an
                    incident without a CI), Lab hosts may run; Real hosts never. all — every host must be named
  2 Target group    in the group; a host marked Real also needs the group's "allow Real" AND the master switch
  3 AWX inventory   present in the one inventory the platform may use
  4 Job template    exists, and prompts for Limit + Variables (+ Job type, Credentials)
  → hosts that fail are left out, with the reason; none left → the step is not run (people take over)
dry run: AWX runs the template in check mode on the targets      shown on the approval card
approval (Tier 2/3, as before)
run                                                              awx_execute activity, never retried by Temporal
  re-check: the approved host list is a ceiling (hosts can drop out, never be added)
  canary host → verify template → batch 2 → verify → …           batch size: Guard rails, capped by the group
  failed job or failed verification → rollback template on that batch → stop → people take over
runbook verification (as before), Monitoring, resolve
```

Every step is in the MI's timeline (`awx_plan`, `awx_batch`, `awx_failed`, `awx_rollback`, `awx_drift`) and in
`mi_rem_run` (phase, AWX job id, hosts, status, the job's condensed output). AWX keeps its own job history; the
platform's jobs carry `mi_incident`, `mi_step` and `mi_action` in their extra variables.

## 2. Admin → Remediation

| Page | What |
|---|---|
| **AWX** | mode (`emulator`, `live`, `off`), URL, API path (`/api/v2`, or `/api/controller/v2` through the AAP 2.5 gateway), OAuth2 token (or the name of a vault secret holding it), inventory, organization, job timeout. **Test AWX**, the job templates with their missing launch prompts, **Sync hosts** |
| **Vault & credentials** | provider: `local` (encrypted in the platform's database), `hashicorp` (HashiCorp Vault or OpenBao, KV v2, token or AppRole, namespace, mount, prefix), `azure` (Azure Key Vault, app registration). Secrets are **write-only**: set, replace, delete, generate an SSH key pair; the list shows names, kinds, user names and SSH public keys with fingerprints, never values. **Machine credentials**: *pushed from vault* (the platform creates/updates the AWX Machine credential `MI - <name>`; AWX stores it encrypted) or *kept in AWX* (an existing AWX credential, e.g. one using AWX's own HashiCorp Vault / Azure Key Vault lookup plugin: no key passes through the platform) |
| **Hosts & target groups** | every host the platform may ever touch: OS, **Lab or Real**, CMDB CI, address, health URL, present in AWX. Synced hosts arrive as **Real** unless AWX marks them `mi_env: lab`; AWX owns address, CI and health URL until an admin edits the host. Target groups: hosts, allow Real, max batch, enabled |
| **Action mapping** | runbook action → job template, verify template, rollback template, target group, credential, dry run on/off, run once (application-level actions such as an SAP job), **allowed variables** (the only step parameters passed to AWX), fixed variables. **Preview** shows which hosts an action would touch for a given MI (no job runs) |
| **Hosts → Test…** (Lab hosts in AWX) | outside any MI: the **connection test** (*Linux - Ping*: SSH, Python, sudo; *Windows - Ping*), or a mapped action as a **dry run** or **for real** (then its verify template), with a `service` value. No CMDB or group check; Real hosts refused; every test is in the audit log and `mi_rem_run` (phase `test`) |
| **Hosts → Trace…** (any host in AWX; read-only) | the connection trace, step by step with timings, hints and raw output: AWX reachable → host here and in AWX's inventory → address here = address in AWX → credential (which one a job would use) exists in AWX (re-pushed if AWX lost it) and its key = the vault's → then **from inside the emulator**: real or emulated, tools (ansible-runner, ansible-playbook, ssh), DNS, TCP, SSH banner, key login (`ssh -vvv`, keys offered, methods allowed), Python 3, `sudo -n`, an Ansible ping at verbosity 3. With your own AWX the last part is the *Linux - Ping* / *Windows - Ping* template launched with verbosity 3 and its job output. **Copy** puts the whole trace on the clipboard |
| **Hosts → Add to AWX inventory** (emulator only) | puts a host from this page into the emulator's inventory as a real SSH/WinRM target (`POST /api/v2/inventories/{id}/hosts/`, as in AWX). With your own AWX the platform never writes its inventory |
| **Guard rails** | dry run before approval, canary first, batch size, stop and roll back on the first failure, **allow Real hosts** (master switch, off by default) |

Vault and remediation settings cannot be changed while impersonating. Every change is in the audit log.

### Least privilege
- **AWX token**: a dedicated user with *Execute* on the mapped templates and *Read* on the inventory; nothing else.
- **Templates**: *Prompt on launch* for Limit, Variables, Job type, Credentials. A launch where AWX ignores the limit is
  cancelled at once.
- **Vault (HashiCorp/OpenBao)**: AppRole with a policy on `<mount>/data/<prefix>*` (read; create/update only if
  secrets are saved from the Cockpit) and `<mount>/metadata/<prefix>*` (list).
- **Azure Key Vault**: *Key Vault Secrets User* (read) or *Secrets Officer* (to save from the Cockpit); the platform
  lists only secrets tagged `owner=mi-platform`.

## 3. Lab and real hosts side by side

The AWX emulator (`mock-awx`, port 8900) speaks the AWX API v2 subset the platform uses, with the inventory **MI Lab**:

| Host | | How it runs |
|---|---|---|
| `vm-sap-app-01` | Lab, Linux | emulated: the SAP playbooks call the SAP lab (S3's cancel / restart WPs / reschedule) |
| `lab-linux-1`, `lab-linux-2` | Lab, Linux | emulated, **or real** containers with sshd and the `orders-api` service (`LAB_LINUX_REAL=1`) |
| `win-app-01` | Lab, Windows | emulated (WinRM playbooks are real and run against a real Windows host in AWX) |
| `mail-gw-01` | Real | shows the guard: never touched while Real hosts are not allowed |

Real lab hosts with docker compose:

```bash
LAB_LINUX_REAL=1 docker compose --profile lab up -d --build
```

The API writes the public key of the vault secret `lab-linux-ssh` (generated at first start) to the shared volume
`/lab-keys`; the containers authorise it for the user `mi-automation`. The emulator then runs the real playbooks from
`automation/playbooks/` with ansible-runner over SSH. Your own Linux VM joins the same way: copy the public key from
Admin → Vault into `authorized_keys`, add the host as **Lab** with its CI in Hosts, in the AWX inventory and in a
target group. With your real AWX, point Admin → AWX at it and add the playbooks as a project (job templates as in
the emulator, all with prompts on launch).

## 3a. Your own Linux host with the emulator (quick test)
1. On the host: user `mi-automation`, `/etc/sudoers.d/mi-automation` = `mi-automation ALL=(ALL) NOPASSWD: ALL`,
   Python 3, and the public key of the vault secret `lab-linux-ssh` (Vault → *Copy public key*) in
   `~mi-automation/.ssh/authorized_keys` (700 / 600).
2. Hosts → *Add host…*: name, Linux, **Lab**, address (`ip` or `ip:port`); CI optional. Then *Add to AWX inventory*.
3. Hosts → *Test…*: connection test → dry run of *Restart a Linux service* with `service` = e.g. `nginx` → for real.
4. For MIs: add the host to the *Lab Linux* group. An incident without a CI (or whose CI names none of the group's
   hosts) may then restart the service on it after approval; one naming other hosts targets only those.

### Self-healing
- A credential the platform pushed that is gone from AWX (e.g. the emulator lost its state file) is pushed again on
  the next run instead of failing the job.
- Saving a host you added to the emulator updates the emulator's copy (address, port, OS) — before, the emulator kept
  the address from the first *Add to AWX inventory*.

## 3b. From a ServiceNow ticket to a restarted service (any host, any service)
1. **Host ready**: Admin → Hosts (Lab), *Add to AWX inventory* (emulator), **Trace…** all green.
2. **Runbook**: Admin → Remediation → **Runbooks → New service runbook**: service (e.g. `nginx`), host(s), CMDB CI
   (optional), approval tier. The platform writes `RB-SVC-nnn`:
   - symptoms: "<service> down / not running / stopped / unavailable / failed", "<service> down on <host>", plus yours;
   - diagnostic **D1** `host.service.status` — a read-only AWX job (*Linux - Check service*) on the runbook's hosts;
     `min_positive: 1`, so the ticket alone is enough (no monitoring alert needed);
   - remediation **R1** `linux.service.restart` (or `windows.service.restart`) with `service` and `hosts`: only the
     runbook's hosts are targeted, even if the action's target group holds more;
   - verify: `host.service.status` → `not_running == 0`.
   It is stored in `mi_runbook`, live in every process within ~2 s (no restart), and the hosts are added to the
   restart action's target group. *View / edit* shows the YAML; file runbooks under `knowledge/` are listed read-only.
3. **Ticket**: a P1/P2 incident in ServiceNow whose short description contains one of the symptoms (and, if the
   runbook has a CI, that CI or none) — or *Raise test incident…* on the runbook.
4. **Flow**: intake → triage → declare (approval) → investigation → D1 finds the service down → runbook match →
   AWX plan (four checks + dry run) on the approval card → approve → restart (canary, batches, verify) → runbook
   verification → Monitoring → **Mark resolved** (ends the monitoring window early) or the window elapses → resolve
   in ServiceNow → RCA.
5. **Artifacts**: the MI timeline (every step, AWX jobs), war-room transcript, executive and war-room updates, AWX
   job output (`mi_rem_run`, AWX), the ServiceNow incident (work notes, close code and notes), the **RCA report**
   (five whys, fishbone, timeline, metrics; Report tab, PDF/print, e-mail) and the **problem record** (cause and fix
   notes, work note, `RCA-<INC>.html` attached, linked from the incident).

## 4. Scenario S4: Orders API down on the Linux hosts

1. The fault is injected **through AWX** (*Linux - Stop service* on `lab-linux-1`), so it is real on real hosts.
2. Monitoring raises *OrdersApiDown*; a P1 opens in ServiceNow on `lab-orders-api` (runs on `lab-linux-1/2`).
3. RB-LAB-001 matches (health URLs + alert), proposes R1 *Restart orders-api* (`linux.service.restart`).
4. The approval card shows **What AWX will do**: the four checks, both hosts as targets, dry run *would change*,
   order *canary lab-linux-1 → batch 2 lab-linux-2*.
5. After approval: canary restarted and verified (*Linux - Check service*: service running and health 200), then
   lab-linux-2; the runbook check (every host healthy) passes; Monitoring; resolve; RCA.

Failure demo: `POST :8900/_lab/fail-next {"host":"lab-linux-2"}` after the dry run makes batch 2 unreachable: the
rollback template runs on lab-linux-2, the step stops and the MI waits for people (Mark resolved).

## 5. Files
`mi/vault.py` (providers), `mi/clients/awx.py` (client), `mi/remediation.py` (checks, plan, run, sync, defaults),
`mi/mocks/awx_app.py` (emulator), `mi/api/remediation_api.py` (Admin API), `automation/playbooks/*.yml`,
`docker/lab-linux/` (lab host image), `knowledge/runbooks/RB-LAB-001-…`, workflow patch `awx-remediation-v1`.

## 6. API
| Method | Path | |
|---|---|---|
| GET | `/api/admin/remediation` | hosts, groups, mappings, credentials, modes |
| POST | `/api/admin/remediation/awx/test` · `/awx/sync-hosts` · `/defaults` | test; sync inventory; load lab defaults |
| GET | `/api/admin/remediation/awx/templates` | templates with missing prompts |
| PUT/DELETE | `/api/admin/remediation/{hosts,groups,credentials,actions}[/{key}]` | edit |
| POST | `/api/admin/remediation/credentials/{name}/sync` | push to / link in AWX |
| POST | `/api/admin/remediation/actions/{key}/preview` | `{incident}` → the four checks, no job |
| GET/PUT/DELETE | `/api/admin/vault[/{name}]`, POST `/api/admin/vault/{name}/generate-ssh`, POST `/api/admin/vault/test` | secrets (write-only) |
| GET | `/api/mi/{number}/awx-runs` | the MI's AWX jobs |

## 7. Strategy: decision layer here, execution layer in your AWX
In production AWX is hosted outside the platform and owns the job templates, playbooks, inventories and credentials.
The platform keeps the **decision layer**: runbooks (symptoms, diagnostics, which action, verification), the four
checks, approvals, and the record of what ran (change control stays in ServiceNow, §9). It launches **job templates by name** and reads the
results; it does not ship playbooks to production. Lab/dev-only features (the AWX emulator running the playbooks in
`automation/playbooks` over SSH, lab hosts, *Add to AWX inventory*, *Trace*) stay for lab/test/dev.

### Runbooks in a separate Git repository
Admin → Connections → **Runbooks in Git**. Modes: *emulator* (a local bare repository seeded with the sample
runbooks — real git, no server), *live* (your repository, HTTPS token or SSH key from the vault), *off* (the platform's
own `knowledge/runbooks`). Runbooks are pulled at start-up, with **Pull now**, and on every push to the branch (webhook
`/api/hooks/git`). A runbook written in the Cockpit is a *draft* until committed: **Commit to Git** (direct) or **Push
for review** (`mi/<id>-<time>` branch, compare link for GitHub/GitLab); once the branch is merged and pulled, the
draft is dropped. Runbooks pages show where each runbook comes from (Git / Cockpit draft / file).

**Where the platform's copy is.** The platform pulls into its own working copy, not into anyone's clone:
`.native/state/runbooks-git/work/` (native) or `/app/state/runbooks-git/work/` in the `api` container (Docker,
volume `mistate`). In *emulator* mode the repository itself is also there (`remote.git`): clone
`file://…/runbooks-git/remote.git` to edit it. A runbook whose front matter does not parse is skipped (the others keep
working) and listed on both pages with the file's line, the line's text, and the commit and author that last
changed it; *View the file* shows it with the line marked. Fix it in the repository and push (the next pull clears
it), or **Remove from the repository**: a commit deleting the file is pushed (direct) or a review branch (branch), as
with *Commit to Git*; undo with `git revert`. Deleting the file in the platform's working copy does not help: every
pull resets the copy to the repository.

## 8. Knowledge from the RAG agent
The platform does not build an index and does not connect to documentation systems: it asks your **RAG agent**
(A2A or REST), which ingests Confluence, SharePoint and anything else, applies document permissions and returns cited
passages. Used by: the Context agent (*Knowledge* in the MI's Context tab), the war room (`@mi how do we …?` answered
with sources) and the RCA (*Knowledge consulted*). In the demo the RAG agent is an emulator over synthetic Northwind
pages (`mi/mocks/corpus.py`); switch it to *live* with its URL and key. (Direct Confluence and SharePoint search was
tried and removed: it duplicated the RAG agent's results and bypassed its document permissions.)

## 9. AWX results and change records
Every job (check, dry run, canary, batch, verify, rollback) is kept with template, hosts, status, time, per-host
result and output, and shown on the MI (**Remediation jobs** tab, *output* drawer). A work note per job goes to the
incident; the RCA lists the jobs (*Remediation executed (AWX)*) and the problem's work note lists them too.

**Change control is outside the platform.** Your ServiceNow change process (and AWX, if it gates its jobs on a
change) raises, approves and closes changes; the platform never does. It only **links** change numbers it sees —
in an AWX job's extra vars (e.g. a survey's `change_number`) or output, in war-room messages (Cockpit or Teams), or
typed in *Link a change* on the MI — and reads them from ServiceNow (description, type, state, approval, close code).
They show under **Change records** on the Remediation jobs tab, as `change_linked` on the timeline, and in the RCA.
Lab: `POST :8900/_lab/template-vars {"template": "Linux - Restart service", "extra_vars": {"change_number": "CHG…"}}`
makes the AWX emulator carry a change number the way your AWX would.

| Method | Path | |
|---|---|---|
| GET | `/api/admin/rbgit` · POST `/api/admin/rbgit/pull` · POST `/api/admin/runbooks/{id}/push` | Git status, pull, commit/push |
| GET | `/api/admin/runbook-problems` · `/api/admin/rbgit/file?path=` · POST `/api/admin/rbgit/remove {path}` | runbook files that could not be read (skipped; file line, error, last commit and author shown on Runbooks and Runbooks in Git) · the raw file from the platform's working copy · delete a runbook file from the repository |
| GET/POST | `/api/mi/{number}/changes` · DELETE `/api/mi/{number}/changes/{chg}` | changes linked to the MI (read from ServiceNow) |
| POST | `/api/hooks/git` | push webhook |
| POST | `/api/admin/knowledge/test/rag` · `/api/admin/knowledge/search` | test, search |

### Decisions (production)
1. Canary, batches and verification stay sequenced by the platform (not an AWX workflow template).
2. Lab vs production hosts: the host's `mi_env` variable (Lab / Real), with Real off by the master switch.
3. Change control stays in ServiceNow (and AWX); the platform reads and links change records only.

## 10. Test it end to end with your own nginx host (lab/dev, AWX emulator)

What happens: nginx stops → a ticket arrives → the MI is declared (human) → an AWX *Check service* job confirms
nginx is down → the runbook matches → dry run → restart approved (human) → restart job → check job → monitoring →
**resolved automatically**, with the check output in the ServiceNow close notes and the RCA. Declaration is always a
human decision; nothing else needs a click.

**On the device** (Linux with systemd and nginx): a user for automation (e.g. `mi-automation`) with your SSH public
key in `~/.ssh/authorized_keys`, `python3`, and sudo for Ansible's privilege escalation (`NOPASSWD: ALL` for that user
on a lab box, or put its sudo password in the vault secret). The machine running the AWX emulator must reach it on
port 22.

**In the Cockpit**
1. Admin → Remediation → **AWX**: mode *emulator*.
2. **Vault & credentials**: add a vault secret (user, SSH private key, sudo password if needed), then an AWX
   credential (OS Linux, source = that secret, privilege escalation *sudo*). Jobs use the credential mapped on the
   action (Action mapping → `linux.service.restart`), else the first Linux credential: set your credential there,
   or authorise the existing lab key on your device.
3. **Hosts & target groups → Add host**: name (e.g. `dev-web-01`), OS Linux, **Lab**, address (IP or DNS), CMDB CI
   optional (Lab hosts skip the CMDB check), **Health URL** e.g. `http://10.0.0.5/` (optional; without it the check
   is `systemctl is-active nginx` only). Then **Add to AWX inventory**, **Trace…** (every step green) and
   **Test… → ping**. Hosts you add are always reached over real SSH.
   Then **Test… → Service status (read-only check)** with the service name (`nginx`): it answers "nginx is active on
   dev-web-01", or the reason it isn't ("nginx is inactive … (systemctl is-active exit 3)", "… exit 4: no such unit").
   The service name is required for every service test: only the built-in lab hosts fall back to the demo's
   `orders-api`.
4. **Runbooks → New service runbook…**: service `nginx`, host `dev-web-01`, tier 2. It writes the symptoms ("nginx
   down on dev-web-01"…), the AWX check, the restart with approval and the verification, and puts the host in the
   restart action's target group. With Runbooks in Git on: *Commit to Git*.
5. For a quick test: Admin → **Workflow editor → Verify and monitor** → monitoring minutes 1 (default 10).

**Run it**
1. On the device: `sudo systemctl stop nginx`.
2. Runbooks → the new runbook → **Raise test incident…** (P1). It creates the ServiceNow ticket a monitoring tool
   would raise (in production Dynatrace / OpsRamp / ITOM does this; the platform does not watch hosts itself).
3. **Approvals**: declare the MI. The Runbook agent runs the check job (nginx stopped → match), the approval card shows
   the target host, the dry-run result and the plan. Approve.
4. Watch the MI: **Remediation jobs** tab (dry run, restart, check, with output), timeline, then *Monitoring* and
   *Resolved*. In ServiceNow the incident's close notes carry the fix job, the check job and its output.

**If something fails**: Trace (SSH, key, python3, sudo); "not checked (Real host)" means the host is marked Real;
a failed check after a good restart usually means a wrong Health URL.

## 11. AWX catalog: finding the right job template fast (Admin → Remediation → AWX catalog)

The platform decides *what* to do (runbook → action, e.g. `linux.service.restart` with `service: nginx`); AWX holds
*how* (job templates, playbooks, inventories, credentials). With thousands of templates and runbooks, nothing is
searched in AWX at incident time: a **local catalog** of the templates' metadata (the playbooks stay in AWX and run
there) and a **runbook index** are searched in milliseconds (measured: 5,000 templates ≈ 8 ms, 5,000 runbooks ≈ 3 ms).

**What is catalogued.** Every job template with the label `mi-remediation` (setting; empty = every template the AWX
user can read): name, description, labels, survey, inventory, project and its Git revision (`scm_revision`), playbook.
Structured fields come from labels — `mi-action:<action>`, `mi-os:<linux|windows|sap>`, `mi-service:<name>`,
`mi-tier:<n>`, `mi-read-only` — else from the template named in Action mapping, else from the name
("Windows - Restart service").

**Kept current, three ways**
| Way | When | Cost |
|---|---|---|
| Webhook `POST /api/hooks/awx` (header `X-MI-Token`) | AWX notification of type Webhook on project-update success (Notifications → Add; then on each project: Notifications → Success) | immediate |
| Activity stream `GET /activity_stream/?id__gt=<last>&order_by=id` | every *Check AWX for changes every* seconds (60) — catches edits in the AWX UI too | one small call |
| Full pass (all templates and surveys) | every *Full comparison every* hours (24), when the watermark is lost, or *Full sync* | ≈ 20 s for 5,000 templates |

A template created, changed or deleted in AWX, or a project update (new playbook revision), is in the catalog within a
second (webhook) or a minute (activity stream).

**How the Runbook agent uses it**
1. From the ticket and the MI it reads the **CIs**, the **service** (one a runbook or template knows, else
   "*word* down / not running") and the **hosts** (Admin → Hosts names or their CI).
2. **Runbook index** (Postgres full text + structured fields, rebuilt when runbooks change): a runbook bound to other
   CIs, written for other hosts than the ones named, or for another service is never chosen.
3. No written runbook fits, but the service and hosts are known and the hosts are in the restart action's target group:
   it **proposes a runbook from the catalog** (marked "from the AWX catalog": read-only check first, restart with
   approval, verification by the check) — same safety as a written one.
4. **Planning a step** (approval card): the template is taken from the catalog — one **made for the service**
   (`mi-service:nginx`) before the generic one for the action — and read live from AWX before anyone approves (a stale
   catalog entry falls back to the Action mapping's template, with a note). The card says which template and why.

Action mapping stays the rule for *whether* an action may run, on which target group and with which credential; the
catalog only chooses *which* template does it. Lab: the AWX emulator has labels, surveys, projects, the activity
stream, `POST /projects/{id}/update/`, notifications (`POST /_lab/notify {url, headers}`) and
`POST /_lab/catalog/generate {count}` for scale tests.

| Method | Path | |
|---|---|---|
| GET | `/api/admin/awx-catalog?q=` | status and templates |
| POST | `/api/admin/awx-catalog/sync?full=0\|1` | change sync / full sync |
| POST | `/api/admin/awx-catalog/search {text, action, os, service}` | what the agent would find and launch |
| POST | `/api/hooks/awx` | AWX notification webhook |
