"""Admin API: settings (connections, sign-in, network, health), connection tests, health, users, roles, audit.
Only users with the admin flag (Admin → Users, or `mi admin grant-admin <login>`) may call these."""
from __future__ import annotations

import asyncio
import re

from fastapi import APIRouter, Body, HTTPException, Request

from mi import access, db, health, runtime

router = APIRouter()
CAPS = ["declare", "pause", "resolve", "warroom_post", "presenter", "workflow_admin"]
DOMAINS = ["mi", "application", "infrastructure", "network", "security"]


def admin(request: Request) -> dict:
    from mi.api.app import need_user
    u = need_user(request)
    if not access.is_admin(u):
        raise HTTPException(403, "Admin only. Ask an admin, or on the host: mi admin grant-admin <login>")
    return u


def actor(u: dict) -> str:
    return f"{u.get('display', u['name'])} ({u['auth']})"


def platform_facts() -> dict:
    """How this install runs, for the Cockpit's Admin menu (Cluster page, read-only database page, lab pages)."""
    import os
    from mi import cluster
    k8s = cluster.in_cluster() or os.environ.get("MI_DEPLOYMENT") == "kubernetes"
    return {"kubernetes": k8s, "lab": os.environ.get("MI_LAB_ENABLED", "true").lower() != "false",
            "datastore_editable": not k8s or os.environ.get("MI_DATASTORE_EDIT") == "1",
            "restart_allowed": cluster.restart_allowed()}


# ------------------------------------------------------------------ settings
@router.get("/api/admin/settings")
def get_settings(request: Request) -> dict:
    admin(request)
    return {"settings": runtime.describe(), "roles": list(access.roles()), "platform": platform_facts(),
            "connectors": [{"id": k, "name": v["name"], "group": v["group"], "critical": v.get("critical", False)}
                           for k, v in health.CONNECTORS.items()]}


@router.put("/api/admin/settings")
def put_settings(request: Request, body: dict = Body(...)) -> dict:
    u = admin(request)
    values: dict = body.get("values") or {}
    errors, ready = {}, {}
    for key, val in values.items():                    # validate everything first: all or nothing
        d = runtime.BY_KEY.get(key)
        if not d:
            errors[key] = "unknown setting"
            continue
        if d.kind == "secret" and (val is None or val == ""):
            continue                                   # blank secret = keep the saved one
        try:
            v = runtime._cast(d, val)
            if d.kind == "url" and v and not re.match(r"^https?://[^/\s]+", v):
                raise ValueError("must start with http:// or https://")
            if d.kind == "select" and d.options and v not in d.options:
                raise ValueError(f"one of {', '.join(d.options)}")
            if key == "entra.default_role" and v not in access.roles():
                raise ValueError("unknown role")
            if d.kind == "json":
                bad = [r for r in (v or {}).values() if r not in access.roles()]
                if bad:
                    raise ValueError(f"unknown role(s): {', '.join(bad)}")
            if key.startswith("alias_") and v and not re.match(runtime.ALIAS_RE, v):
                raise ValueError("up to 30 letters, digits, spaces and . & ( ) / + -")
            if key == "comms_timezone" and v:
                from zoneinfo import ZoneInfo
                try:
                    ZoneInfo(v)
                except Exception:
                    raise ValueError("an IANA time zone, e.g. Asia/Kolkata or UTC") from None
            if key == "snow_mi_query" and v and ("javascript:" in v.lower() or len(v) > 500):
                raise ValueError("a plain encoded query (no javascript:), up to 500 characters")
            if d.kind == "int" and v < 0:
                raise ValueError("must be positive")
            ready[key] = v
        except (ValueError, TypeError) as exc:
            errors[key] = str(exc)
    if errors:
        raise HTTPException(400, {"errors": errors})
    for key, v in ready.items():
        runtime.save(key, v, actor(u))
    return {"ok": True, "saved": list(ready)}


@router.delete("/api/admin/settings/{key}")
def reset_setting(key: str, request: Request) -> dict:
    u = admin(request)
    if key not in runtime.BY_KEY:
        raise HTTPException(404, "unknown setting")
    runtime.reset(key, actor(u))
    return {"ok": True}


