"""Runbooks written in the Cockpit (Admin → Remediation → Runbooks).

`service_runbook()` turns "service X on hosts Y" into a complete runbook the agents can use at once:
symptoms to match the ticket, a read-only diagnostic through AWX (is X running on Y?), the restart step through
AWX (linux.service.restart / windows.service.restart, Tier 2 by default) and its verification. It is stored in
mi_runbook next to the files under knowledge/, and every process picks it up within seconds (knowledge.bump()).
"""
from __future__ import annotations

import datetime as dt
import re

import yaml

from mi import db, knowledge

ID_RE = r"^RB-[A-Z0-9-]{2,40}$"


def listing() -> list[dict]:
    out = []
    for d in knowledge.docs():
        if d.get("type") != "runbook":
            continue
        out.append({"id": d.get("id"), "title": d.get("title"), "source": d.get("source", "file"), "path": d.get("path"),
                    "services": d.get("services") or [], "cis": d.get("cis") or [], "symptoms": d.get("symptoms") or [],
                    "diagnostics": [x.get("action") for x in d.get("diagnostics") or []],
                    "remediation": [{"id": x.get("id"), "action": x.get("action"), "tier": x.get("tier"),
                                     "params": x.get("params") or {}} for x in d.get("remediation") or []],
                    "min_positive": d.get("min_positive")})
    return sorted(out, key=lambda x: (x["source"] != "cockpit", x["id"] or ""))


def get_markdown(rid: str) -> dict:
    r = db.q1("SELECT * FROM mi_runbook WHERE id=%s", (rid,))
    if r:
        return {"id": rid, "source": "cockpit", "markdown": r["markdown"], "editable": True}
    d = knowledge.get(rid)
    if not d:
        raise ValueError(f"no runbook {rid}")
    if d.get("source") == "git":
        from mi import rbgit
        return {"id": rid, "source": "git", "markdown": (rbgit.work_dir() / d["path"][4:]).read_text(encoding="utf-8"), "editable": False}
    return {"id": rid, "source": "file", "markdown": (knowledge.KNOWLEDGE_DIR / d["path"]).read_text(encoding="utf-8"),
            "editable": False}


def _check(markdown: str) -> dict:
    meta = knowledge.parse(markdown)
    if not meta:
        raise ValueError("a runbook starts with YAML front matter between --- lines")
    if not re.match(ID_RE, str(meta.get("id", ""))):
        raise ValueError("id: RB- followed by capitals, digits and dashes (e.g. RB-SVC-001)")
    if meta.get("type") != "runbook":
        raise ValueError("type: runbook")
    if not meta.get("symptoms"):
        raise ValueError("symptoms: at least one phrase the ticket will contain")
    from mi.tools.registry import TOOLS
    for sec in ("diagnostics", "remediation", "verify"):
        for x in meta.get(sec) or []:
            if x.get("action") not in TOOLS:
                raise ValueError(f"{sec}: unknown action '{x.get('action')}'")
    if not meta.get("verify"):
        raise ValueError("verify: at least one check, or a fix is never confirmed")
    return meta


def save(markdown: str, by: str, rid: str | None = None) -> dict:
    meta = _check(markdown)
    if rid and meta["id"] != rid:
        raise ValueError("the id in the front matter can't change: create a new runbook instead")
    if not rid and knowledge.get(meta["id"]):
        raise ValueError(f"{meta['id']} already exists")
    db.q("INSERT INTO mi_runbook (id, markdown, created_by, updated_by) VALUES (%s,%s,%s,%s) ON CONFLICT (id) DO UPDATE "
         "SET markdown=EXCLUDED.markdown, updated_by=EXCLUDED.updated_by, updated_at=now() RETURNING id",
         (meta["id"], markdown, by, by))
    knowledge.bump()
    from mi import runtime
    runtime.audit(by, "runbooks", meta["id"], f"saved: {meta.get('title', '')}")
    return {"id": meta["id"], "title": meta.get("title")}


def delete(rid: str, by: str) -> None:
    if not db.q("DELETE FROM mi_runbook WHERE id=%s RETURNING id", (rid,)):
        raise ValueError(f"{rid} is not a Cockpit runbook (files under knowledge/ are changed in the repository)")
    knowledge.bump()
    from mi import runtime
    runtime.audit(by, "runbooks", rid, "deleted")


def _next_id() -> str:
    n = 0
    for d in knowledge.docs():
        m = re.match(r"^RB-SVC-(\d+)$", str(d.get("id", "")))
        if m:
            n = max(n, int(m.group(1)))
    return f"RB-SVC-{n + 1:03d}"


