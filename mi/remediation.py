"""Remediation through AWX: which hosts the platform may touch, with what, and how.

A runbook step (e.g. action `linux.service.restart`) runs through AWX only if Admin → Remediation maps it to a job
template. Before anything runs, every host must pass four checks:

    1. CMDB impact     the host (or its CI) is in the MI's impact from the CMDB (context pack)
    2. Target group    the host is in the target group mapped to the action; a host marked Real also needs the
                       group's "allow Real hosts" and the master switch
    3. AWX inventory   the host is in the AWX inventory the platform is allowed to use
    4. Job template    the action is mapped to an existing template that prompts for limit / variables / job type

Hosts that fail a check are left out (and listed, with the reason). With no host left, the step does not run.

Then, before approval, AWX runs the template in check mode on the targets (dry run): the approver sees what would
change. After approval: the canary host first, verified, then the rest in batches; each batch is verified; on a
failure the rollback template runs on that batch and the step stops. The approved target list is a ceiling: hosts are
re-checked before the run and can drop out, never be added.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable

from mi import db, events

log = logging.getLogger("mi.remediation")
AGENT = "svc-executor"

SQL = """
CREATE TABLE IF NOT EXISTS mi_rem_host (
  name TEXT PRIMARY KEY,
  os TEXT NOT NULL DEFAULT 'linux',          -- linux | windows
  address TEXT NOT NULL DEFAULT '',
  ci TEXT NOT NULL DEFAULT '',
  env TEXT NOT NULL DEFAULT 'real',          -- lab | real
  health_url TEXT NOT NULL DEFAULT '',
  notes TEXT NOT NULL DEFAULT '',
  awx_id INT,
  in_awx BOOLEAN NOT NULL DEFAULT false,
  source TEXT NOT NULL DEFAULT 'manual',     -- awx | manual
  synced_at TIMESTAMPTZ,
  updated_by TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS mi_rem_group (
  name TEXT PRIMARY KEY,
  description TEXT NOT NULL DEFAULT '',
  hosts JSONB NOT NULL DEFAULT '[]',
  allow_real BOOLEAN NOT NULL DEFAULT false,
  max_batch INT NOT NULL DEFAULT 5,
  enabled BOOLEAN NOT NULL DEFAULT true,
  updated_by TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS mi_rem_credential (
  name TEXT PRIMARY KEY,
  os TEXT NOT NULL DEFAULT 'linux',
  source TEXT NOT NULL DEFAULT 'platform',   -- platform = pushed from the vault · awx = kept in AWX (its own vault lookup)
  vault_secret TEXT NOT NULL DEFAULT '',
  awx_name TEXT NOT NULL DEFAULT '',
  become BOOLEAN NOT NULL DEFAULT true,
  awx_id INT,
  synced_at TIMESTAMPTZ,
  sync_error TEXT,
  updated_by TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS mi_rem_action (
  action TEXT PRIMARY KEY,                   -- runbook action key, e.g. linux.service.restart
  label TEXT NOT NULL DEFAULT '',
  template TEXT NOT NULL,
  verify_template TEXT NOT NULL DEFAULT '',
  rollback_template TEXT NOT NULL DEFAULT '',
  target_group TEXT NOT NULL,
  credential TEXT NOT NULL DEFAULT '',
  check_mode BOOLEAN NOT NULL DEFAULT true,
  run_once BOOLEAN NOT NULL DEFAULT false,   -- acts on an application, not each host: one host is enough
  extra_vars JSONB NOT NULL DEFAULT '{}',
  allowed_vars JSONB NOT NULL DEFAULT '[]',
  enabled BOOLEAN NOT NULL DEFAULT true,
  updated_by TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS mi_rem_run (
  id BIGSERIAL PRIMARY KEY,
  incident TEXT,
  step_id TEXT,
  action TEXT,
  approval_id TEXT,
  phase TEXT NOT NULL,                       -- check | canary | batch | verify | rollback | test
  template TEXT,
  job_id INT,
  job_type TEXT,
  hosts JSONB NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'pending',
  started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  ended_at TIMESTAMPTZ,
  summary JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS mi_rem_run_incident ON mi_rem_run (incident, id);
ALTER TABLE mi_rem_credential ADD COLUMN IF NOT EXISTS pushed_fp TEXT;
"""


def _set(key: str, default: Any = None) -> Any:
    from mi import runtime
    v = runtime.get(key)
    return default if v in (None, "") else v


def _awx():
    from mi.clients.awx import Awx
    return Awx()


def _iso(r: dict) -> dict:
    return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in r.items()}


# ------------------------------------------------------------------ admin data
def hosts() -> list[dict]:
    return [_iso(r) for r in db.q("SELECT * FROM mi_rem_host ORDER BY name")]


def groups() -> list[dict]:
    return [_iso(r) for r in db.q("SELECT * FROM mi_rem_group ORDER BY name")]


def actions_map() -> list[dict]:
    return [_iso(r) for r in db.q("SELECT * FROM mi_rem_action ORDER BY action")]


def credentials() -> list[dict]:
    return [_iso(r) for r in db.q("SELECT * FROM mi_rem_credential ORDER BY name")]


def action(key: str) -> dict | None:
    return db.q1("SELECT * FROM mi_rem_action WHERE action=%s", (key,))


def group(name: str) -> dict | None:
    return db.q1("SELECT * FROM mi_rem_group WHERE name=%s", (name,))


def save_host(h: dict, by: str) -> dict:
    name = str(h.get("name", "")).strip()
    if not name:
        raise ValueError("host name is required")
    env = h.get("env", "real")
    if env not in ("lab", "real"):
        raise ValueError("env: lab or real")
    os_ = h.get("os", "linux")
    if os_ not in ("linux", "windows"):
        raise ValueError("os: linux or windows")
    row = db.q1("INSERT INTO mi_rem_host (name, os, address, ci, env, health_url, notes, updated_by) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (name) DO UPDATE SET os=EXCLUDED.os, "
                "address=EXCLUDED.address, ci=EXCLUDED.ci, env=EXCLUDED.env, health_url=EXCLUDED.health_url, "
                "notes=EXCLUDED.notes, updated_by=EXCLUDED.updated_by, updated_at=now(), "
                "source=CASE WHEN mi_rem_host.source='awx' THEN 'awx+admin' ELSE mi_rem_host.source END RETURNING *",
                (name, os_, h.get("address", ""), h.get("ci", ""), env, h.get("health_url", ""), h.get("notes", ""), by))
    from mi import runtime
    runtime.audit(by, "remediation", f"host {name}", f"saved ({env}, {os_}, CI {h.get('ci') or '—'})")
    from mi.clients.awx import mode
    if mode() == "emulator" and row["in_awx"] and (row["awx_id"] or 0) >= 100:   # a host you added: same address there
        try:
            push_host(name, by)
            row = db.q1("SELECT * FROM mi_rem_host WHERE name=%s", (name,))
        except Exception as exc:
            log.warning("could not update %s in the emulator: %s", name, exc)
    return _iso(row)


def delete_host(name: str, by: str) -> None:
    """Delete a host. With the AWX emulator it also leaves the emulator's inventory (else the next sync brings it
    back). With your own AWX a host that comes from its inventory is AWX's: remove it there."""
    from mi import runtime
    from mi.clients import awx as awx_mod
    h = db.q1("SELECT * FROM mi_rem_host WHERE name=%s", (name,))
    if not h:
        return
    note = ""
    if awx_mod.mode() == "emulator":
        try:
            cli = _awx()
            for inv in cli._all("inventories/"):
                for x in cli.hosts(inv["id"]):
                    if x["name"] == name:
                        cli.delete_host(x["id"])
                        note = f"; removed from the emulator's inventory {inv['name']}"
        except Exception as exc:                   # built-in lab hosts can't leave the emulator: say so
            raise ValueError(f"{name} could not be removed from the AWX emulator: {exc}") from exc
    elif h["in_awx"] and h["source"] == "awx":
        raise ValueError(f"{name} comes from your AWX inventory: remove it in AWX (the next sync would bring it back)")
    db.q("DELETE FROM mi_rem_host WHERE name=%s RETURNING 1", (name,))
    runtime.audit(by, "remediation", f"host {name}", "deleted" + note)


def save_group(g: dict, by: str) -> dict:
    name = str(g.get("name", "")).strip()
    if not name:
        raise ValueError("group name is required")
    hs = [str(x).strip() for x in (g.get("hosts") or []) if str(x).strip()]
    row = db.q1("INSERT INTO mi_rem_group (name, description, hosts, allow_real, max_batch, enabled, updated_by) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (name) DO UPDATE SET description=EXCLUDED.description, "
                "hosts=EXCLUDED.hosts, allow_real=EXCLUDED.allow_real, max_batch=EXCLUDED.max_batch, "
                "enabled=EXCLUDED.enabled, updated_by=EXCLUDED.updated_by, updated_at=now() RETURNING *",
                (name, g.get("description", ""), json.dumps(hs), bool(g.get("allow_real")),
                 max(1, int(g.get("max_batch") or 5)), g.get("enabled", True) is not False, by))
    from mi import runtime
    runtime.audit(by, "remediation", f"target group {name}", f"saved: {len(hs)} host(s), Real {'allowed' if g.get('allow_real') else 'not allowed'}")
    return _iso(row)


def delete_group(name: str, by: str) -> None:
    used = db.q1("SELECT action FROM mi_rem_action WHERE target_group=%s LIMIT 1", (name,))
    if used:
        raise ValueError(f"used by action {used['action']}: change that mapping first")
    db.q("DELETE FROM mi_rem_group WHERE name=%s RETURNING 1", (name,))
    from mi import runtime
    runtime.audit(by, "remediation", f"target group {name}", "deleted")


def save_action(a: dict, by: str) -> dict:
    key = str(a.get("action", "")).strip()
    if not key or not a.get("template") or not a.get("target_group"):
        raise ValueError("action, job template and target group are required")
    if not group(a["target_group"]):
        raise ValueError(f"no target group '{a['target_group']}'")
    allowed = a.get("allowed_vars") or []
    if isinstance(allowed, str):
        allowed = [x.strip() for x in allowed.split(",") if x.strip()]
    xv = a.get("extra_vars") or {}
    if isinstance(xv, str):
        xv = json.loads(xv or "{}")
    row = db.q1("INSERT INTO mi_rem_action (action, label, template, verify_template, rollback_template, target_group, "
                "credential, check_mode, run_once, extra_vars, allowed_vars, enabled, updated_by) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (action) DO UPDATE SET label=EXCLUDED.label, "
                "template=EXCLUDED.template, verify_template=EXCLUDED.verify_template, "
                "rollback_template=EXCLUDED.rollback_template, target_group=EXCLUDED.target_group, "
                "credential=EXCLUDED.credential, check_mode=EXCLUDED.check_mode, run_once=EXCLUDED.run_once, "
                "extra_vars=EXCLUDED.extra_vars, allowed_vars=EXCLUDED.allowed_vars, enabled=EXCLUDED.enabled, "
                "updated_by=EXCLUDED.updated_by, updated_at=now() RETURNING *",
                (key, a.get("label", ""), a["template"], a.get("verify_template", ""), a.get("rollback_template", ""),
                 a["target_group"], a.get("credential", ""), a.get("check_mode", True) is not False,
                 bool(a.get("run_once")), json.dumps(xv), json.dumps(allowed), a.get("enabled", True) is not False, by))
    from mi import runtime
    runtime.audit(by, "remediation", f"action {key}", f"→ AWX '{a['template']}' on group '{a['target_group']}'")
    return _iso(row)


def delete_action(key: str, by: str) -> None:
    db.q("DELETE FROM mi_rem_action WHERE action=%s RETURNING 1", (key,))
    from mi import runtime
    runtime.audit(by, "remediation", f"action {key}", "mapping deleted (the built-in executor runs it, if it can)")


def save_credential(c: dict, by: str) -> dict:
    name = str(c.get("name", "")).strip()
    if not name:
        raise ValueError("credential name is required")
    src = c.get("source", "platform")
    if src == "platform" and not c.get("vault_secret"):
        raise ValueError("name the vault secret that holds the key or password")
    if src == "awx" and not c.get("awx_name"):
        raise ValueError("name the AWX credential")
    row = db.q1("INSERT INTO mi_rem_credential (name, os, source, vault_secret, awx_name, become, updated_by) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (name) DO UPDATE SET os=EXCLUDED.os, source=EXCLUDED.source, "
                "vault_secret=EXCLUDED.vault_secret, awx_name=EXCLUDED.awx_name, become=EXCLUDED.become, "
                "updated_by=EXCLUDED.updated_by, updated_at=now() RETURNING *",
                (name, c.get("os", "linux"), src, c.get("vault_secret", ""), c.get("awx_name", ""),
                 c.get("become", True) is not False, by))
    from mi import runtime
    runtime.audit(by, "remediation", f"credential {name}", f"saved ({src})")
    return _iso(row)


def delete_credential(name: str, by: str) -> None:
    db.q("DELETE FROM mi_rem_credential WHERE name=%s RETURNING 1", (name,))
    from mi import runtime
    runtime.audit(by, "remediation", f"credential {name}", "deleted (the AWX credential is left in AWX)")


# ------------------------------------------------------------------ AWX sync
def sync_hosts(by: str = "system") -> dict:
    """Read the allowed AWX inventory: add hosts we don't know (as Real, so nothing runs on them until an admin says
    otherwise), mark those that left the inventory. Admin-edited fields are kept."""
    cli = _awx()
    inv_name = _set("awx_inventory", "MI Lab")
    inv = cli.inventory(inv_name)
    if not inv:
        raise ValueError(f"AWX inventory '{inv_name}' not found")
    seen = []
    for h in cli.hosts(inv["id"]):
        try:
            v = json.loads(h.get("variables") or "{}") if isinstance(h.get("variables"), str) else (h.get("variables") or {})
        except ValueError:
            v = {}
        os_ = "windows" if str(v.get("ansible_connection", "")).lower() in ("winrm", "psrp") else "linux"
        env = v.get("mi_env") if v.get("mi_env") in ("lab", "real") else "real"
        db.q("INSERT INTO mi_rem_host (name, os, address, ci, env, health_url, awx_id, in_awx, source, synced_at, updated_by) "
             "VALUES (%s,%s,%s,%s,%s,%s,%s,true,'awx',now(),%s) ON CONFLICT (name) DO UPDATE SET awx_id=EXCLUDED.awx_id, "
             "in_awx=true, synced_at=now(), "          # AWX owns these until an admin edits the host here
             "address=CASE WHEN mi_rem_host.source='awx' THEN EXCLUDED.address ELSE COALESCE(NULLIF(mi_rem_host.address,''), EXCLUDED.address) END, "
             "ci=CASE WHEN mi_rem_host.source='awx' THEN EXCLUDED.ci ELSE COALESCE(NULLIF(mi_rem_host.ci,''), EXCLUDED.ci) END, "
             "env=CASE WHEN mi_rem_host.source='awx' THEN EXCLUDED.env ELSE mi_rem_host.env END, "
             "health_url=CASE WHEN mi_rem_host.source='awx' THEN EXCLUDED.health_url ELSE COALESCE(NULLIF(mi_rem_host.health_url,''), EXCLUDED.health_url) END RETURNING 1",
             (h["name"], os_, str(v.get("ansible_host", "")), str(v.get("mi_ci", "")), env,
              str(v.get("mi_health_url", "")), h["id"], by))
        seen.append(h["name"])
    gone = db.q("UPDATE mi_rem_host SET in_awx=false WHERE in_awx AND NOT (name = ANY(%s)) RETURNING name", (seen,))
    return {"inventory": inv_name, "hosts": len(seen), "left_inventory": [r["name"] for r in gone]}


def push_host(name: str, by: str, port: int | None = None) -> dict:
    """Add a host from Admin → Hosts to the AWX inventory. Only with the built-in AWX emulator: with your own AWX the
    inventory is yours (often from SCM or a dynamic source), so the platform reads it and never writes to it."""
    from mi.clients.awx import mode
    if mode() != "emulator":
        raise ValueError("with your own AWX, add the host to its inventory there (or its inventory source), then Sync hosts")
    h = db.q1("SELECT * FROM mi_rem_host WHERE name=%s", (name,))
    if not h:
        raise ValueError(f"no host '{name}' in Admin → Hosts")
    addr, _, p = (h["address"] or name).partition(":")
    win = h["os"] == "windows"
    v = {"ansible_host": addr, "ansible_port": int(p or port or (5986 if win else 22)), "mi_emulated": False,
         "mi_env": h["env"], "mi_ci": h["ci"] or name}
    if win:
        v.update(ansible_connection="winrm", ansible_winrm_transport="ntlm", ansible_winrm_server_cert_validation="ignore")
    if h["health_url"]:
        v["mi_health_url"] = h["health_url"]
    cli = _awx()
    inv = cli.inventory(_set("awx_inventory", "MI Lab"))
    if not inv:
        raise ValueError("AWX inventory not found")
    have = next((x for x in cli.hosts(int(inv["id"])) if x["name"] == name), None)
    if have:
        if int(have["id"]) < 100:
            raise ValueError(f"{name} is a built-in lab host of the emulator: its connection can't be changed")
        cli.update_host(int(have["id"]), v)
        what = "updated in"
    else:
        cli.add_host(int(inv["id"]), name, v)
        what = "added to"
    from mi import runtime
    runtime.audit(by, "remediation", f"host {name}", f"{what} the AWX emulator's inventory ({addr}:{v['ansible_port']}, real)")
    return sync_hosts(by)


def sync_credential(name: str, by: str) -> dict:
    c = db.q1("SELECT * FROM mi_rem_credential WHERE name=%s", (name,))
    if not c:
        raise ValueError(f"no credential '{name}'")
    cli = _awx()
    try:
        if c["source"] == "awx":
            found = cli.credential(c["awx_name"])
            if not found:
                raise ValueError(f"AWX credential '{c['awx_name']}' not found")
            cid = int(found["id"])
            data = {}
        else:
            from mi import vault
            data = vault.read(c["vault_secret"])
            if c["os"] == "windows":
                inputs = {"username": data.get("username", ""), "password": data.get("password", "")}
            else:
                inputs = {"username": data.get("username", "")}
                if data.get("ssh_key"):
                    inputs["ssh_key_data"] = data["ssh_key"]
                    if data.get("passphrase"):
                        inputs["ssh_key_unlock"] = data["passphrase"]
                if data.get("password"):
                    inputs["password"] = data["password"]
                if c["become"]:
                    inputs["become_method"] = "sudo"
                    if data.get("become_password"):
                        inputs["become_password"] = data["become_password"]
            if not inputs.get("username"):
                raise ValueError(f"vault secret '{c['vault_secret']}' has no username")
            cid = cli.upsert_machine_credential(f"MI - {name}", _set("awx_organization", "Northwind"), inputs,
                                                f"Pushed by the MI platform from its vault ({c['vault_secret']})")
        fp = ""
        if c["source"] == "platform" and data.get("ssh_key"):
            from mi import vault as _v
            fp = _v.ssh_public(data["ssh_key"], data.get("passphrase", ""))[1]
        db.q("UPDATE mi_rem_credential SET awx_id=%s, synced_at=now(), sync_error=NULL, pushed_fp=%s WHERE name=%s RETURNING 1",
             (cid, fp or None, name))
        from mi import runtime
        runtime.audit(by, "remediation", f"credential {name}", f"synced to AWX (id {cid})")
        return {"ok": True, "awx_id": cid}
    except Exception as exc:
        db.q("UPDATE mi_rem_credential SET sync_error=%s WHERE name=%s RETURNING 1", (str(exc)[:300], name))
        return {"ok": False, "error": str(exc)[:300]}


def _credential_id(name: str) -> int | None:
    if not name:
        return None
    c = db.q1("SELECT * FROM mi_rem_credential WHERE name=%s", (name,))
    if not c:
        raise ValueError(f"credential '{name}' is not defined in Admin → Remediation")
    if c["awx_id"]:
        try:                                       # AWX may have lost it (emulator state reset, deleted in AWX)
            if _awx().credential(int(c["awx_id"])):
                return int(c["awx_id"])
            log.warning("credential %s (AWX id %s) is gone from AWX: pushing it again", name, c["awx_id"])
        except Exception:
            return int(c["awx_id"])
    r = sync_credential(name, "system")
    if not r["ok"]:
        raise ValueError(f"credential '{name}' could not be synced to AWX: {r['error']}")
    return r["awx_id"]


# ------------------------------------------------------------------ plan: the four checks + dry run
def _impact(number: str) -> set[str]:
    from mi.agents import context
    c = context.get(number) or {}
    out = set(c.get("impacted_cis") or [])
    if (c.get("incident") or {}).get("ci"):
        out.add(c["incident"]["ci"])
    row = db.q1("SELECT * FROM mi_incident WHERE number=%s", (number,)) or {}
    for k in ("ci", "cmdb_ci"):
        if row.get(k):
            out.add(row[k])
    return {x for x in out if x}


def _catalog_pick(a: dict, step: dict) -> dict | None:
    """The job template for this step from the local AWX catalog: one labelled for the step's service first, else the
    generic one for the action. None when the catalog is empty or has nothing for the action (the Action mapping's
    template is used, as before)."""
    try:
        from mi import awx_catalog
        p = step.get("params") or {}
        hosts = [str(h) for h in p.get("hosts") or []]
        os_ = None
        if hosts:
            r = db.q1("SELECT os FROM mi_rem_host WHERE name = ANY(%s) LIMIT 1", (hosts,))
            os_ = (r or {}).get("os")
        os_ = os_ or {"linux": "linux", "windows": "windows", "sap": "sap"}.get(a["action"].split(".")[0])
        row = awx_catalog.resolve(a["action"], os_, p.get("service"))
        if not row:
            return None
        svc = str(p.get("service") or "").lower()
        why = (f"AWX catalog: made for {svc} (label mi-service:{svc})" if svc and svc in (row.get("services") or [])
               else f"AWX catalog: generic template for {a['action']}" + (f" (none labelled for {svc})" if svc else ""))
        return {"template_id": int(row["template_id"]), "name": row["name"], "why": why,
                "scm_revision": row.get("scm_revision"), "project": row.get("project")}
    except Exception as exc:                        # no catalog yet: the mapped template, as before
        log.info("catalog pick failed: %s", exc)
        return None


def allowed_vars(a: dict) -> set[str]:
    """The variables a step may set. A service template (Check/Start/Stop/Restart service) always takes `service`:
    its playbook fails without it, so a mapping saved without it in its allowed variables still works."""
    allowed = set(a.get("allowed_vars") or [])
    if "service" in str(a.get("template", "")).lower():
        allowed.add("service")
    return allowed


def _vars(a: dict, step: dict, number: str) -> dict:
    allowed = allowed_vars(a)
    params = {k: v for k, v in (step.get("params") or {}).items() if k in allowed}
    return {**(a.get("extra_vars") or {}), **params, "mi_incident": number, "mi_step": step.get("id", ""),
            "mi_action": step.get("action", "")}


def evaluate(number: str, step: dict, cli=None) -> dict:
    """The four checks, without running anything."""
    from mi.clients.awx import Awx, AwxError, mode
    a = action(step.get("action", ""))
    if not a or not a["enabled"] or mode() == "off":
        return {"mapped": False}
    out: dict = {"mapped": True, "action": a["action"], "template": a["template"], "checks": [], "hosts": [],
                 "targets": [], "ok": False, "run_once": a["run_once"], "group": a["target_group"]}
    pick = _catalog_pick(a, step)
    if pick:
        out["template"] = pick["name"]
        out["template_source"] = pick["why"]
    try:
        cli = cli or _awx()
        # read live from AWX either way: a catalog entry that is out of date is caught here, before anyone approves
        t = cli.template(pick["template_id"]) if pick else cli.template(a["template"])
        if pick and not t:
            out["checks"].append({"name": "AWX catalog", "ok": False,
                                  "detail": f"'{pick['name']}' is in the catalog but no longer in AWX: using the mapped "
                                            f"template '{a['template']}'"})
            out["template"], out["template_source"] = a["template"], "Action mapping (catalog entry was stale)"
            t = cli.template(a["template"])
    except (AwxError, Exception) as exc:
        out["checks"].append({"name": "Job template", "ok": False, "detail": f"AWX: {exc}"[:240]})
        out["reason"] = "AWX is not reachable or refused the request"
        return out
    if not t:
        out["checks"].append({"name": "Job template", "ok": False, "detail": f"'{out['template']}' not found in AWX"})
        out["reason"] = "the mapped job template does not exist"
        return out
    missing = Awx.template_check(t)
    crit = [m for m in missing if m in ("Limit", "Variables")]
    out["template_id"] = int(t["id"])
    out["checks"].append({"name": "Job template", "ok": not crit,
                          "detail": f"{t['name']} (id {t['id']}, playbook {t.get('playbook', '?')})" +
                                    (f"; doesn't prompt for: {', '.join(missing)}" if missing else "")})
    g = group(a["target_group"])
    if not g or not g["enabled"]:
        out["checks"].append({"name": "Target group", "ok": False, "detail": f"group '{a['target_group']}' missing or disabled"})
        out["reason"] = "target group missing or disabled"
        return out
    allow_real = bool(g["allow_real"]) and bool(_set("rem_allow_real", False))
    cmdb_lab_exempt = _set("rem_cmdb_check", "real_only") == "real_only"
    impact = _impact(number)
    inv_name = _set("awx_inventory", "MI Lab")
    inv = cli.inventory(inv_name)
    in_awx = {h["name"] for h in cli.hosts(inv["id"])} if inv else set()
    rows = {r["name"]: r for r in db.q("SELECT * FROM mi_rem_host WHERE name = ANY(%s)", (list(g["hosts"]),))}
    # Lab hosts skip the CMDB check only when the CMDB names none of the group's hosts for this MI (e.g. an incident
    # without a CI): when it does, it says which hosts are affected, and only those are targeted.
    named = {n for n, r in rows.items() if {n, r["ci"]} & impact}
    cmdb_lab_exempt = cmdb_lab_exempt and not named
    only = [str(x) for x in ((step.get("params") or {}).get("hosts") or [])]   # the runbook names its hosts
    for name in g["hosts"]:
        h = rows.get(name)
        why = []
        if only and name not in only:
            why.append(f"not one of the runbook's hosts ({', '.join(only)})")
        if not h:
            why.append("not in Admin → Hosts")
        else:
            if h["env"] == "real" and not allow_real:
                why.append("marked Real; Real hosts are not allowed" +
                           (" in this group" if _set("rem_allow_real", False) else " (master switch off)"))
            if not ({name, h["ci"]} & impact) and not (h["env"] == "lab" and cmdb_lab_exempt):
                why.append(f"not in the MI's CMDB impact (CI {h['ci'] or name})")
        if name not in in_awx:
            why.append(f"not in AWX inventory '{inv_name}'")
        out["hosts"].append({"host": name, "env": (h or {}).get("env", "?"), "os": (h or {}).get("os", "?"),
                             "ci": (h or {}).get("ci", ""), "ok": not why, "why": why})
    targets = [x["host"] for x in out["hosts"] if x["ok"]]
    if a["run_once"]:
        targets = targets[:1]
    n = len(g["hosts"])
    out["checks"] += [
        {"name": "CMDB impact", "ok": any(not any("CMDB" in w for w in x["why"]) for x in out["hosts"]),
         "detail": (f"the CMDB names none of the {n} host(s) for this MI: Lab hosts may run, Real hosts may not"
                    if cmdb_lab_exempt else f"{len(named)} of {n} host(s) in the MI's impact")},
        {"name": "Target group", "ok": n > 0, "detail": f"'{g['name']}': {n} host(s); Real hosts {'allowed' if allow_real else 'not allowed'}"},
        {"name": "AWX inventory", "ok": bool(inv) and any(x["host"] in in_awx for x in out["hosts"]),
         "detail": f"'{inv_name}': " + (f"{sum(1 for x in out['hosts'] if x['host'] in in_awx)} of {n} present" if inv else "not found")},
    ]
    out["targets"] = targets
    out["extra_vars"] = _vars(a, step, number)
    out["max_batch"] = int(g["max_batch"])
    out["ok"] = bool(targets) and all(c["ok"] for c in out["checks"] if c["name"] == "Job template")
    if not targets:
        out["reason"] = "no host passed all four checks"
    return out


def _batches(targets: list[str], max_batch: int) -> list[list[str]]:
    size = max(1, min(int(_set("rem_batch_size", 5)), max_batch))
    rest = list(targets)
    out = []
    if _set("rem_canary", True) and len(rest) > 1:
        out.append([rest.pop(0)])
    while rest:
        out.append(rest[:size])
        rest = rest[size:]
    return out


def plan(number: str, step: dict) -> dict:
    """Checks + dry run, shown to the approver."""
    from mi.clients.awx import AwxError
    p = evaluate(number, step)
    if not p.get("mapped"):
        return p
    a = action(step["action"]) or {}
    p["batches"] = _batches(p.get("targets", []), p.get("max_batch", 5)) if p.get("targets") else []
    if p["ok"] and _set("rem_check_mode", True) and a.get("check_mode"):
        try:
            res = _run_job(number, step, None, "check", p["template_id"], p["targets"], p["extra_vars"],
                           _credential_id(a.get("credential", "")), "check", template_name=p["template"])
            p["dry_run"] = res
            if res["status"] != "successful":
                p["ok"] = False
                bad = [h for h, s in res["hosts"].items() if s.get("failed") or s.get("unreachable")]
                p["reason"] = f"dry run {res['status']}" + (f" on {', '.join(bad)}" if bad else "")
        except (AwxError, ValueError) as exc:
            p["ok"] = False
            p["reason"] = f"dry run could not start: {exc}"[:300]
    elif p["ok"]:
        p["dry_run"] = {"skipped": "check mode is off for this action" if _set("rem_check_mode", True) else "check mode is off"}
    events.emit(number, AGENT, "awx_plan",
                (f"AWX plan for {step.get('id')} {step.get('name', '')}: '{p['template']}' on {', '.join(p['targets'])}"
                 + (f"; dry run {p['dry_run'].get('status')}" if p.get("dry_run", {}).get("status") else "")
                 if p["ok"] else f"AWX step {step.get('id')} blocked: {p.get('reason')}"),
                payload={"plan": {k: p[k] for k in ("targets", "checks", "hosts") if k in p}})
    return p


# ------------------------------------------------------------------ running jobs
def _summ(e: dict) -> str | None:
    """A short line for a job event, or None for noise."""
    ev, d = e.get("event", ""), e.get("event_data") or {}
    host = e.get("host_name") or d.get("host") or ""
    task = d.get("task") or e.get("task") or ""
    if ev == "playbook_on_task_start":
        return f"TASK [{task}]"
    if ev in ("runner_on_ok", "runner_on_failed", "runner_on_unreachable", "runner_on_skipped"):
        state = {"runner_on_ok": "changed" if e.get("changed") or (d.get("res") or {}).get("changed") else "ok",
                 "runner_on_failed": "FAILED", "runner_on_unreachable": "UNREACHABLE",
                 "runner_on_skipped": "skipping"}[ev]
        msg = ((d.get("res") or {}).get("msg") or (d.get("res") or {}).get("stdout") or "")
        return f"{state}: [{host}]" + (f" {str(msg)[:160]}" if msg else "")
    if ev == "playbook_on_stats":
        return "PLAY RECAP"
    return None


def _run_job(number: str | None, step: dict, approval_id: str | None, phase: str, template_id: int,
             hosts_: list[str], extra_vars: dict, cred: int | None, job_type: str = "run",
             heartbeat: Callable | None = None, template_name: str = "") -> dict:
    cli = _awx()
    run = db.q1("INSERT INTO mi_rem_run (incident, step_id, action, approval_id, phase, template, job_type, hosts, status) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'launching') RETURNING id",
                (number, step.get("id"), step.get("action"), approval_id, phase, template_name or str(template_id),
                 job_type, json.dumps(hosts_)))
    rid = run["id"]
    lines: list[str] = []
    try:
        j = cli.launch(template_id, ",".join(hosts_), extra_vars, job_type, [cred] if cred else None)
        job_id = int(j.get("job") or j.get("id"))
        db.q("UPDATE mi_rem_run SET job_id=%s, status='running' WHERE id=%s RETURNING 1", (job_id, rid))

        def on_event(e: dict) -> None:
            s = _summ(e)
            if s:
                lines.append(s)
                if len(lines) % 5 == 0:
                    db.q("UPDATE mi_rem_run SET summary=%s WHERE id=%s RETURNING 1", (json.dumps({"log": lines[-200:]}), rid))

        timeout = int(_set("awx_job_timeout_min", 15)) * 60
        done = cli.wait(job_id, timeout, on_event, heartbeat)
        per = {}
        for s in cli.host_summaries(job_id):
            per[s.get("host_name") or (s.get("summary_fields") or {}).get("host", {}).get("name", "?")] = {
                "ok": s.get("ok", 0), "changed": s.get("changed", 0), "failed": bool(s.get("failed")) or s.get("failures", 0) > 0,
                "unreachable": s.get("dark", 0) > 0, "skipped": s.get("skipped", 0)}
        res = {"job_id": job_id, "status": done.get("status"), "hosts": per, "elapsed": done.get("elapsed"),
               "url": f"{str(_set('awx_url', '')).rstrip('/')}/#/jobs/playbook/{job_id}/output", "log": lines[-40:],
               "explanation": done.get("job_explanation") or (failure_reason(lines) if done.get("status") != "successful" else "")
               or done.get("result_traceback", "")[:300]}
        db.q("UPDATE mi_rem_run SET status=%s, ended_at=now(), summary=%s WHERE id=%s RETURNING 1",
             (res["status"], json.dumps({**res, "log": lines[-200:]}), rid))
        if number:                                 # a change number in the job's vars or output: link it (read only)
            from mi import change_links
            change_links.scan_text(number, f"{done.get('extra_vars') or ''}\n" + "\n".join(lines), "awx",
                                   f"AWX job {job_id} ({template_name or template_id})")
        return res
    except Exception as exc:
        db.q("UPDATE mi_rem_run SET status='error', ended_at=now(), summary=%s WHERE id=%s RETURNING 1",
             (json.dumps({"error": str(exc)[:400], "log": lines[-200:]}), rid))
        raise


# ------------------------------------------------------------------ ServiceNow: work notes
def _sn_inc(number: str) -> tuple:
    from mi.clients.servicenow import ServiceNow
    row = db.q1("SELECT sys_id FROM mi_incident WHERE number=%s", (number,)) or {}
    return ServiceNow(), row.get("sys_id")


def _job_line(res: dict, phase: str, template: str, hosts_: list[str]) -> str:
    return (f"AWX job {res.get('job_id')} · {template} · {phase} on {', '.join(hosts_)}: {res.get('status')}"
            + (f" ({res['elapsed']}s)" if res.get("elapsed") else "") + (f" · {res['url']}" if res.get("url") else ""))


def _note(number: str, text: str) -> None:
    """AWX job results as work notes on the incident."""
    try:
        sn, sid = _sn_inc(number)
        if sid:
            sn.work_note("incident", sid, text)
    except Exception as exc:
        log.info("work note failed: %s", exc)


def execute(number: str, step: dict, approval_id: str | None, heartbeat: Callable | None = None) -> dict:
    """Run an approved AWX step: canary, batches, verify each, roll back on failure."""
    p = step.get("awx") or {}
    a = action(step["action"])
    if not a:
        raise ValueError(f"action {step['action']} is no longer mapped to AWX")
    fresh = evaluate(number, step)
    if not fresh.get("ok"):
        raise ValueError(f"checks no longer pass: {fresh.get('reason')}")
    approved = p.get("targets") or []
    targets = [h for h in approved if h in fresh["targets"]]         # the approved list is a ceiling
    dropped = [h for h in approved if h not in targets]
    if dropped:
        events.emit(number, AGENT, "awx_drift", f"Left out since approval (no longer pass the checks): {', '.join(dropped)}")
    if not targets:
        raise ValueError("no approved host still passes the checks")
    cred = _credential_id(a["credential"])
    xv = dict(fresh["extra_vars"])
    cli = _awx()
    lines: list[str] = []
    vt = cli.template(a["verify_template"]) if a["verify_template"] else None
    rt = cli.template(a["rollback_template"]) if a["rollback_template"] else None
    batches = _batches(targets, fresh.get("max_batch", 5))
    done: list[str] = []
    jobs = []
    for i, b in enumerate(batches, 1):
        phase = "canary" if i == 1 and len(batches) > 1 and len(b) == 1 and _set("rem_canary", True) else "batch"
        label = f"{'canary ' if phase == 'canary' else ''}batch {i}/{len(batches)} ({', '.join(b)})"
        res = _run_job(number, step, approval_id, phase, fresh["template_id"], b, xv, cred, "run", heartbeat,
                       fresh.get("template") or a["template"])
        jobs.append(res)
        lines.append(_job_line(res, phase, a["template"], b))
        _note(number, lines[-1])
        ok = res["status"] == "successful"
        bad = [f"{h} {'unreachable' if s.get('unreachable') else 'failed'}" for h, s in res["hosts"].items()
               if s.get("failed") or s.get("unreachable")]
        why = "" if ok else f"job {res['job_id']} {res['status']}" + (f" ({', '.join(bad)})" if bad else "") + (
            f": {res['explanation']}" if res.get("explanation") else "")
        if ok and vt:
            v = _run_job(number, step, approval_id, "verify", int(vt["id"]), b, xv, cred, "run", heartbeat, a["verify_template"])
            jobs.append(v)
            lines.append(_job_line(v, "verify", a["verify_template"], b))
            _note(number, lines[-1])
            if v["status"] != "successful":
                ok, why = False, f"verification job {v['job_id']} {v['status']}"
        events.emit(number, AGENT, "awx_batch" if ok else "awx_failed",
                    f"AWX {label}: " + ("done" + (" and verified" if vt else "") if ok else f"FAILED — {why}"),
                    evidence=[f"awx:job:{res['job_id']}"], payload={"job": res})
        if not ok:
            rolled = None
            if rt and _set("rem_stop_on_failure", True):
                rb = _run_job(number, step, approval_id, "rollback", int(rt["id"]), b, xv, cred, "run", heartbeat,
                              a["rollback_template"])
                jobs.append(rb)
                rolled = rb["status"]
                lines.append(_job_line(rb, "rollback", a["rollback_template"], b))
                _note(number, lines[-1])
                events.emit(number, AGENT, "awx_rollback", f"AWX rollback '{a['rollback_template']}' on {', '.join(b)}: {rolled}",
                            evidence=[f"awx:job:{rb['job_id']}"])
            if _set("rem_stop_on_failure", True):
                return {"ok": False, "hosts_done": done, "failed_batch": b, "reason": why, "rollback": rolled,
                        "jobs": [{k: j[k] for k in ("job_id", "status")} for j in jobs]}
        else:
            done += b
    return {"ok": True, "hosts_done": done,
            "jobs": [{k: j[k] for k in ("job_id", "status")} for j in jobs]}


PING = "Connection test (SSH/WinRM + sudo)"


def test_host(name: str, action_key: str, variables: dict, job_type: str, by: str) -> dict:
    """Admin → Hosts → Test: run a mapped action (or the connection test) on ONE Lab host, outside any MI.
    No CMDB or target-group check (that's what MIs are for); Real hosts are refused. Logged in the audit log."""
    h = db.q1("SELECT * FROM mi_rem_host WHERE name=%s", (name,))
    if not h:
        raise ValueError(f"no host '{name}'")
    if h["env"] != "lab":
        raise ValueError("tests run on Lab hosts only: Real hosts are touched only by an approved MI step")
    if not h["in_awx"]:
        raise ValueError("the host is not in the AWX inventory (Add to AWX inventory, or Sync hosts)")
    if job_type not in ("check", "run"):
        raise ValueError("job type: check or run")
    cli = _awx()
    svc = str((variables or {}).get("service") or "").strip()
    if action_key == "ping":
        tname = "Windows - Ping" if h["os"] == "windows" else "Linux - Ping"
        cred = next((c["name"] for c in credentials() if c["os"] == h["os"] and c["awx_id"]), "")
        a = {"credential": cred, "verify_template": "", "allowed_vars": [], "extra_vars": {}}
    elif action_key == "host.service.status":           # read-only: is <service> running? (the diagnostic / verification)
        if not svc:
            raise ValueError("enter the service to check, e.g. nginx")
        tname = "Windows - Check service" if h["os"] == "windows" else "Linux - Check service"
        a = {"credential": host_credential(name, h["os"]), "verify_template": "", "allowed_vars": ["service"], "extra_vars": {}}
        job_type = "run"                                 # nothing to dry-run: it only reads
    else:
        a = action(action_key)
        if not a:
            raise ValueError(f"action {action_key} is not mapped")
        tname = a["template"]
        if "service" in allowed_vars(a) and not svc and not _builtin_lab(h):
            raise ValueError(f"enter the service to test, e.g. nginx (the mapping's default "
                             f"'{(a.get('extra_vars') or {}).get('service', '')}' is the lab demo's service)")
    t = cli.template(tname)
    if not t:
        raise ValueError(f"job template '{tname}' not found in AWX")
    allowed = allowed_vars(a) if action_key not in ("ping", "host.service.status") else set(a.get("allowed_vars") or [])
    xv = {**(a.get("extra_vars") or {}), **{k: v for k, v in (variables or {}).items() if k in allowed and v not in ("", None)},
          "mi_incident": "TEST", "mi_step": f"test by {by}"}
    step = {"id": "TEST", "action": action_key}
    res = _run_job(None, step, None, "test", int(t["id"]), [name], xv, _credential_id(a.get("credential", "")), job_type,
                   template_name=tname)
    out = {"template": tname, "job_type": job_type, "run": res}
    if res["status"] == "successful" and job_type == "run" and a.get("verify_template"):
        vt = cli.template(a["verify_template"])
        if vt:
            out["verify"] = _run_job(None, step, None, "test", int(vt["id"]), [name], xv,
                                     _credential_id(a.get("credential", "")), "run", template_name=a["verify_template"])
    ok = res["status"] == "successful" and (out.get("verify") or {}).get("status", "successful") == "successful"
    from mi import runtime
    runtime.audit(by, "remediation", f"host {name}", f"test: {tname} ({'dry run' if job_type == 'check' else 'for real'}) "
                  f"{json.dumps({k: v for k, v in xv.items() if not k.startswith('mi_')})} → {'ok' if ok else 'FAILED'} "
                  f"(AWX job {res['job_id']})")
    return {**out, "ok": ok}


def _builtin_lab(h: dict) -> bool:
    """The AWX emulator's own lab hosts (lab-linux-1/2...), which run the demo service orders-api."""
    return h.get("source") == "awx" and h["name"].startswith(("lab-linux-", "lab-win-"))


def failure_reason(lines: list[str]) -> str:
    """The plain reason from a failed job's output: the last failing task's message, e.g. 'web-01: nginx is
    inactive on web-01 (systemctl is-active exit 3)'. Reads the platform's lines ('FAILED: [web-01] msg',
    'UNREACHABLE: [web-01] msg') and raw Ansible ones ('fatal: [web-01]: FAILED! => {... "msg": "..."}')."""
    import re as _re
    last = ""
    for ln in lines or []:
        m = _re.match(r"\s*(FAILED|UNREACHABLE): \[([^\]]+)\]\s*(.*)", ln)
        if m:
            host, msg = m.group(2), m.group(3).strip() or ("unreachable" if m.group(1) == "UNREACHABLE" else "failed")
        elif "fatal:" in ln or "UNREACHABLE!" in ln or "FAILED!" in ln:
            h = _re.search(r"\[([^\]]+)\]", ln)
            mm = _re.search(r'"msg":\s*"((?:[^"\\]|\\.)*)"', ln)
            host, msg = (h.group(1) if h else ""), (json.loads(f'"{mm.group(1)}"') if mm else ln.strip())
        else:
            continue
        last = msg if not host or host in msg else f"{host}: {msg}"
    return " ".join(last.split())[:300]


def host_credential(name: str, os_: str) -> str:
    """The credential a job would use for a host: the one mapped on an action whose group holds it, else the first
    credential for its OS."""
    a = db.q1("SELECT a.credential FROM mi_rem_action a JOIN mi_rem_group g ON g.name=a.target_group WHERE a.enabled "
              "AND g.hosts ? %s AND a.credential<>'' ORDER BY a.action LIMIT 1", (name,))
    return a["credential"] if a else next((c["name"] for c in credentials() if c["os"] == os_), "")


def service_status(hosts_: list[str], service: str) -> dict:
    """Read-only diagnostic (tool host.service.status): is <service> running on these hosts? One AWX 'Check service'
    job per OS. Lab hosts always; Real hosts only with the master switch (Guard rails → allow Real hosts)."""
    out: dict = {"service": service, "hosts": {}, "total": 0, "running": 0, "down": 0}
    if not service or not hosts_:
        return {**out, "error": "service and hosts are required"}
    rows = {r["name"]: r for r in db.q("SELECT * FROM mi_rem_host WHERE name = ANY(%s)", (list(hosts_),))}
    allow_real = bool(_set("rem_allow_real", False))
    by_os: dict = {}
    for h in hosts_:
        r = rows.get(h)
        if not r or not r["in_awx"]:
            out["hosts"][h] = "unknown (not in Admin → Hosts / AWX)"
        elif r["env"] == "real" and not allow_real:
            out["hosts"][h] = "not checked (Real host)"
        else:
            by_os.setdefault(r["os"], []).append(h)
    cli = _awx()
    for os_, hs in by_os.items():
        tname = "Windows - Check service" if os_ == "windows" else "Linux - Check service"
        t = cli.template(tname)
        if not t:
            out["hosts"].update({h: f"unknown (no '{tname}' template)" for h in hs})
            continue
        try:
            res = _run_job(None, {"id": "DIAG", "action": "host.service.status"}, None, "diagnostic", int(t["id"]), hs,
                           {"service": service, "mi_incident": "diagnostic"}, _credential_id(host_credential(hs[0], os_)),
                           "run", template_name=tname)
            for h in hs:
                s = res["hosts"].get(h) or {}
                out["hosts"][h] = "unreachable" if s.get("unreachable") else "stopped" if s.get("failed") else "running" if s else "unknown"
        except Exception as exc:
            out["hosts"].update({h: "unknown" for h in hs})
            out["error"] = str(exc)[:200]
    out["total"] = len(out["hosts"])
    out["running"] = sum(1 for v in out["hosts"].values() if v == "running")
    out["down"] = sum(1 for v in out["hosts"].values() if v in ("stopped", "unreachable"))
    out["not_running"] = out["total"] - out["running"]
    return out


def trace(name: str, by: str) -> dict:
    """Admin → Hosts → Trace: every step from the platform to a logged-in shell on the host, read-only.
    Platform side: AWX reachable, host here and in AWX's inventory, credential in AWX and matching the vault.
    Then, with the emulator, the network and login steps from inside it; with your own AWX, the connection-test
    template run verbosely and its output."""
    from mi import vault
    from mi.clients.awx import Awx, AwxError, mode
    steps: list[dict] = []

    def step(name_, ok, detail="", hint="", raw="", ms=None):
        steps.append({"name": name_, "ok": ok, "detail": detail, "hint": hint, "raw": raw, "ms": ms, "where": "MI platform"})
        return ok
    m = mode()
    t0 = time.time()
    try:
        cli = Awx()
        p = cli.ping()
        me = cli.me()
        step("AWX reachable", True, f"{m}: {_set('awx_url', '')} · version {p.get('version', '?')} · token user {me.get('username', '?')}",
             ms=int((time.time() - t0) * 1000))
    except (AwxError, Exception) as exc:
        step("AWX reachable", False, f"{m}: {exc}", "Admin → Remediation → AWX: URL, API path and token (Test AWX)" if m != "off"
             else "AWX integration is off", ms=int((time.time() - t0) * 1000))
        return {"host": name, "mode": m, "steps": steps}
    h = db.q1("SELECT * FROM mi_rem_host WHERE name=%s", (name,))
    if not step("Host in Admin → Hosts", bool(h), f"{h['env']} · {h['os']} · address {h['address'] or '—'} · CI {h['ci'] or '—'}" if h else "not found"):
        return {"host": name, "mode": m, "steps": steps}
    inv_name = _set("awx_inventory", "MI Lab")
    inv = cli.inventory(inv_name)
    ah = next((x for x in (cli.hosts(inv["id"]) if inv else []) if x["name"] == name), None)
    if not step("Host in the AWX inventory", bool(ah), f"inventory '{inv_name}': " + (f"id {ah['id']}, variables {ah.get('variables')}" if ah else "not there"),
                "" if ah else ("Admin → Hosts → Add to AWX inventory" if m == "emulator" else f"add '{name}' to inventory '{inv_name}' in AWX, then Sync hosts")):
        return {"host": name, "mode": m, "steps": steps}
    try:
        av = json.loads(ah.get("variables") or "{}") if isinstance(ah.get("variables"), str) else (ah.get("variables") or {})
    except ValueError:
        av = {}
    if h["address"]:
        a_host, _, a_port = h["address"].partition(":")
        same = a_host == str(av.get("ansible_host", name)) and (not a_port or a_port == str(av.get("ansible_port", 22)))
        step("Address here = address in AWX", same, f"Admin: {h['address']} · AWX: {av.get('ansible_host', name)}:{av.get('ansible_port', 22)}",
             "" if same else ("save the host in Admin → Hosts again (the emulator's copy is updated on save)" if m == "emulator"
                              else "AWX connects to the address in its inventory: fix it there"))
    # which credential a job would use for this host
    a = db.q1("SELECT a.* FROM mi_rem_action a JOIN mi_rem_group g ON g.name=a.target_group WHERE a.enabled AND g.hosts ? %s "
              "AND a.credential<>'' ORDER BY a.action LIMIT 1", (name,))
    cname = host_credential(name, h["os"])
    c = db.q1("SELECT * FROM mi_rem_credential WHERE name=%s", (cname,)) if cname else None
    if not step("Machine credential", bool(c), (f"'{cname}' ({'from action ' + a['action'] if a else 'first ' + h['os'] + ' credential'}): "
                + (f"pushed from vault secret {c['vault_secret']}" if c and c["source"] == "platform" else f"kept in AWX as {c['awx_name']}" if c else "")),
                "" if c else "Admin → Vault & credentials → New credential"):
        return {"host": name, "mode": m, "steps": steps}
    cid = None
    try:
        before = c["awx_id"]
        cid = _credential_id(cname)
        step("Credential in AWX", True, f"AWX id {cid}" + (f" (was {before}: gone from AWX, pushed again)" if before and before != cid else ""))
    except ValueError as exc:
        step("Credential in AWX", False, str(exc), "Admin → Vault & credentials → Push to AWX, and read the error there")
        return {"host": name, "mode": m, "steps": steps}
    if c["source"] == "platform":
        try:
            sec = vault.read(c["vault_secret"])
            now_fp = vault.ssh_public(sec["ssh_key"], sec.get("passphrase", ""))[1] if sec.get("ssh_key") else ""
            c2 = db.q1("SELECT pushed_fp FROM mi_rem_credential WHERE name=%s", (cname,))
            same = not now_fp or not c2["pushed_fp"] or c2["pushed_fp"] == now_fp
            if not same:
                sync_credential(cname, by)
            step("Key in AWX = key in the vault", True if same else None,
                 (f"user {sec.get('username', '?')}, key {now_fp or '(password)'}" + ("" if same else " — the vault key had changed since the last push: pushed again now")),
                 "" if same else "the key AWX had was older than the vault's: re-run the trace")
        except Exception as exc:
            step("Key in AWX = key in the vault", False, f"vault: {exc}", "Admin → Vault & credentials → Test vault")
            return {"host": name, "mode": m, "steps": steps}
    if m == "emulator":
        try:
            steps += cli.trace(name, cid)["steps"]
        except AwxError as exc:
            step("Trace from the AWX emulator", False, str(exc))
    else:
        tname = "Windows - Ping" if h["os"] == "windows" else "Linux - Ping"
        t = cli.template(tname)
        if not step(f"Connection-test template '{tname}'", bool(t), f"id {t['id']}" if t else "not in AWX",
                    "" if t else f"add a job template '{tname}' running automation/playbooks/{'win' if h['os'] == 'windows' else 'linux'}_ping.yml, "
                                 "with Prompt on launch for Limit, Credentials and Verbosity"):
            return {"host": name, "mode": m, "steps": steps}
        t0 = time.time()
        try:
            j = cli.launch(int(t["id"]), name, {"mi_incident": "TRACE"}, "run", [cid], verbosity=3)
            jid = int(j.get("job") or j.get("id"))
            done = cli.wait(jid, int(_set("awx_job_timeout_min", 15)) * 60)
            out = cli.stdout(jid)
            ok = done.get("status") == "successful"
            hint = "" if ok else ("UNREACHABLE: network or SSH login (see the -vvv lines: 'Permission denied' = key not "
                                  "accepted; 'timed out' = firewall/routing from the AWX execution node)" if "UNREACHABLE" in out
                                  else "FAILED on 'sudo works': privilege escalation (NOPASSWD sudo or become password)")
            steps.append({"name": f"AWX job {jid}: {tname} (verbosity 3)", "ok": ok, "detail": done.get("status"), "hint": hint,
                          "raw": out[-12000:], "ms": int((time.time() - t0) * 1000), "where": "your AWX"})
        except AwxError as exc:
            step(f"AWX job: {tname}", False, str(exc))
    from mi import runtime
    bad = next((s_ for s_ in steps if s_["ok"] is False), None)
    runtime.audit(by, "remediation", f"host {name}", "connection trace: " + (f"failed at '{bad['name']}'" if bad else "all steps passed"))
    return {"host": name, "mode": m, "steps": steps}


def jobs_summary(number: str) -> list[dict]:
    """The MI's AWX jobs for the RCA and the MI page: phase, template, hosts, status, timing, link."""
    out = []
    for r in db.q("SELECT * FROM mi_rem_run WHERE incident=%s ORDER BY id", (number,)):
        s = r["summary"] or {}
        out.append({"phase": r["phase"], "step": r["step_id"], "action": r["action"], "template": r["template"],
                    "job_id": r["job_id"], "job_type": r["job_type"], "hosts": r["hosts"], "status": r["status"],
                    "started": r["started_at"].isoformat() if r["started_at"] else None,
                    "ended": r["ended_at"].isoformat() if r["ended_at"] else None, "elapsed": s.get("elapsed"),
                    "url": s.get("url"), "per_host": s.get("hosts") or {}, "explanation": s.get("explanation") or s.get("error") or "",
                    "log": (s.get("log") or [])[-60:]})
    return out


def closing_evidence(number: str, jobs: list[dict] | None = None, limit: int = 2000) -> str:
    """The service check after the fix, for the ServiceNow close notes: the last successful AWX fix job and the last
    verification job, per host, with the tail of the verification output. Empty when no AWX job ran."""
    jobs = jobs if jobs is not None else jobs_summary(number)
    fix = [j for j in jobs if j["phase"] in ("canary", "batch") and j["status"] == "successful"]
    ver = [j for j in jobs if j["phase"] == "verify"]
    if not fix and not ver:
        return ""

    def hosts_line(j: dict) -> str:
        ph = j.get("per_host") or {}
        if not ph:
            return ", ".join(j.get("hosts") or [])
        return ", ".join(f"{h}: " + ("unreachable" if s.get("unreachable") else "failed" if s.get("failed") else "ok")
                         for h, s in ph.items())

    out = []
    if fix:
        j = fix[-1]
        out.append(f"Fix: AWX job {j['job_id']} '{j['template']}' {j['status']} at {(j['ended'] or '')[:19]}Z — {hosts_line(j)}")
    if ver:
        j = ver[-1]
        out.append(f"Service check: AWX job {j['job_id']} '{j['template']}' {j['status']} at {(j['ended'] or '')[:19]}Z — "
                   f"{hosts_line(j)}")
        keep = [ln for ln in j.get("log") or [] if ln.strip() and not set(ln.strip()) <= set("*")]
        tail = [ln for ln in keep if ln.lstrip().startswith(("ok:", "changed:", "fatal:", "failed:", "TASK [", "\"", "\"stdout\""))
                or "PLAY RECAP" in ln or " : ok=" in ln][-14:]
        if tail:
            out.append("Check output:\n" + "\n".join(ln.rstrip()[:200] for ln in tail))
    return "\n".join(out)[:limit]


def runs(number: str) -> list[dict]:
    return [_iso(r) for r in db.q("SELECT * FROM mi_rem_run WHERE incident=%s ORDER BY id", (number,))]


# ------------------------------------------------------------------ lab health (read-only tool for verification)
def lab_health(ci: str = "lab-orders-api") -> dict:
    import httpx
    names = {ci}
    try:                                          # the hosts the application runs on, from the CMDB
        from mi.clients.servicenow import ServiceNow
        names |= {r.get("child") for r in ServiceNow().query("cmdb_rel_ci", f"parent={ci}", limit=50) if r.get("child")}
    except Exception:
        pass
    rows = db.q("SELECT name, health_url, env FROM mi_rem_host WHERE (ci = ANY(%s) OR name = ANY(%s)) AND health_url<>'' "
                "ORDER BY name", (list(names), list(names)))
    out = {}
    for r in rows:
        try:
            # lab hosts may use self-signed certificates; real hosts are verified
            out[r["name"]] = httpx.get(r["health_url"], timeout=3, verify=r.get("env") != "lab").status_code == 200
        except Exception:
            out[r["name"]] = False
    return {"ci": ci, "hosts": out, "total": len(out), "healthy_hosts": sum(out.values()),
            "unhealthy_hosts": sum(1 for v in out.values() if not v)}


# ------------------------------------------------------------------ demo defaults (emulator)
DEFAULT_GROUPS = [
    {"name": "SAP application servers", "description": "Where SAP Basis automation runs (sapcontrol / RFC)",
     "hosts": ["vm-sap-app-01"], "allow_real": False, "max_batch": 1},
    {"name": "Lab Linux", "description": "Lab Linux hosts running the Orders API (real containers or emulated)",
     "hosts": ["lab-linux-1", "lab-linux-2"], "allow_real": False, "max_batch": 2},
    {"name": "Lab Windows", "description": "Lab Windows hosts (WinRM)", "hosts": ["win-app-01"], "allow_real": False,
     "max_batch": 1},
]
DEFAULT_CREDENTIALS = [
    {"name": "lab-linux-ssh", "os": "linux", "source": "platform", "vault_secret": "lab-linux-ssh", "become": True},
    {"name": "lab-windows-winrm", "os": "windows", "source": "platform", "vault_secret": "lab-windows-winrm", "become": False},
]
DEFAULT_ACTIONS = [
    {"action": "sap.job.cancel", "label": "Cancel SAP background job", "template": "SAP - Cancel background job",
     "target_group": "SAP application servers", "credential": "lab-linux-ssh", "run_once": True,
     "allowed_vars": ["jobname", "jobcount"]},
    {"action": "sap.wp.restart_dialog", "label": "Restart SAP dialog work processes",
     "template": "SAP - Restart dialog work processes", "target_group": "SAP application servers",
     "credential": "lab-linux-ssh", "run_once": True},
    {"action": "sap.job.reschedule", "label": "Reschedule SAP background job", "template": "SAP - Reschedule background job",
     "target_group": "SAP application servers", "credential": "lab-linux-ssh", "run_once": True,
     "allowed_vars": ["jobname", "start", "parallel_tasks", "package_size"]},
    {"action": "linux.service.restart", "label": "Restart a Linux service", "template": "Linux - Restart service",
     "verify_template": "Linux - Check service", "rollback_template": "Linux - Start service",
     "target_group": "Lab Linux", "credential": "lab-linux-ssh", "allowed_vars": ["service"],
     "extra_vars": {"service": "orders-api"}},
    {"action": "windows.service.restart", "label": "Restart a Windows service", "template": "Windows - Restart service",
     "verify_template": "Windows - Check service", "target_group": "Lab Windows", "credential": "lab-windows-winrm",
     "allowed_vars": ["service"], "extra_vars": {"service": "W3SVC"}},
]


def ensure_defaults(by: str = "seed") -> dict:
    """Demo set-up for the AWX emulator: lab secrets in the vault, credentials, groups, mappings, hosts from AWX.
    Only fills what is empty: an admin's own configuration is never overwritten."""
    from mi import vault
    from mi.clients.awx import mode
    done: dict = {}
    if vault.provider() == "local":
        if not db.q1("SELECT 1 AS x FROM mi_vault_secret WHERE name='lab-linux-ssh'"):
            priv, pub = vault.generate_ssh_key("mi-platform-lab")
            vault.write("lab-linux-ssh", {"username": "mi-automation", "ssh_key": priv}, by)
            done["lab-linux-ssh"] = "generated"
        if not db.q1("SELECT 1 AS x FROM mi_vault_secret WHERE name='lab-windows-winrm'"):
            import secrets as _s
            vault.write("lab-windows-winrm", {"username": "NORTHWIND\\svc-mi-lab", "password": _s.token_urlsafe(18)}, by)
            done["lab-windows-winrm"] = "generated"
        _publish_lab_key()
    if mode() != "emulator":
        return done
    if not db.q1("SELECT 1 AS x FROM mi_rem_group LIMIT 1"):
        for g in DEFAULT_GROUPS:
            save_group(g, by)
        done["groups"] = len(DEFAULT_GROUPS)
    if not db.q1("SELECT 1 AS x FROM mi_rem_credential LIMIT 1"):
        for c in DEFAULT_CREDENTIALS:
            save_credential(c, by)
        done["credentials"] = len(DEFAULT_CREDENTIALS)
    if not db.q1("SELECT 1 AS x FROM mi_rem_action LIMIT 1"):
        for a in DEFAULT_ACTIONS:
            save_action(a, by)
        done["actions"] = len(DEFAULT_ACTIONS)
    try:
        done["hosts"] = sync_hosts(by)
        for c in DEFAULT_CREDENTIALS:
            sync_credential(c["name"], by)
    except Exception as exc:
        done["awx"] = f"not reachable yet: {exc}"[:200]
    return done


def _publish_lab_key() -> None:
    """Lab containers (docker compose) read the lab public key from a shared volume to authorise the platform."""
    import os
    d = os.environ.get("LAB_KEYS_DIR")
    if not d:
        return
    try:
        from mi import vault
        pub = vault.describe("lab-linux-ssh", vault.read("lab-linux-ssh")).get("public_key", "")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "authorized_keys"), "w") as f:
            f.write(pub + " mi-platform-lab\n")
    except Exception as exc:
        log.warning("could not publish the lab key: %s", exc)


def test_awx() -> dict:
    """Admin → AWX → Test: reach, token, inventory, templates."""
    from mi.clients.awx import AwxError
    t0 = time.time()
    try:
        cli = _awx()
        ping = cli.ping()
        me = cli.me()
        inv_name = _set("awx_inventory", "MI Lab")
        inv = cli.inventory(inv_name)
        n_hosts = len(cli.hosts(inv["id"])) if inv else 0
        tpls = cli.job_templates()
        mapped = [a["template"] for a in actions_map()]
        missing = [m for m in mapped if m not in {t["name"] for t in tpls}]
        return {"ok": bool(inv) and not missing, "version": ping.get("version"), "user": me.get("username"),
                "inventory": inv_name, "inventory_found": bool(inv), "hosts": n_hosts, "templates": len(tpls),
                "missing_templates": missing, "latency_ms": int((time.time() - t0) * 1000),
                "message": (f"AWX {ping.get('version', '')} as {me.get('username')}: inventory '{inv_name}' "
                            + (f"with {n_hosts} host(s)" if inv else "NOT FOUND") + f", {len(tpls)} template(s)"
                            + (f"; mapped but missing: {', '.join(missing)}" if missing else ""))}
    except (AwxError, Exception) as exc:
        return {"ok": False, "message": str(exc)[:300]}