# ------------------------------------------------------------------ tests + health
@router.post("/api/admin/test/{connector}")
async def test_connection(connector: str, request: Request, body: dict = Body(default={})) -> dict:
    u = admin(request)
    if connector not in health.CONNECTORS:
        raise HTTPException(404, "unknown connector")
    kw = {"send": True} if body.get("send") and connector.startswith("teams_") and connector != "teams_outgoing" else {}
    res = await asyncio.to_thread(health.run, connector, True, body.get("values") or {}, **kw)
    runtime.audit(actor(u), "test", connector, f"{res['status']}: {res['message'][:200]}")
    return res


@router.get("/api/admin/scale")
def get_scale(request: Request) -> dict:
    """What the platform is carrying now, and the sizes fixed when its processes start (shown, not editable:
    they size processes and Postgres itself, so they change with a restart — see docs/15)."""
    admin(request)
    import os
    one = lambda sql: (db.q1(sql) or {}).get("v")  # noqa: E731
    load = {
        "running_mis": one("SELECT count(*) AS v FROM mi_incident WHERE mode='mi' AND NOT historical AND stage NOT IN ('RESOLVED','REJECTED')"),
        "largest_war_room": one("SELECT coalesce(max(n),0) AS v FROM (SELECT count(*) AS n FROM mi_warroom_member m JOIN mi_incident i "
                                "ON i.number=m.incident WHERE i.stage NOT IN ('RESOLVED','REJECTED') GROUP BY m.incident) x"),
        "pending_approvals": one("SELECT count(*) AS v FROM mi_approval WHERE status='pending'"),
        "db_connections": one("SELECT count(*) AS v FROM pg_stat_activity WHERE datname=current_database()"),
        "db_size": one("SELECT pg_size_pretty(pg_database_size(current_database())) AS v"),
    }
    from mi import cluster
    reps = cluster.replicas()                     # {} outside Kubernetes
    k8s = bool(reps) or platform_facts()["kubernetes"]
    api_w, pool = int(os.environ.get("API_WORKERS", "2")), int(os.environ.get("PG_POOL_MAX", "16"))
    n_api, n_worker, n_intake = reps.get("api", 1), reps.get("worker", 1), reps.get("intake", 1)
    need = (n_api * api_w + n_worker + n_intake) * pool + 40
    maxc = one("SELECT current_setting('max_connections') AS v")
    startup = [
        {"key": "API_WORKERS", "label": "Cockpit API processes per pod" if k8s else "Cockpit API processes",
         "value": api_w, "where": "API pod" if k8s else "API container", "why": "one per CPU core requested by the pod"},
        {"key": "WORKER_ACTIVITIES", "label": "Agent steps in parallel per worker", "value": os.environ.get("WORKER_ACTIVITIES", "64"),
         "where": "worker pod" if k8s else "worker container", "why": "add worker replicas to scale out"},
        {"key": "PG_POOL_MAX", "label": "DB connections per process", "value": pool, "where": "every process", "why": ""},
        {"key": "PG_MAX_CONNECTIONS", "label": "Postgres connection limit", "value": maxc, "where": "Postgres / RDS",
         "why": f"needs ≥ {need} with today's replicas: (api {n_api} × {api_w} + worker {n_worker} + intake {n_intake}) × {pool} + 40"
                + (" · too low" if maxc and int(maxc) < need else "") + (" · on RDS put RDS Proxy in front" if k8s else "")},
    ]
    return {"load": load, "startup": startup, "kubernetes": k8s, "replicas": reps}


# ------------------------------------------------------------------ database & cache (datastore file)
def _ds_values(kind: str, body: dict) -> dict:
    from mi import datastore
    from mi.config import settings
    if kind not in ("postgres", "redis"):
        raise HTTPException(400, "kind must be postgres or redis")
    cur = datastore.merge_current(kind, settings.pg_dsn_env, settings.redis_url_env)
    return datastore.merge_form(kind, body.get("values") or {}, cur)


@router.get("/api/admin/datastore")
def ds_get(request: Request) -> dict:
    admin(request)
    from mi import datastore
    from mi.config import settings
    return {**datastore.describe(settings.pg_dsn_env, settings.redis_url_env), **platform_facts()}