def service_runbook(spec: dict, by: str) -> dict:
    """{service, hosts[], ci?, title?, symptoms[]?, tier?, add_to_group?} → a saved runbook (+ hosts added to the
    restart action's target group)."""
    from mi import remediation
    service = str(spec.get("service", "")).strip()
    if not re.match(r"^[A-Za-z0-9@._:-]{1,80}$", service):
        raise ValueError("service: the systemd unit or Windows service name, e.g. nginx or W3SVC")
    hosts = [h for h in (spec.get("hosts") or []) if h]
    if not hosts:
        raise ValueError("pick at least one host")
    rows = {r["name"]: r for r in db.q("SELECT * FROM mi_rem_host WHERE name = ANY(%s)", (hosts,))}
    missing = [h for h in hosts if h not in rows]
    if missing:
        raise ValueError(f"not in Admin → Hosts: {', '.join(missing)}")
    oses = {rows[h]["os"] for h in hosts}
    if len(oses) > 1:
        raise ValueError("pick hosts of one OS (one runbook for Linux, another for Windows)")
    os_ = oses.pop()
    action = "windows.service.restart" if os_ == "windows" else "linux.service.restart"
    amap = remediation.action(action)
    if not amap:
        raise ValueError(f"{action} is not mapped to AWX: Admin → Remediation → Action mapping")
    hl = ", ".join(hosts)
    ci = str(spec.get("ci") or "").strip()
    rid = str(spec.get("id") or "").strip() or _next_id()
    title = str(spec.get("title") or "").strip() or f"{service} down on {hl}"
    base = [f"{service} down", f"{service} not running", f"{service} stopped", f"{service} unavailable",
            f"{service} service down", f"{service} failed"] + [f"{service} down on {h}" for h in hosts]
    extra = [s.strip() for s in (spec.get("symptoms") or []) if str(s).strip()]
    tier = int(spec.get("tier") or 2)
    if tier not in (1, 2, 3):
        raise ValueError("tier: 1 (no approval), 2 (approval) or 3 (approval + emergency change)")
    meta = {
        "id": rid, "type": "runbook", "title": title, "services": [service], "cis": [ci] if ci else [],
        "lob": spec.get("lob") or "Cloud", "owner_group": spec.get("owner_group") or ("Windows-Platform" if os_ == "windows" else "Linux-Platform"),
        "symptoms": list(dict.fromkeys(extra + base)), "min_positive": 1,
        "last_reviewed": dt.date.today().isoformat(), "generated_by": f"{by} (Admin → Runbooks)",
        "diagnostics": [{"id": "D1", "name": f"{service} running on {hl}", "action": "host.service.status",
                         "params": {"hosts": hosts, "service": service},
                         "interpret": f"{service} stopped or unreachable on a host => this runbook applies"}],
        "remediation": [{"id": "R1", "name": f"Restart {service} on {hl} (AWX)", "action": action,
                         "params": {"service": service, "hosts": hosts}, "tier": tier,
                         "preconditions": [f"D1 shows {service} not running on at least one host"],
                         "rollback": amap.get("rollback_template") or "none (a restart has no rollback)"}],
        "verify": [{"name": f"{service} running on every host", "action": "host.service.status",
                    "params": {"hosts": hosts, "service": service}, "field": "not_running", "op": "==", "value": 0}],
    }
    body = f"""
# {title}

## When to use
A ticket or alert says **{service}** is down, not running or unavailable on {hl}{f" (CI {ci})" if ci else ""}.

## What the platform does
1. Checks whether `{service}` is running on {hl} — a read-only AWX job (*{'Windows' if os_ == 'windows' else 'Linux'} - Check service*).
2. If it is down somewhere, proposes **R1**: restart `{service}` through AWX (*{amap['template']}*, target group
   *{amap['target_group']}*). Before approval: the four checks and a dry run; after approval: canary first, verified,
   then the rest.
3. Verifies that `{service}` runs on every host, then moves the MI to Monitoring.

## Manual fallback
{'`Restart-Service ' + service + '` in PowerShell on each host.' if os_ == 'windows' else '`sudo systemctl restart ' + service + '` on each host, then `systemctl is-active ' + service + '`.'}

_Generated in the MI Cockpit by {by} on {dt.date.today().isoformat()}._
"""
    markdown = "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, width=120) + "---\n" + body
    out = save(markdown, by, rid if db.q1("SELECT 1 AS x FROM mi_runbook WHERE id=%s", (rid,)) else None)
    added = []
    if spec.get("add_to_group", True):
        g = remediation.group(amap["target_group"])
        if g:
            new = [h for h in hosts if h not in g["hosts"]]
            if new:
                remediation.save_group({**g, "hosts": g["hosts"] + new}, by)
                added = new
    return {**out, "action": action, "group": amap["target_group"], "added_to_group": added, "markdown": markdown}


def test_incident(rid: str, by: str, priority: int = 1, ci: str = "") -> dict:
    """A ServiceNow incident worded like a real one for this runbook (the first host-specific symptom)."""
    d = knowledge.get(rid)
    if not d:
        raise ValueError(f"no runbook {rid}")
    sym = next((s for s in d.get("symptoms") or [] if " on " in s), (d.get("symptoms") or [d.get("title")])[0])
    from mi.clients.servicenow import ServiceNow
    lvl = "1" if priority == 1 else "2"
    rec = ServiceNow().create("incident", {
        "short_description": sym[:1].upper() + sym[1:], "impact": lvl, "urgency": lvl,
        "cmdb_ci": ci or ((d.get("cis") or [""])[0]), "caller_id": by,
        "description": f"Test incident raised from the MI Cockpit (Admin → Runbooks) for {rid}: {d.get('title')}.",
        "u_external_id": f"rbtest-{rid}-{dt.datetime.now().strftime('%H%M%S')}"})
    from mi import runtime
    runtime.audit(by, "runbooks", rid, f"test incident {rec.get('number')} raised in ServiceNow (P{priority})")
    return {"number": rec.get("number"), "short_description": sym}
