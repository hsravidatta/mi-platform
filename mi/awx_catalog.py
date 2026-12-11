"""Local catalog of the AWX job templates the platform may launch, for fast search by the Runbook agent.

Only metadata is kept (the playbooks stay in AWX and run there): id, name, description, labels, survey, project and
its Git revision, inventory, plus fields derived from the labels:

    mi-remediation           the template may be used (the label is a setting; empty = every readable template)
    mi-action:<action>       what it does, e.g. linux.service.restart, host.service.status
    mi-os:<linux|windows|sap>
    mi-service:<name>        service-specific (preferred over the generic template for that service)
    mi-tier:<1|2|3>          approval tier when no runbook says otherwise
    mi-read-only             safe for diagnostics

Templates without labels still work: action and OS are taken from Admin → Remediation → Action mapping (the template
named there) and from the name ("Linux - Restart service").

Kept current three ways (docs/16 §11):
- webhook: an AWX notification on project-update success calls /api/hooks/awx → change sync at once;
- every awx_catalog_delta_s: AWX's activity stream since the last id seen (templates, projects, labels);
- every awx_catalog_full_hours: full comparison (and whenever the watermark is lost).
Search: structured filters (action, OS, service) first, then Postgres full-text rank: milliseconds for tens of
thousands of templates.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any

from mi import db

log = logging.getLogger("mi.awx_catalog")

SQL = """
CREATE TABLE IF NOT EXISTS mi_awx_catalog (
  template_id INT PRIMARY KEY,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  labels TEXT[] NOT NULL DEFAULT '{}',
  action TEXT,
  os TEXT,
  services TEXT[] NOT NULL DEFAULT '{}',
  tier INT,
  read_only BOOLEAN NOT NULL DEFAULT false,
  playbook TEXT,
  project_id INT,
  project TEXT,
  scm_revision TEXT,
  inventory TEXT,
  survey JSONB,
  ask_limit BOOLEAN,
  ask_variables BOOLEAN,
  modified TEXT,
  derived_from TEXT,                        -- labels | action mapping | name
  search_text TEXT NOT NULL DEFAULT '',
  tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', search_text)) STORED,
  synced_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS mi_awx_catalog_tsv ON mi_awx_catalog USING GIN (tsv);
CREATE INDEX IF NOT EXISTS mi_awx_catalog_action ON mi_awx_catalog (action, os);
CREATE INDEX IF NOT EXISTS mi_awx_catalog_services ON mi_awx_catalog USING GIN (services);
CREATE TABLE IF NOT EXISTS mi_awx_catalog_state (
  key TEXT PRIMARY KEY,
  value JSONB,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""
_ready = False


def init() -> None:
    global _ready
    if not _ready:
        db.q(SQL)
        _ready = True


def _state(key: str, default: Any = None) -> Any:
    init()
    r = db.q1("SELECT value FROM mi_awx_catalog_state WHERE key=%s", (key,))
    return r["value"] if r else default


def _put(key: str, value: Any) -> None:
    db.q("INSERT INTO mi_awx_catalog_state (key, value) VALUES (%s,%s) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, "
         "updated_at=now()", (key, db.j(value)))


def _setting(key: str, default: Any) -> Any:
    from mi import runtime
    v = runtime.get(key)
    return default if v is None else v


# ------------------------------------------------------------------ deriving the structured fields
NAME_RULES = [  # (regex on the template name, action) when there are no labels and no Action mapping
    (r"\brestart\b.*\bservice\b|\bservice\b.*\brestart\b", "{os}.service.restart"),
    (r"\bstart\b.*\bservice\b", "{os}.service.start"),
    (r"\bcheck\b.*\bservice\b|\bservice\b.*\b(status|check)\b", "host.service.status"),
]


def derive(t: dict, mapping: dict[str, str]) -> dict:
    """Structured fields of a template from its labels, else the Action mapping, else its name."""
    labels = [x["name"] for x in ((t.get("summary_fields") or {}).get("labels") or {}).get("results", [])]
    lab = {}
    services = []
    for x in labels:
        if ":" in x and x.startswith("mi-"):
            k, v = x[3:].split(":", 1)
            if k == "service":
                services.append(v.strip().lower())
            else:
                lab[k] = v.strip()
    name = t.get("name", "")
    os_ = lab.get("os")
    if not os_:
        low = name.lower()
        os_ = "linux" if "linux" in low else "windows" if "windows" in low else "sap" if low.startswith("sap") else None
    action, how = lab.get("action"), "labels"
    if not action and name in mapping:
        action, how = mapping[name], "action mapping"
    if not action:
        for rx, act in NAME_RULES:
            if re.search(rx, name, re.I):
                action, how = (act.format(os=os_ or "linux") if "{os}" in act else act), "name"
                break
    if not services:                                  # "Web - Restart nginx": service-specific by name + survey default
        m = re.search(r"\b(?:restart|start|check)\s+([A-Za-z0-9@._-]+)$", name, re.I)
        sv = next((q.get("default") for q in (t.get("_survey_spec") or {}).get("spec", []) if q.get("variable") == "service"), "")
        if m and m.group(1).lower() not in ("service", "services") and (not sv or sv.lower() == m.group(1).lower()):
            services = [m.group(1).lower()]
    tier = int(lab["tier"]) if str(lab.get("tier", "")).isdigit() else None
    return {"labels": labels, "action": action, "os": os_, "services": services, "tier": tier,
            "read_only": "mi-read-only" in labels or action == "host.service.status", "derived_from": how if action else ""}


def _mapping() -> dict[str, str]:
    try:
        return {r["template"]: r["action"] for r in db.q("SELECT action, template FROM mi_rem_action WHERE template<>''")}
    except Exception:
        return {}


def _row(t: dict, projects: dict[int, dict], mapping: dict[str, str]) -> dict:
    d = derive(t, mapping)
    sf = t.get("summary_fields") or {}
    pid = t.get("project") or (sf.get("project") or {}).get("id")
    proj = projects.get(pid) or {}
    text = " ".join([t.get("name", ""), t.get("description", ""), " ".join(d["labels"]), " ".join(d["services"]),
                     (d["action"] or "").replace(".", " "), d["os"] or "", t.get("playbook", "")])
    return {"template_id": int(t["id"]), "name": t.get("name", ""), "description": t.get("description", ""), **d,
            "playbook": t.get("playbook"), "project_id": pid, "project": proj.get("name") or (sf.get("project") or {}).get("name"),
            "scm_revision": proj.get("scm_revision"), "inventory": (sf.get("inventory") or {}).get("name"),
            "survey": t.get("_survey_spec"), "ask_limit": t.get("ask_limit_on_launch"),
            "ask_variables": t.get("ask_variables_on_launch"), "modified": t.get("modified"), "search_text": text.lower()}


def _upsert(rows: list[dict]) -> None:
    cols = ["template_id", "name", "description", "labels", "action", "os", "services", "tier", "read_only", "playbook",
            "project_id", "project", "scm_revision", "inventory", "survey", "ask_limit", "ask_variables", "modified",
            "derived_from", "search_text"]
    sql = (f"INSERT INTO mi_awx_catalog ({', '.join(cols)}, synced_at) VALUES ({', '.join(['%s'] * len(cols))}, now()) "
           f"ON CONFLICT (template_id) DO UPDATE SET " + ", ".join(f"{c}=EXCLUDED.{c}" for c in cols[1:]) + ", synced_at=now()")
    with db.conn() as c, c.cursor() as cur:
        cur.executemany(sql, [tuple(db.j(r[c]) if c == "survey" and r[c] is not None else r[c] for c in cols) for r in rows])


# ------------------------------------------------------------------ sync
def _awx():
    from mi.clients.awx import Awx
    return Awx()


def _in_scope(t: dict) -> bool:
    lab = str(_setting("awx_catalog_label", "mi-remediation") or "")
    if not lab:
        return True
    return any(x["name"] == lab for x in ((t.get("summary_fields") or {}).get("labels") or {}).get("results", []))


def _fetch(cli, t: dict) -> dict:
    if t.get("survey_enabled"):
        try:
            t["_survey_spec"] = cli._req("GET", f"job_templates/{t['id']}/survey_spec/")
        except Exception:
            t["_survey_spec"] = None
    return t


def _projects(cli) -> dict[int, dict]:
    try:
        return {p["id"]: p for p in cli._all("projects/", max_items=100000)}
    except Exception as exc:                       # the AWX user may not read projects: no revisions then
        log.info("projects not readable: %s", exc)
        return {}


def full_sync(by: str = "schedule") -> dict:
    """Re-read every template in scope; remove the ones that are gone. Also sets the activity-stream watermark."""
    from mi.clients.awx import mode
    init()
    if mode() == "off":
        return {"ok": False, "error": "AWX integration is off"}
    t0 = time.time()
    cli = _awx()
    try:
        latest = (cli._req("GET", "activity_stream/", params={"order_by": "-id", "page_size": 1}).get("results") or [{}])[0]
    except Exception:
        latest = {}
    lab = str(_setting("awx_catalog_label", "mi-remediation") or "")
    params = {"labels__name": lab} if lab else {}
    templates = [t for t in cli._all("job_templates/", max_items=100000, **params) if _in_scope(t)]
    projects, mapping = _projects(cli), _mapping()
    rows = [_row(_fetch(cli, t), projects, mapping) for t in templates]
    seen = [r["template_id"] for r in rows]
    _upsert(rows)
    gone = db.q("DELETE FROM mi_awx_catalog WHERE NOT (template_id = ANY(%s)) RETURNING template_id", (seen,))
    took = round(time.time() - t0, 2)
    _put("watermark", int(latest.get("id") or 0))        # 0: AWX has no activity yet; changes from now on count
    res = {"ok": True, "kind": "full", "templates": len(rows), "removed": len(gone), "seconds": took, "by": by,
           "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    _put("last_full", res)
    _put("last_error", None)
    _bump(res)
    return res


def delta_sync(by: str = "schedule") -> dict:
    """What changed in AWX since the last activity-stream id seen: refresh just those templates (or a project's)."""
    from mi.clients.awx import AwxError, mode
    init()
    if mode() == "off":
        return {"ok": False, "error": "AWX integration is off"}
    wm = _state("watermark")
    if wm is None:
        return full_sync(by + " (no watermark yet)")
    t0 = time.time()
    cli = _awx()
    acts = cli._all("activity_stream/", max_items=5000, id__gt=wm, order_by="id")
    tids, pids, full = set(), set(), False
    for a in acts:
        obj = a.get("object1")
        refs = (a.get("summary_fields") or {}).get(obj) or []
        if obj == "job_template":
            tids |= {r["id"] for r in refs if r.get("id")} or set()
            if not refs or not any(r.get("id") for r in refs):
                full = True
        elif obj == "project":
            pids |= {r["id"] for r in refs if r.get("id")}
        elif obj in ("label", "survey_spec", "inventory"):
            full = True                            # rare: re-read everything rather than chase the relation
    if acts:
        _put("watermark", max(a["id"] for a in acts))
    if full or len(tids) > 500:
        return full_sync(by + " (changes need a full pass)")
    projects, mapping = (_projects(cli) if pids or tids else {}), _mapping()
    for pid in pids:                               # a project update: new revision for all its templates
        tids |= {r["template_id"] for r in db.q("SELECT template_id FROM mi_awx_catalog WHERE project_id=%s", (pid,))}
        tids |= {t["id"] for t in cli._all("job_templates/", max_items=100000, project=pid)}
    rows, removed = [], 0
    for tid in sorted(tids):
        try:
            t = cli._req("GET", f"job_templates/{tid}/")
        except AwxError as exc:
            if "404" in str(exc):
                removed += len(db.q("DELETE FROM mi_awx_catalog WHERE template_id=%s RETURNING 1", (tid,)))
                continue
            raise
        if _in_scope(t):
            rows.append(_row(_fetch(cli, t), projects, mapping))
        else:
            removed += len(db.q("DELETE FROM mi_awx_catalog WHERE template_id=%s RETURNING 1", (tid,)))
    if rows:
        _upsert(rows)
    res = {"ok": True, "kind": "changes", "activity": len(acts), "updated": len(rows), "removed": removed,
           "seconds": round(time.time() - t0, 2), "by": by, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    _put("last_delta", res)
    _put("last_error", None)
    if rows or removed:
        _bump(res)
    return res


def tick() -> dict:
    """The scheduled step: a full pass when due (or never done), else the change sync."""
    last = _state("last_full") or {}
    hours = float(_setting("awx_catalog_full_hours", 24) or 24)
    due = not last or (time.time() - time.mktime(time.strptime(last["at"], "%Y-%m-%dT%H:%M:%SZ")) + time.timezone) > hours * 3600
    try:
        return full_sync("schedule") if due else delta_sync("schedule")
    except Exception as exc:
        _put("last_error", {"error": str(exc)[:300], "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        raise


def on_webhook(payload: dict) -> dict:
    """An AWX notification (project update succeeded, or anything else): sync the changes now."""
    _put("last_webhook", {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                          "name": str(payload.get("name", ""))[:120], "status": payload.get("status")})
    return delta_sync("webhook")


def _bump(res: dict) -> None:
    from mi import events
    try:
        events.emit(None, "awx-catalog", "awx_catalog_synced",
                    f"AWX catalog: {res.get('templates', res.get('updated', 0))} template(s) {res['kind']} sync", payload=res)
    except Exception:
        pass


# ------------------------------------------------------------------ search and choice
def resolve(action: str, os_: str | None = None, service: str | None = None) -> dict | None:
    """The template to launch for an action: one made for this service first, else the generic one (no service
    label), else none. Read-only templates are never chosen for a write action."""
    init()
    svc = (service or "").lower()
    r = db.q1("SELECT * FROM mi_awx_catalog WHERE action=%s AND (os IS NULL OR %s::text IS NULL OR os=%s) "
              "AND (cardinality(services)=0 OR %s = ANY(services)) "
              "ORDER BY (%s = ANY(services)) DESC, (derived_from='labels') DESC, template_id LIMIT 1",
              (action, os_, os_, svc, svc))
    return dict(r) if r else None


def search(text: str = "", action: str | None = None, os_: str | None = None, service: str | None = None,
           limit: int = 10, read_only: bool | None = None) -> list[dict]:
    """Filter on the structured fields, then rank by full text."""
    init()
    where, args = ["true"], []
    if action:
        where.append("action=%s")
        args.append(action)
    if os_:
        where.append("(os IS NULL OR os=%s)")
        args.append(os_)
    if service:
        where.append("(cardinality(services)=0 OR %s = ANY(services))")
        args.append(service.lower())
    if read_only is not None:
        where.append("read_only=%s")
        args.append(read_only)
    words = [w for w in re.findall(r"[a-z0-9_.@-]+", (text or "").lower()) if len(w) > 2][:12]
    q = " | ".join(re.sub(r"[^a-z0-9_]", "", w) for w in words if re.sub(r"[^a-z0-9_]", "", w))
    rank = "ts_rank(tsv, to_tsquery('simple', %s))" if q else "0::real"
    order = [f"({'%s = ANY(services)' if service else 'false'}) DESC", f"{rank} DESC", "template_id"]
    sql = (f"SELECT template_id, name, description, labels, action, os, services, tier, read_only, project, scm_revision, "
           f"playbook, derived_from, {rank} AS rank FROM mi_awx_catalog WHERE {' AND '.join(where)}"
           + (" AND tsv @@ to_tsquery('simple', %s)" if q and not (action or service) else "")
           + f" ORDER BY {', '.join(order)} LIMIT %s")
    params = ([q] if q else []) + args + ([q] if q and not (action or service) else []) + \
             ([service.lower()] if service else []) + ([q] if q else []) + [limit]
    return [dict(r) for r in db.q(sql, tuple(params))]


def status() -> dict:
    init()
    c = db.q1("SELECT count(*) AS n, count(*) FILTER (WHERE cardinality(services)>0) AS specific, "
              "count(*) FILTER (WHERE action IS NULL) AS no_action, max(synced_at) AS synced FROM mi_awx_catalog") or {}
    return {"templates": c.get("n", 0), "service_specific": c.get("specific", 0), "without_action": c.get("no_action", 0),
            "last_synced": c["synced"].isoformat() if c.get("synced") else None, "last_full": _state("last_full"),
            "last_delta": _state("last_delta"), "last_webhook": _state("last_webhook"), "last_error": _state("last_error"),
            "watermark": _state("watermark"), "label": _setting("awx_catalog_label", "mi-remediation"),
            "delta_s": _setting("awx_catalog_delta_s", 60), "full_hours": _setting("awx_catalog_full_hours", 24)}


def entries(q: str = "", limit: int = 200) -> list[dict]:
    init()
    if q:
        return search(q, limit=limit)
    return [dict(r) for r in db.q("SELECT template_id, name, description, labels, action, os, services, tier, read_only, "
                                  "project, scm_revision, playbook, derived_from, synced_at FROM mi_awx_catalog "
                                  "ORDER BY name LIMIT %s", (limit,))]