def _ds_editable() -> None:
    """On Kubernetes the database and cache addresses belong to the deployment (Helm values / the mi-env secret, RDS
    and ElastiCache): editing them here would fight with it. MI_DATASTORE_EDIT=1 allows it anyway."""
    if not platform_facts()["datastore_editable"]:
        raise HTTPException(409, "On Kubernetes the database and cache are set in the deployment: PG_DSN / REDIS_URL in "
                                 ".env (the mi-env secret) or the Helm values, then make k8s-deploy. Shown here read-only.")


@router.post("/api/admin/datastore/test")
def ds_test(request: Request, body: dict = Body(...)) -> dict:
    admin(request)
    from mi import datastore
    kind = body.get("kind", "")
    v = _ds_values(kind, body)
    return datastore.test_pg(v) if kind == "postgres" else datastore.test_redis(v)


@router.put("/api/admin/datastore")
def ds_save(request: Request, body: dict = Body(...)) -> dict:
    """Saved only if a connection test with exactly these values passes; applies when services restart."""
    u = admin(request)
    _ds_editable()
    from mi import datastore
    kind = body.get("kind", "")
    v = _ds_values(kind, body)
    r = datastore.test_pg(v) if kind == "postgres" else datastore.test_redis(v)
    if not r["ok"]:
        raise HTTPException(400, "Not saved: the connection test failed — " + "; ".join(
            f"{s['name']}: {s['detail']}" for s in r["steps"] if s["status"] == "fail"))
    datastore.save(kind, v, u["name"])
    shown = f"{v.get('user') or v.get('username') or ''}@{v.get('host')}:{v.get('port')}/{v.get('database', v.get('db'))}"
    runtime.audit(u["name"], "datastore", kind, f"saved {shown} (applies after restart)")
    return {"ok": True, "test": r, "restart_needed": True}


@router.delete("/api/admin/datastore/{kind}")
def ds_reset(kind: str, request: Request) -> dict:
    u = admin(request)
    _ds_editable()
    from mi import datastore
    datastore.reset(kind)
    runtime.audit(u["name"], "datastore", kind, "back to .env (applies after restart)")
    return {"ok": True, "restart_needed": True}


@router.post("/api/admin/datastore/restart")
def ds_restart(request: Request) -> dict:
    u = admin(request)
    _ds_editable()
    from mi import datastore
    from mi.config import settings
    import os
    if os.environ.get("MI_SUPERVISED") != "1":
        raise HTTPException(409, "These services are not run by Docker here: restart them yourself "
                                 "(scripts/dev_native.sh stop && start).")
    ok = datastore.request_restart(settings.redis_url)
    runtime.audit(u["name"], "datastore", "restart", "platform services asked to restart")
    return {"ok": ok}


@router.get("/api/admin/health")
def get_health(request: Request) -> dict:
    admin(request)
    return {"connectors": health.state()}


@router.post("/api/admin/pollers/start")
async def start_pollers(request: Request) -> dict:
    """Start any polling workflow that is not running (ServiceNow intake, OpsRamp, health checks, Teams sync)."""
    u = admin(request)
    from mi.api.app import temporal
    from mi.cli import ensure_pollers
    res = await ensure_pollers(await temporal(), quiet=True)
    runtime.audit(actor(u), "pollers", "start", ", ".join(f"{k}: {v}" for k, v in res.items()))
    return res


@router.post("/api/admin/health/run")
async def run_health(request: Request) -> dict:
    admin(request)
    res = await asyncio.to_thread(health.run_all)
    await asyncio.to_thread(health.record, res)
    return {"connectors": health.state()}


@router.get("/api/health/summary")
def health_summary(request: Request) -> dict:
    """For every signed-in user: dashboard tile and the 'integration down' banner."""
    from mi.api.app import need_user
    need_user(request)
    st = health.state()
    known = [s for s in st if s["status"] not in ("unknown", "skip")]
    return {"total": len(known), "ok": sum(1 for s in known if s["status"] == "ok"),
            "warn": [s["name"] for s in known if s["status"] == "warn"],
            "down": [{"name": s["name"], "message": s["message"], "since": s["since"], "critical": s["critical"]}
                     for s in known if s["status"] == "fail"],
            "last_check": max([s["last_ts"] for s in st if s["last_ts"]], default=None)}


# ------------------------------------------------------------------ users
def _user_row(login: str) -> dict:
    r = db.q1("SELECT * FROM mi_user WHERE login=%s", (login,))
    if not r:
        raise HTTPException(404, "user not found")
    return r


def _admins_left(excluding: str) -> int:
    return db.q1("SELECT count(*) AS n FROM mi_user WHERE admin AND enabled AND login<>%s", (excluding,))["n"]


def _check_pw(pw: str) -> None:
    if len(pw or "") < 10:
        raise HTTPException(400, "password: at least 10 characters")


@router.get("/api/admin/users")
def list_users(request: Request) -> list[dict]:
    admin(request)
    return db.q("SELECT login, name, team, upn, role, admin, enabled, (password_hash IS NOT NULL) AS has_password, "
                "created_at, updated_at, last_login FROM mi_user ORDER BY enabled DESC, role, name")


@router.post("/api/admin/users")
def create_user(request: Request, body: dict = Body(...)) -> dict:
    u = admin(request)
    login = (body.get("login") or "").strip().lower()
    if not re.match(r"^[a-z0-9][a-z0-9._-]{1,62}$", login):
        raise HTTPException(400, "login: letters, digits, . _ - (2–63 characters)")
    if db.q1("SELECT 1 AS x FROM mi_user WHERE login=%s", (login,)):
        raise HTTPException(409, "login already exists")
    if body.get("role") not in access.roles():
        raise HTTPException(400, "unknown role")
    pw = body.get("password") or ""
    if pw:
        _check_pw(pw)
    db.q("INSERT INTO mi_user (login, name, team, upn, role, admin, password_hash) VALUES (%s,%s,%s,%s,%s,%s,%s)",
         (login, body.get("name") or login, body.get("team") or "", (body.get("upn") or "").strip() or None,
          body["role"], bool(body.get("admin")), runtime.hash_password(pw) if pw else None))
    runtime.audit(actor(u), "user", login, f"created as {body['role']}{' + admin' if body.get('admin') else ''}"
                  f"{'' if pw else ' (Entra only, no local password)'}")
    runtime._access_cache["t"] = 0
    return {"ok": True}


@router.patch("/api/admin/users/{login}")
def update_user(login: str, request: Request, body: dict = Body(...)) -> dict:
    u = admin(request)
    row = _user_row(login)
    changes = {}
    for f in ("name", "team", "upn", "role", "admin", "enabled"):
        if f in body and body[f] != row[f]:
            changes[f] = body[f]
    if "role" in changes and changes["role"] not in access.roles():
        raise HTTPException(400, "unknown role")
    if (changes.get("admin") is False or changes.get("enabled") is False) and row["admin"] and _admins_left(login) == 0:
        raise HTTPException(400, "this is the last enabled admin: make someone else admin first")
    if "upn" in changes:
        changes["upn"] = (changes["upn"] or "").strip() or None
    if changes:
        sets = ", ".join(f"{k}=%s" for k in changes)
        db.q(f"UPDATE mi_user SET {sets}, updated_at=now() WHERE login=%s", (*changes.values(), login))
        runtime.audit(actor(u), "user", login, ", ".join(f"{k}: {row[k]} → {v}" for k, v in changes.items()))
        runtime._access_cache["t"] = 0
    return {"ok": True, "changed": list(changes)}


@router.post("/api/admin/users/{login}/password")
def set_password(login: str, request: Request, body: dict = Body(...)) -> dict:
    u = admin(request)
    _user_row(login)
    pw = body.get("password") or ""
    if body.get("remove"):
        db.q("UPDATE mi_user SET password_hash=NULL, updated_at=now() WHERE login=%s", (login,))
        runtime.audit(actor(u), "user", login, "local password removed (Entra ID only)")
        return {"ok": True}
    _check_pw(pw)
    db.q("UPDATE mi_user SET password_hash=%s, updated_at=now() WHERE login=%s", (runtime.hash_password(pw), login))
    runtime.audit(actor(u), "user", login, "password set")
    return {"ok": True}


@router.delete("/api/admin/users/{login}")
def delete_user(login: str, request: Request) -> dict:
    u = admin(request)
    row = _user_row(login)
    if login == u["name"]:
        raise HTTPException(400, "you can't delete yourself")
    if row["admin"] and _admins_left(login) == 0:
        raise HTTPException(400, "this is the last enabled admin")
    db.q("DELETE FROM mi_user WHERE login=%s", (login,))
    runtime.audit(actor(u), "user", login, "deleted")
    runtime._access_cache["t"] = 0
    return {"ok": True}


# ------------------------------------------------------------------ roles
@router.get("/api/admin/roles")
def list_roles(request: Request) -> dict:
    admin(request)
    used = {r["role"]: r["n"] for r in db.q("SELECT role, count(*) AS n FROM mi_user GROUP BY role")}
    return {"roles": [{**r, "users": used.get(r["id"], 0)} for r in db.q("SELECT * FROM mi_role ORDER BY approve_max_tier DESC, id")],
            "capabilities": CAPS, "domains": DOMAINS}


def _role_body(body: dict) -> dict:
    tier = int(body.get("approve_max_tier", 0))
    if tier not in (0, 1, 2, 3):
        raise HTTPException(400, "approve_max_tier must be 0–3")
    doms = [d for d in body.get("approve_domains", []) if d in DOMAINS]
    can = [c for c in body.get("can", []) if c in CAPS]
    if not (body.get("label") or "").strip():
        raise HTTPException(400, "label required")
    return {"label": body["label"].strip(), "description": body.get("description", ""), "approve_max_tier": tier,
            "approve_domains": doms, "can": can}


@router.post("/api/admin/roles")
def create_role(request: Request, body: dict = Body(...)) -> dict:
    u = admin(request)
    rid = (body.get("id") or "").strip().lower()
    if not re.match(r"^[a-z][a-z0-9_]{2,40}$", rid):
        raise HTTPException(400, "id: lowercase letters, digits, underscore")
    if db.q1("SELECT 1 AS x FROM mi_role WHERE id=%s", (rid,)):
        raise HTTPException(409, "role exists")
    r = _role_body(body)
    db.q("INSERT INTO mi_role (id, label, description, approve_max_tier, approve_domains, can) VALUES (%s,%s,%s,%s,%s,%s)",
         (rid, r["label"], r["description"], r["approve_max_tier"], db.j(r["approve_domains"]), db.j(r["can"])))
    runtime.audit(actor(u), "role", rid, f"created: {r}")
    runtime._access_cache["t"] = 0
    return {"ok": True}


@router.put("/api/admin/roles/{rid}")
def update_role(rid: str, request: Request, body: dict = Body(...)) -> dict:
    u = admin(request)
    if not db.q1("SELECT 1 AS x FROM mi_role WHERE id=%s", (rid,)):
        raise HTTPException(404, "role not found")
    r = _role_body(body)
    db.q("UPDATE mi_role SET label=%s, description=%s, approve_max_tier=%s, approve_domains=%s, can=%s WHERE id=%s",
         (r["label"], r["description"], r["approve_max_tier"], db.j(r["approve_domains"]), db.j(r["can"]), rid))
    runtime.audit(actor(u), "role", rid, f"updated: tier ≤{r['approve_max_tier']} {r['approve_domains']} can {r['can']}")
    runtime._access_cache["t"] = 0
    return {"ok": True}


@router.delete("/api/admin/roles/{rid}")
def delete_role(rid: str, request: Request) -> dict:
    u = admin(request)
    r = db.q1("SELECT * FROM mi_role WHERE id=%s", (rid,))
    if not r:
        raise HTTPException(404, "role not found")
    if r["builtin"]:
        raise HTTPException(400, "built-in roles can be edited but not deleted")
    if db.q1("SELECT 1 AS x FROM mi_user WHERE role=%s", (rid,)):
        raise HTTPException(400, "role is assigned to users")
    db.q("DELETE FROM mi_role WHERE id=%s", (rid,))
    runtime.audit(actor(u), "role", rid, "deleted")
    runtime._access_cache["t"] = 0
    return {"ok": True}


# ------------------------------------------------------------------ audit
@router.get("/api/admin/audit")
def get_audit(request: Request) -> list[dict]:
    admin(request)
    return db.q("SELECT * FROM mi_setting_audit ORDER BY id DESC LIMIT 300")


# ------------------------------------------------------------------ message templates (war room / executive)
@router.get("/api/admin/comms-templates")
async def comms_templates_list(request: Request) -> dict:
    admin(request)
    from mi import comms_templates
    mis = db.q("SELECT number, title, stage FROM mi_incident WHERE mode='mi' OR stage IN ('RESOLVED','MONITORING','MITIGATING',"
               "'INVESTIGATING','DECLARED') ORDER BY created_at DESC LIMIT 15")
    return {"templates": await asyncio.to_thread(comms_templates.listing), "vars": comms_templates.VARS,
            "mis": [dict(m) for m in mis], "exec_ai": bool(runtime.get("comms_exec_ai"))}


@router.put("/api/admin/comms-templates/{key}")
async def comms_template_save(key: str, request: Request, body: dict = Body(...)) -> dict:
    u = admin(request)
    from mi import comms_templates
    try:
        return await asyncio.to_thread(comms_templates.save, key, str(body.get("text") or ""), bool(body.get("enabled", True)), actor(u))
    except KeyError as exc:
        raise HTTPException(404, f"no template {key}") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/api/admin/comms-templates/{key}")
async def comms_template_reset(key: str, request: Request) -> dict:
    u = admin(request)
    from mi import comms_templates
    if key not in comms_templates.DEFAULTS:
        raise HTTPException(404, f"no template {key}")
    return await asyncio.to_thread(comms_templates.reset, key, actor(u))


@router.post("/api/admin/comms-templates/{key}/preview")
async def comms_template_preview(key: str, request: Request, body: dict = Body(...)) -> dict:
    """The template (as typed, unsaved) filled with a real MI's facts."""
    admin(request)
    from mi import comms_templates
    from mi.agents import comms
    if key not in comms_templates.DEFAULTS:
        raise HTTPException(404, f"no template {key}")
    number = str(body.get("number") or "")
    if not db.q1("SELECT 1 AS x FROM mi_incident WHERE number=%s", (number,)):
        raise HTTPException(404, "pick an MI to preview with")
    which = key.split(".", 1)[1]
    v = await asyncio.to_thread(comms.facts, number, "resolved" if which == "resolved" else "update", "preview")
    text = str(body.get("text") or comms_templates.get(key)["text"])
    title, text_body = comms_templates.render(text, v)
    return {"title": title, "body": text_body, "unknown": comms_templates.unknown(text),
            "empty": sorted(k for k, val in v.items() if val in ("", None))}


# ------------------------------------------------------------------ Admin → Platform → Cluster
def _k8s_error(exc: Exception) -> HTTPException:
    from mi import cluster
    if isinstance(exc, cluster.ClusterError):
        return HTTPException(exc.status if exc.status in (400, 403, 404, 409) else 502, str(exc))
    return HTTPException(502, f"{type(exc).__name__}: {exc}")


@router.get("/api/admin/cluster")
async def cluster_overview(request: Request) -> dict:
    admin(request)
    from mi import cluster
    try:
        return await asyncio.to_thread(cluster.overview)
    except Exception as exc:
        raise _k8s_error(exc) from exc


@router.get("/api/admin/cluster/logs")
async def cluster_logs(request: Request, pod: str, container: str = "", tail: int = 100, previous: bool = False) -> dict:
    u = admin(request)
    from mi import cluster
    try:
        text = await asyncio.to_thread(cluster.logs, pod, container, tail, previous)
    except Exception as exc:
        raise _k8s_error(exc) from exc
    runtime.audit(actor(u), "cluster", "logs", f"{pod}{'/' + container if container else ''}{' (previous)' if previous else ''}")
    return {"pod": pod, "container": container, "previous": previous, "text": text}


@router.post("/api/admin/cluster/restart/{name}")
async def cluster_restart(name: str, request: Request) -> dict:
    """Admins only: rolling restart of one platform deployment (old pods stop once new ones are ready)."""
    u = admin(request)
    from mi import cluster
    try:
        res = await asyncio.to_thread(cluster.restart, name)
    except Exception as exc:
        runtime.audit(actor(u), "cluster", "restart", f"{name}: refused or failed: {exc}"[:300])
        raise _k8s_error(exc) from exc
    runtime.audit(actor(u), "cluster", "restart", f"rolling restart of {name} ({res['strategy'] or 'RollingUpdate'})")
    return res
