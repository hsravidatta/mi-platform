"""MI API + MI Cockpit (lite).

Sign-in: local accounts (COCKPIT_USERS). Microsoft Entra ID via Keycloak arrives in milestone 3 (docs/05 §2);
the login page already shows the switch, driven by AUTH_ENTRA_ENABLED.
Run: uvicorn mi.api.app:app --port 8000
"""
from __future__ import annotations

import asyncio
import logging
import base64
import hashlib
import hmac
import html
import json
import re
from pathlib import Path

import redis.asyncio as aioredis
from fastapi import File, UploadFile, Body, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.middleware.sessions import SessionMiddleware
from temporalio.client import Client
from temporalio.service import RPCError

from mi import access, db, events, warroom
from mi.api import cockpit as ck
from mi.config import settings
from mi.tools import registry

log = logging.getLogger("mi.api")
app = FastAPI(title="MI platform API")
app.add_middleware(SessionMiddleware, secret_key=settings.session_secret, same_site="lax", max_age=12 * 3600)
from mi import telemetry as _telemetry  # noqa: E402
_telemetry.setup("api", app)
from mi.api.admin import router as admin_router  # noqa: E402
from mi.api.entra import router as entra_router  # noqa: E402

from mi.api.agents_api import router as agents_router  # noqa: E402
from mi.api.m365_api import router as m365_router  # noqa: E402
from mi.api.profile_api import router as profile_router  # noqa: E402

app.include_router(entra_router)
app.include_router(m365_router)
app.include_router(admin_router)
app.include_router(agents_router)
app.include_router(profile_router)
from mi.api.remediation_api import router as remediation_router  # noqa: E402
app.include_router(remediation_router)
from mi.api.governance_api import router as governance_router  # noqa: E402
app.include_router(governance_router)
from mi.api.catalog_api import router as catalog_router  # noqa: E402
app.include_router(catalog_router)
from mi.api.agui_api import router as agui_router  # noqa: E402
app.include_router(agui_router)
STATIC = Path(__file__).parent / "static"
_temporal: Client | None = None
_tasks: set[asyncio.Task] = set()


async def temporal() -> Client:
    global _temporal
    if _temporal is None:
        from mi import telemetry
        _temporal = await Client.connect(settings.temporal_host, namespace=settings.temporal_namespace,
                                         interceptors=telemetry.temporal_interceptors())
    return _temporal


def user(request: Request) -> dict | None:
    return request.session.get("user")


def need_user(request: Request) -> dict:
    u = user(request)
    if not u:
        raise HTTPException(401, "login required")
    from mi import impersonation
    if u.get("impersonator"):
        if impersonation.expired(u) or not impersonation.cfg()["enabled"]:
            orig = impersonation.stop(u, "expired" if impersonation.expired(u) else "impersonation turned off")
            request.session["user"] = u = orig
        else:
            impersonation.current.set(u["impersonator"]["name"])
    # re-read person and role on every request, so Admin changes (role, disable) apply at once
    person = access._person(login=u["name"]) or (access._person(upn=u["upn"]) if u.get("upn") else None)
    if person is not None:
        if person.get("enabled") is False:
            request.session.clear()
            raise HTTPException(401, "account disabled")
        fresh = {**u, "display": person.get("name") or u.get("display", u["name"]), "team": person.get("team", ""),
                 "role": person.get("role") or u["role"], "admin": bool(person.get("admin"))}
        fresh["role_label"] = access.roles().get(fresh["role"], {}).get("label", fresh["role"])
        if fresh != u:
            request.session["user"] = u = fresh
    elif "display" not in u:
        u = {**access.by_login(u["name"]), "auth": u.get("auth", "local")}
        request.session["user"] = u
    return u


DECISIONS = {"declare", "resolve", "approve", "comms_post", "reject"}


def need(request: Request, action: str) -> dict:
    u = need_user(request)
    if not access.can(u["role"], action):
        raise HTTPException(403, f"{u.get('role_label', u['role'])} cannot {action.replace('_', ' ')}")
    not_while_impersonating(u, action)
    return u


def not_while_impersonating(u: dict, action: str) -> None:
    """Admin → Impersonation decides whether decisions may be taken while acting as someone else."""
    if u.get("impersonator") and action in DECISIONS:
        from mi import impersonation
        if not impersonation.cfg()["decisions"]:
            raise HTTPException(403, f"Not while impersonating: decisions ({action}) are off for impersonated sessions "
                                     "(Admin → Access → Impersonation)")


@app.on_event("startup")
def _startup() -> None:
    db.init_schema()
    from mi import datastore, runtime
    runtime.start_refresher()
    datastore.listen_for_restart(settings.redis_url, "api")

    def _rb_pull() -> None:                     # runbooks from Git: a fresh copy at start-up (then webhooks / Pull now)
        try:
            from mi import rbgit
            if rbgit.mode() != "off":
                rbgit.pull("start-up")
        except Exception as exc:
            log.warning("runbooks from Git: pull at start-up failed: %s", exc)
    import threading
    threading.Thread(target=_rb_pull, daemon=True).start()
    try:
        from mi import governance
        governance.start_forwarder()
    except Exception as exc:
        log.warning("audit forwarder not started: %s", exc)


# ------------------------------------------------------------------ sign-in (local; Entra via Keycloak in M3)
LOGIN = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>%BRAND% sign-in</title>
<script>(function(){try{var t=localStorage.getItem("mi.theme")||"dark";if(t==="system")t=matchMedia("(prefers-color-scheme: light)").matches?"light":"dark";document.documentElement.dataset.theme=t;}catch(e){}})();</script><style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b1222;color:#e2e8f0;font:15px/1.5 system-ui,sans-serif}
form{background:#111a2e;border:1px solid #1e293b;border-radius:12px;padding:28px;width:min(360px,92vw)}
h1{font-size:20px;margin:0 0 4px}p{color:#94a3b8;margin:0 0 18px;font-size:13px}
label{display:block;font-size:13px;margin:10px 0 4px}input{width:100%;box-sizing:border-box;padding:10px;border-radius:8px;border:1px solid #334155;background:#0b1222;color:#e2e8f0;font-size:16px}
button{width:100%;margin-top:16px;padding:11px;border:0;border-radius:8px;background:#22d3ee;color:#04202a;font-weight:600;font-size:15px;cursor:pointer}
.ms{background:#1e293b;color:#e2e8f0;margin-top:10px}.ms[disabled]{opacity:.45;cursor:not-allowed}.err{color:#fb7185;font-size:13px}
.logo{max-height:44px;max-width:240px;margin-bottom:10px;display:block}.logo.l{display:none}
[data-theme=light] body{background:#f4f6fb;color:#0f172a}[data-theme=light] form{background:#fff;border-color:#e2e8f0}
[data-theme=light] input{background:#fff;color:#0f172a;border-color:#cbd5e1}[data-theme=light] .ms{background:#eef2f7;color:#0f172a}
[data-theme=light] p{color:#475569}[data-theme=light] button:not(.ms){background:#0891b2;color:#fff}
[data-theme=light] .logo.d{display:none}[data-theme=light] .logo.l{display:block}
</style></head><body><form method="post" action="/login">%LOGO%%H1%<p>AI-led Major Incident Management</p>
%ERR%<label for="u">Username</label><input id="u" name="username" autocomplete="username" required>
<label for="p">Password</label><input id="p" name="password" type="password" autocomplete="current-password" required>
<input type="hidden" name="next" value="%NEXT%"><button type="submit">Sign in with a local account</button>
%MS%%SIM%
<p style="margin-top:14px">Local users: COCKPIT_USERS in .env. People and roles: config/access.yaml (also maps Entra ID users, groups and app roles).</p>
</form></body></html>"""


@app.get("/login", response_class=HTMLResponse)
def login_page(next: str = "/", err: str = "") -> str:
    nxt = html.escape(next)
    ms = (f"<a href='/auth/entra/login?next={nxt}'><button class='ms' type='button'>Sign in with Microsoft (Entra ID)</button></a>"
          if settings.auth_entra_enabled else
          "<button class='ms' type='button' disabled title='Set AUTH_ENTRA_ENABLED, ENTRA_TENANT_ID, ENTRA_CLIENT_ID, ENTRA_CLIENT_SECRET'>"
          "Sign in with Microsoft (Entra ID): not configured</button>")
    sim = ("<a href='/auth/entra/simulate'><button class='ms' type='button'>Simulate an Entra ID sign-in (demo)</button></a>"
           if settings.auth_entra_simulate else "")
    from mi import brand
    b = brand.info()
    d, li = b["dark"] or b["light"], b["light"] or b["dark"]
    logo = (f"<img class='logo d' src='{html.escape(d)}' alt='{html.escape(b['name'])}'>"
            f"<img class='logo l' src='{html.escape(li)}' alt='{html.escape(b['name'])}'>") if d else ""
    h1 = f"<h1>{html.escape(b['name'])}</h1>" if (b["show_name"] or not d) else ""
    return (LOGIN.replace("%BRAND%", html.escape(b["name"])).replace("%LOGO%", logo).replace("%H1%", h1)
            .replace("%ERR%", f"<div class='err'>{html.escape(err)}</div>" if err else "")
            .replace("%NEXT%", html.escape(next)).replace("%MS%", ms).replace("%SIM%", sim))


@app.post("/login")
async def login(request: Request):
    form = await request.form()
    name, pw, nxt = str(form.get("username", "")), str(form.get("password", "")), str(form.get("next") or "/")
    from mi import governance
    from urllib.parse import quote
    lock = governance.lock_state(name)
    if lock["locked"]:
        governance.record_signin(name, "local", "locked", request, reason=f"{lock['failures']} failed attempts; "
                                 f"locked for about {lock['minutes_left']} more min")
        return RedirectResponse("/login?err=" + quote(f"This account is locked after {lock['failures']} failed sign-ins. "
                                                      f"Try again in about {lock['minutes_left']} min or ask an admin.")
                                + f"&next={quote(nxt)}", 303)
    ident = access.local_login(name, pw)
    if ident:
        request.session["user"] = ident
        governance.record_signin(ident["name"], "local", "success", request, display=ident.get("display"))
        return RedirectResponse(nxt if nxt.startswith("/") else "/", 303)
    person = access._person(login=name) if name else None
    why = ("account disabled" if person and person.get("enabled") is False else
           "wrong password" if person or name in settings.users() else "unknown user")
    governance.record_signin(name, "local", "failed", request, reason=why)
    return RedirectResponse(f"/login?err=Invalid+username+or+password&next={quote(nxt)}", 303)


@app.get("/logout")
def logout(request: Request):
    u = request.session.get("user")
    if u:
        from mi import governance
        imp = u.get("impersonator")
        governance.record_signin((imp or {}).get("name") or u["name"], (u.get("auth") or "local").replace(" (simulated)", "-simulated"), "signout", request,
                                 display=(imp or {}).get("display") or u.get("display"))
    request.session.clear()
    return RedirectResponse("/login", 303)


@app.get("/")
def cockpit(request: Request):
    if not user(request):
        return RedirectResponse("/login", 303)
    return FileResponse(STATIC / "index.html")


@app.get("/api/me")
def me(request: Request) -> dict:
    u = need_user(request)
    from mi import runtime
    imp = u.get("impersonator")
    u = {**u, "impersonator": {k: v for k, v in imp.items() if k != "original"} if imp else None}
    return {**u, "permissions": access.permissions(u["role"]), "aliases": runtime.aliases(),
            "itsm": {"mode": settings.itsm_adapter, "url": settings.snow_url.rstrip("/") if settings.itsm_adapter == "pdi" else ""}}


@app.get("/api/access")
def api_access(request: Request) -> dict:
    """Roles and what each can do (for the 'Your access' panel and docs)."""
    need_user(request)
    return {"roles": {k: access.permissions(k) for k in access.roles()}}


# ------------------------------------------------------------------ incidents, timeline, summaries
@app.get("/api/incidents")
def incidents(request: Request) -> list[dict]:
    need_user(request)
    return db.q("SELECT number, title, priority, mode, parent, stage, service, impacted_services, created_at, historical "
                "FROM mi_incident WHERE NOT historical ORDER BY (mode='mi') DESC, created_at DESC LIMIT 100")


@app.get("/api/events")
def all_events(request: Request, after: int = 0, incident: str | None = None) -> list[dict]:
    need_user(request)
    if incident:
        return events.timeline(incident, after)
    return db.q("SELECT * FROM mi_event WHERE id>%s ORDER BY id DESC LIMIT 300", (after,))[::-1]


@app.get("/api/incidents/{number}/summary")
def get_summary(number: str, request: Request) -> dict:
    need_user(request)
    row = db.q1("SELECT body FROM mi_summary WHERE incident=%s ORDER BY version DESC LIMIT 1", (number,))
    return row["body"] if row else {}


@app.post("/api/incidents/{number}/command")
async def command(number: str, request: Request, body: dict = Body(...)) -> dict:
    u = need(request, "pause")
    await (await temporal()).get_workflow_handle(f"mi-{number}").signal("command", {"command": body.get("command")})
    events.emit(number, u["name"], "override", f"Command '{body.get('command')}' by {u['name']}", actor_type="human")
    return {"ok": True}


# ------------------------------------------------------------------ Cockpit read models
# ------------------------------------------------------------------ white-labelling
@app.get("/api/brand")
def api_brand() -> dict:
    from mi import brand
    return brand.info()


@app.get("/brand/logo/{mode}")
def brand_logo(mode: str) -> Response:
    from mi import brand
    r = brand.get(mode) if mode in brand.MODES else None
    if not r:
        raise HTTPException(404, "no logo")
    return Response(r[0], media_type=r[1], headers={"Cache-Control": "public, max-age=3600",
                                                    "X-Content-Type-Options": "nosniff",
                                                    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"})


@app.post("/api/admin/m365/foreign")
def m365_remove_foreign(request: Request) -> dict:
    """Remove Microsoft 365 connections left from the other mode (e.g. emulator ones after switching to live)."""
    u = need_user(request)
    if not access.is_admin(u):
        raise HTTPException(403, "admins only")
    from mi import m365, runtime
    gone = m365.remove_foreign()
    runtime.audit(u["name"], "teams", "m365_remove_foreign", f"removed {len(gone)}: {', '.join(gone)}"[:500])
    return {"removed": gone}


@app.post("/api/admin/brand/logo/{mode}")
async def brand_upload(mode: str, request: Request, file: UploadFile = File(...)) -> dict:
    u = need_user(request)
    if not access.is_admin(u):
        raise HTTPException(403, "admins only")
    from mi import brand, runtime
    data = await file.read(brand.MAX + 1)
    try:
        await asyncio.to_thread(brand.save, mode, data, u["name"])
    except brand.BrandError as exc:
        raise HTTPException(400, str(exc)) from exc
    runtime.audit(u["name"], "brand", f"logo_{mode}", f"uploaded {file.filename}")
    return brand.info()


@app.delete("/api/admin/brand/logo/{mode}")
def brand_delete(mode: str, request: Request) -> dict:
    u = need_user(request)
    if not access.is_admin(u):
        raise HTTPException(403, "admins only")
    from mi import brand, runtime
    brand.remove(mode)
    runtime.audit(u["name"], "brand", f"logo_{mode}", "removed")
    return brand.info()


@app.get("/api/badges")
async def api_badges(request: Request) -> dict:
    """Header badges: three counts, cheap enough for every live event."""
    need_user(request)
    r = await asyncio.to_thread(db.q1,
        f"SELECT count(*) FILTER (WHERE {ck.ACTIVE}) AS active_mis, "
        "(SELECT count(*) FROM mi_approval WHERE status='pending') AS pending_approvals FROM mi_incident")
    return r


@app.get("/api/dashboard")
async def api_dashboard(request: Request) -> dict:
    u = need_user(request)
    shared = await ck.dashboard()
    mine = await asyncio.to_thread(ck.my_cards, u["name"])
    return {**shared, "mine": mine["cards"], "mine_count": mine["count"]}


@app.get("/api/agents")
async def api_agents(request: Request) -> dict:
    need_user(request)
    return await ck.agents()


def post_rights(u: dict, inc: dict | None) -> dict:
    """Who may write in an MI's war room: any role with 'warroom_post', or the MI's owner. The answer comes from the
    server with the reason, so the page never guesses from stale permissions."""
    role_ok = access.can(u["role"], "warroom_post")
    owner = bool(inc and inc.get("owner") == u["name"])
    closed = bool(inc and inc.get("stage") in ("RESOLVED", "REJECTED"))
    can = (role_ok or owner) and not closed
    reason = "" if can else ("the war room is closed (MI resolved)" if closed else
                             f"your role ({u.get('role_label', u['role'])}) can't post; an admin can change it in Admin → Users")
    return {"login": u["name"], "role": u["role"], "role_label": u.get("role_label", u["role"]),
            "admin": access.is_admin(u), "owner": owner, "can_post": can, "reason": reason}


@app.get("/api/mi/{number}")
async def api_workspace(number: str, request: Request) -> dict:
    u = need_user(request)
    w = await ck.workspace(number)
    if not w:
        raise HTTPException(404, "incident not found")
    w["you"] = post_rights(u, w.get("incident"))
    from mi.agents import actions
    w["suggestions"] = await asyncio.to_thread(actions.open_for, number)
    from mi import remediation as _rem
    w["awx_jobs"] = await asyncio.to_thread(_rem.jobs_summary, number)
    from mi import change_links
    w["linked_changes"] = await asyncio.to_thread(change_links.linked, number)
    from mi import ownership
    w["owner_requests"] = await asyncio.to_thread(ownership.open_for, number)
    return w


@app.post("/api/suggestions/{sid}")
async def decide_suggestion(sid: int, request: Request, body: dict = Body(...)) -> dict:
    """The MI owner (or a MIM manager) accepts or dismisses a War-room Action agent proposal."""
    u = need_user(request)
    not_while_impersonating(u, "approve")
    from mi.agents import actions
    row = await asyncio.to_thread(db.q1, "SELECT s.*, i.owner FROM mi_suggestion s JOIN mi_incident i ON i.number=s.incident "
                                  "WHERE s.id=%s", (sid,))
    if not row:
        raise HTTPException(404, "no such proposal")
    if not (access.can(u["role"], "resolve") or row["owner"] == u["name"] or access.is_admin(u)):
        raise HTTPException(403, "the MI owner or a MIM manager decides")
    try:
        r = await asyncio.to_thread(actions.decide, sid, body.get("decision", "accept"), u["name"], body)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    await asyncio.to_thread(auto_own, row["incident"], u, "acted on a war-room proposal")
    return r


@app.get("/api/history")
def api_history(request: Request, q: str = "") -> list[dict]:
    need_user(request)
    return ck.history(q)


@app.get("/api/reports/{number}")
def api_report(number: str, request: Request) -> dict:
    need_user(request)
    row = db.q1("SELECT body FROM mi_report WHERE incident=%s", (number,))
    if not row:
        raise HTTPException(404, "no report yet")
    return row["body"]


# ------------------------------------------------------------------ share the RCA report by e-mail
def _report_mail(number: str, body: dict, sender: str, note: str) -> tuple[str, str, str]:
    """Subject, HTML body and text body: a short summary in the mail; the full report attached and linked."""
    from mi import runtime
    from mi.api.report_html import _e
    rc, m = body.get("root_cause") or {}, body.get("metrics") or {}
    link = settings.public_base_url.rstrip("/") + f"/reports/{number}"
    services = ", ".join(s for s in body.get("services", []) if s) or ""
    cause = rc.get("statement") or rc.get("text") or body.get("narrative", "")
    actions = body.get("preventive_actions", [])[:5]
    subject = runtime.brand(f"RCA report {number}" + (f" · {services}" if services else ""))
    html = f"""<div style="font:14px/1.5 Segoe UI,Arial,sans-serif;color:#0f172a;max-width:680px">
<p>{_e(sender)} shared the root-cause analysis for major incident <b>{_e(number)}</b>.</p>
{f'<p style="background:#f1f5f9;border-left:3px solid #0e7490;padding:8px 12px">{_e(note)}</p>' if note else ''}
<table style="border-collapse:collapse;font-size:13px">
<tr><td style="padding:4px 12px 4px 0;color:#475569">Services</td><td>{_e(services)}</td></tr>
<tr><td style="padding:4px 12px 4px 0;color:#475569">Duration</td><td>{_e(m.get('total_duration_min', '—'))} min</td></tr>
<tr><td style="padding:4px 12px 4px 0;color:#475569;vertical-align:top">Root cause</td><td>{_e(cause)}</td></tr></table>
{('<p style="margin:14px 0 4px"><b>Preventive actions</b></p><ul>' + ''.join(f"<li>{_e(a.get('action'))} — {_e(a.get('owner'))}</li>" for a in actions) + '</ul>') if actions else ''}
<p><a href="{_e(link)}" style="display:inline-block;background:#0e7490;color:#fff;padding:8px 14px;border-radius:6px;text-decoration:none">Open the full report</a></p>
<p style="color:#64748b;font-size:12px">The full report is attached (HTML; open in a browser and print to PDF). Sent from the MI Cockpit.</p></div>"""
    text = (f"{sender} shared the root-cause analysis for major incident {number}.\n\n" + (f"{note}\n\n" if note else "")
            + f"Services: {services}\nDuration: {m.get('total_duration_min', '—')} min\nRoot cause: {cause}\n\n"
            + "".join(f"- {a.get('action')} ({a.get('owner')})\n" for a in actions) + f"\nFull report: {link}\n")
    return runtime.brand(subject), runtime.brand(html), runtime.brand(text)


@app.post("/api/mi/{number}/report/upload")
async def upload_report(number: str, request: Request) -> dict:
    """Send the RCA to the MI's ServiceNow problem record again (after edits, or if the upload failed)."""
    u = need_user(request)
    if not (access.can(u["role"], "resolve") or access.is_admin(u)):
        raise HTTPException(403, "MIM managers and admins can upload the RCA")
    from mi.workflows import activities
    try:
        return await asyncio.to_thread(activities.upload_rca, number, None, u["name"])
    except Exception as exc:
        raise HTTPException(502, f"ServiceNow: {exc}") from exc


# ------------------------------------------------------------------ impersonation (act as another user)
@app.get("/api/impersonate")
async def imp_info(request: Request) -> dict:
    u = need_user(request)
    from mi import impersonation as imp
    c = imp.cfg()
    return {"enabled": c["enabled"], "allowed": imp.may_impersonate(u), "consent": c["consent"], "minutes": c["minutes"],
            "decisions": c["decisions"], "targets": await asyncio.to_thread(imp.targets, u) if imp.may_impersonate(u) else [],
            "active": u.get("impersonator") and {k: v for k, v in u["impersonator"].items() if k != "original"},
            "inbox": await asyncio.to_thread(imp.inbox, u["name"]) if not u.get("impersonator") else []}


@app.post("/api/impersonate/request")
async def imp_request(request: Request, body: dict = Body(...)) -> dict:
    u = need_user(request)
    from mi import impersonation as imp
    try:
        return await asyncio.to_thread(imp.request, u, body.get("target", ""), body.get("reason", ""),
                                       request.client.host if request.client else "", request.headers.get("user-agent", ""))
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/impersonate/request/{rid}")
async def imp_request_status(rid: int, request: Request) -> dict:
    u = need_user(request)
    from mi import impersonation as imp
    return await asyncio.to_thread(imp.status, u, rid)


@app.post("/api/impersonate/consent/{rid}")
async def imp_consent(rid: int, request: Request, body: dict = Body(...)) -> dict:
    u = need_user(request)
    from mi import impersonation as imp
    try:
        return await asyncio.to_thread(imp.decide, u["name"], rid, bool(body.get("allow")))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/impersonate/start/{rid}")
async def imp_start(rid: int, request: Request) -> dict:
    u = need_user(request)
    from mi import impersonation as imp
    try:
        ident, row = await asyncio.to_thread(imp.start, u, rid)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    request.session["user"] = ident
    return {"ok": True, "as": ident["display"], "until": ident["impersonator"]["ends_at"]}


@app.post("/api/impersonate/stop")
async def imp_stop(request: Request) -> dict:
    u = need_user(request)
    from mi import impersonation as imp
    orig = await asyncio.to_thread(imp.stop, u, "stopped")
    if orig:
        request.session["user"] = orig
    return {"ok": True}


@app.put("/api/me/impersonation-consent")
async def imp_preconsent(request: Request, body: dict = Body(...)) -> dict:
    """A person allows admins to act as them without asking each time (revocable)."""
    u = need_user(request)
    if u.get("impersonator"):
        raise HTTPException(403, "not while impersonated")
    allow = bool(body.get("allow"))
    await asyncio.to_thread(db.q, "UPDATE mi_user SET allow_impersonation=%s WHERE login=%s RETURNING 1", (allow, u["name"]))
    from mi import runtime
    runtime.audit(u["name"], "impersonation", u["name"], "pre-consent " + ("given" if allow else "withdrawn"))
    return {"ok": True, "allow": allow}


@app.get("/api/admin/impersonation-log")
async def imp_log(request: Request) -> list[dict]:
    u = need_user(request)
    if not access.is_admin(u):
        raise HTTPException(403, "admins only")
    from mi import impersonation as imp
    return await asyncio.to_thread(imp.log)


@app.get("/api/mail/recipients")
async def mail_recipients(request: Request) -> dict:
    """People registered on the platform (with an e-mail) and the domains anyone may send to."""
    need_user(request)
    from mi import mailer
    rows = await asyncio.to_thread(db.q, "SELECT login, name, team, upn FROM mi_user WHERE enabled AND upn LIKE '%%@%%' ORDER BY name")
    return {"people": rows, "domains": await asyncio.to_thread(mailer.allowed_domains), "mode": settings.email_mode}


@app.get("/api/mi/{number}/emails")
async def mi_emails(number: str, request: Request) -> list[dict]:
    need_user(request)
    from mi import mailer
    return await asyncio.to_thread(mailer.history, number)


@app.post("/api/mi/{number}/report/share")
async def share_report(number: str, request: Request, body: dict = Body(...)) -> dict:
    """E-mail the RCA report to people in the allowed domains only (checked here, whoever asks)."""
    u = need_user(request)
    if u.get("impersonator"):
        raise HTTPException(403, "Not while impersonating: e-mail goes out in a person's name")
    from mi import mailer, runtime
    from mi.api.report_html import render
    row = await asyncio.to_thread(db.q1, "SELECT body FROM mi_report WHERE incident=%s", (number,))
    if not row:
        raise HTTPException(404, "There is no RCA report for this MI yet")
    to = body.get("to") or []
    if isinstance(to, str):
        to = [x for x in re.split(r"[,;\s]+", to) if x]
    note = str(body.get("message") or "")[:2000]
    name = u.get("display", u["name"])
    subject, html, text = _report_mail(number, row["body"], name, note)
    full = runtime.brand(render(row["body"])).encode()
    try:
        r = await asyncio.to_thread(mailer.send, kind="rca_report", incident=number, sender_login=u["name"], sender_name=name,
                                    sender_upn=u.get("upn"), to=to, subject=subject, html=html, text=text,
                                    attachments=[(f"RCA-{number}.html", "text/html", full)])
    except mailer.MailError as exc:
        msg = str(exc)
        if "Mail.Send" in msg or "403" in msg:
            msg += " — connect Microsoft 365 again from your profile menu to allow sending mail."
        raise HTTPException(400, msg) from exc
    events.emit(number, name, "report_shared", f"RCA report e-mailed by {name} to {', '.join(r['to'])}", actor_type="human")
    runtime.audit(u["name"], "email", number, f"RCA report to {', '.join(r['to'])} via {r['via']}")
    return r


# ------------------------------------------------------------------ war room
def _display(u: dict) -> tuple[str, str]:
    """Signed-in identity → war-room name/team (config/access.yaml, for local and Entra sign-ins alike)."""
    return u.get("display") or u["name"], u.get("team") or u.get("role_label") or ""


@app.post("/api/mi/{number}/warroom")
def warroom_post(number: str, request: Request, body: dict = Body(...)) -> dict:
    u = need_user(request)
    r = post_rights(u, db.q1("SELECT owner, stage FROM mi_incident WHERE number=%s", (number,)))
    if not r["can_post"]:
        raise HTTPException(403, f"You can't post in this war room: {r['reason']}")
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "empty message")
    if not warroom.is_open(number):
        raise HTTPException(409, "the war room opens when the Major Incident is declared")
    name, team = _display(u)
    return warroom.post(number, name, "cockpit", text[:2000], team)


@app.get("/api/mi/{number}/warroom/messages")
async def warroom_earlier(number: str, request: Request, before: int = 0, limit: int = 100) -> dict:
    """Older war-room messages, a page at a time (the MI page loads only the latest 150)."""
    need_user(request)
    rows = await asyncio.to_thread(warroom.latest, number, max(10, min(limit, 300)), before or None)
    return {"messages": rows, "more": bool(rows) and len(rows) >= max(10, min(limit, 300))}


@app.post("/api/mi/{number}/warroom/join")
def warroom_join(number: str, request: Request) -> dict:
    u = need_user(request)
    if not post_rights(u, db.q1("SELECT owner, stage FROM mi_incident WHERE number=%s", (number,)))["can_post"]:
        raise HTTPException(403, "your role can't join the war room")
    if not warroom.is_open(number):
        raise HTTPException(409, "the war room opens when the Major Incident is declared")
    name, team = _display(u)
    warroom.join(number, name, team)
    return {"ok": True, "name": name}


def auto_own(number: str, u: dict, why: str) -> None:
    """An MI that nobody owns is given to the person acting on it (declaring, marking resolved), so it is never
    closed without an owner. An existing owner is never replaced."""
    from mi import ownership
    try:
        ownership.change(number, u["name"], "auto", u, why, only_if_unowned=True)
    except ownership.OwnershipError as exc:
        log.info("auto-own %s: %s", number, exc)


async def _wf_running(number: str) -> bool:
    try:
        d = await (await temporal()).get_workflow_handle(f"mi-{number}").describe()
        return bool(d.status and d.status.name == "RUNNING")
    except Exception:
        return False


async def _resolve_directly(number: str, note: str, by: str, reason: str = "MI workflow was not running") -> None:
    """Resolve here, the same way the workflow would (ServiceNow, stage, RCA): the workflow is not running."""
    from mi.workflows import activities
    row = await asyncio.to_thread(db.q1, "SELECT root_cause FROM mi_incident WHERE number=%s", (number,))
    cause = note or (row or {}).get("root_cause") or "service restored"
    events.emit(number, by, "manual_resolution", f"Marked resolved by {by}: {note or 'service restored'} "
                f"({reason}; resolved directly)", actor_type="human")
    try:
        await asyncio.to_thread(activities.resolve, number, cause)
    except Exception as exc:
        events.emit(number, "mi-commander", "resolve_failed", f"Could not resolve in ServiceNow: {exc}", actor_type="system")
        raise HTTPException(502, f"Could not resolve in ServiceNow: {exc}") from exc
    try:
        await asyncio.to_thread(activities.rca_report, number)
    except Exception as exc:
        log.warning("RCA after direct resolve failed for %s: %s", number, exc)


@app.post("/api/mi/{number}/resolve")
async def manual_resolve(number: str, request: Request, body: dict = Body(default={})) -> dict:
    """A MIM manager confirms the service is restored. While the workflow waits for people, it is signalled; while
    agents are still working (approvals, verification, monitoring) the MIM manager's word wins: the workflow is
    stopped, pending approvals are withdrawn, and the MI is resolved here the same way (ServiceNow, RCA, comms)."""
    u = need_user(request)
    inc_owner = (await asyncio.to_thread(db.q1, "SELECT owner FROM mi_incident WHERE number=%s", (number,)) or {}).get("owner")
    if not (access.can(u["role"], "resolve") or inc_owner == u["name"] or access.is_admin(u)):
        raise HTTPException(403, f"{u.get('role_label', u['role'])} cannot resolve: the MI owner or a MIM manager marks it resolved")
    not_while_impersonating(u, "resolve")
    note, by = (body.get("note") or "")[:500], f"{u['name']} ({u['auth']})"
    await asyncio.to_thread(auto_own, number, u, "marked it resolved")
    if await _wf_running(number):
        h = (await temporal()).get_workflow_handle(f"mi-{number}")
        waiting = False
        try:
            st = await asyncio.wait_for(h.query("state"), 5)
            waiting = bool(st.get("accepts_resolve", st.get("waiting_for_manual_resolution")))
        except Exception:
            pass
        if waiting:
            await h.signal("command", {"command": "resolve", "note": note, "by": by})
            return {"ok": True, "via": "workflow"}
        await h.terminate(f"Resolved by {u['name']} while agents were still working")
        n = await asyncio.to_thread(db.q, "UPDATE mi_approval SET status='cancelled', decided_by=%s, decided_at=now() "
                                    "WHERE incident=%s AND status='pending' RETURNING id", (u["name"], number))
        events.emit(number, u["name"], "override", f"{u['name']} marked the MI resolved while agents were still working; "
                    f"agents stopped{f', {len(n)} pending approval(s) withdrawn' if n else ''}", actor_type="human")
        await _resolve_directly(number, note, u["name"], reason="resolved while agents were working")
        return {"ok": True, "via": "direct (agents stopped)"}
    await _resolve_directly(number, note, u["name"])
    return {"ok": True, "via": "direct"}


@app.post("/api/mi/{number}/retry-resolve")
async def retry_resolve(number: str, request: Request) -> dict:
    u = need(request, "resolve")
    await asyncio.to_thread(auto_own, number, u, "resolved it")
    if await _wf_running(number):
        await (await temporal()).get_workflow_handle(f"mi-{number}").signal("command", {"command": "retry_resolve"})
        events.emit(number, u["name"], "override", f"Retry resolve requested by {u['name']}", actor_type="human")
        return {"ok": True, "via": "workflow"}
    await _resolve_directly(number, "", u["name"])
    return {"ok": True, "via": "direct"}


@app.post("/api/mi/{number}/workflow/resume")
async def resume_workflow(number: str, request: Request) -> dict:
    """Restart a failed or timed-out MI workflow from just before the step that failed (Temporal reset): everything
    already done (declaration, approvals, war room, findings) is kept and the failed step runs again."""
    u = need_user(request)
    if not (access.can(u["role"], "declare") or access.is_admin(u)):
        raise HTTPException(403, "MIM managers and admins can resume an MI workflow")
    import uuid

    from temporalio.api.common.v1 import WorkflowExecution
    from temporalio.api.enums.v1 import EventType
    from temporalio.api.workflowservice.v1 import ResetWorkflowExecutionRequest
    client = await temporal()
    h = client.get_workflow_handle(f"mi-{number}")
    try:
        d = await h.describe()
    except Exception as exc:
        raise HTTPException(404, f"No workflow for {number}") from exc
    status = d.status.name if d.status else ""
    if status in ("RUNNING", "COMPLETED"):
        return {"ok": True, "status": status, "note": "the workflow is not stopped"}
    hist = await h.fetch_history()
    by_id = {e.event_id: e for e in hist.events}
    point = None
    for e in reversed(hist.events):        # the workflow task that scheduled the failed step
        if e.event_type in (EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED, EventType.EVENT_TYPE_ACTIVITY_TASK_TIMED_OUT):
            a = (e.activity_task_failed_event_attributes if e.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED
                 else e.activity_task_timed_out_event_attributes)
            sch = by_id.get(a.scheduled_event_id)
            if sch:
                point = sch.activity_task_scheduled_event_attributes.workflow_task_completed_event_id
            break
    if not point:                          # no failed step (terminated, cancelled): resume from the last task
        point = next((e.event_id for e in reversed(hist.events)
                      if e.event_type == EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED), None)
    if not point:
        raise HTTPException(409, "Nothing to resume from; use Mark resolved")
    r = await client.workflow_service.reset_workflow_execution(ResetWorkflowExecutionRequest(
        namespace=settings.temporal_namespace, workflow_execution=WorkflowExecution(workflow_id=f"mi-{number}", run_id=d.run_id),
        reason=f"Resumed from the MI Cockpit by {u['name']}", workflow_task_finish_event_id=point,
        request_id=str(uuid.uuid4()), identity=f"mi-cockpit:{u['name']}"))
    await asyncio.to_thread(auto_own, number, u, "resumed its workflow")
    events.emit(number, u["name"], "override", f"MI workflow resumed by {u['name']} (was {status.lower()}); "
                "the failed step runs again", actor_type="human")
    return {"ok": True, "status": "RUNNING", "run_id": r.run_id}


# ------------------------------------------------------------------ comms (war-room + exec updates) and context
def _comms_rights(u: dict, number: str) -> tuple[bool, bool]:
    """(may approve/edit a draft, may push a new update). The MI owner approves; with no owner, a MIM manager may
    (and becomes the owner). Admins always may."""
    row = db.q1("SELECT owner FROM mi_incident WHERE number=%s", (number,)) or {}
    lead = access.can(u["role"], "declare") or access.is_admin(u)
    owner = row.get("owner")
    approve = access.is_admin(u) or owner == u["name"] or (not owner and lead)
    return approve, approve or lead


@app.get("/api/mi/{number}/comms")
def comms_list(number: str, request: Request) -> dict:
    u = need_user(request)
    from mi.agents import comms
    d = comms.listing(number)
    d["can_approve"], d["can_push"] = _comms_rights(u, number)
    return d


@app.post("/api/mi/{number}/comms/new")
async def comms_new(number: str, request: Request) -> dict:
    u = need_user(request)
    if not _comms_rights(u, number)[1]:
        raise HTTPException(403, "only the MI owner or a MIM manager can push an update")
    from mi.agents import comms
    row = await asyncio.to_thread(comms.draft, number, "manual", f"requested by {u.get('display', u['name'])}", None,
                                  u["name"])
    return row


def _comm_row(cid: int) -> dict:
    row = db.q1("SELECT * FROM mi_comms WHERE id=%s", (cid,))
    if not row:
        raise HTTPException(404, "no such update")
    return row


@app.post("/api/comms/{cid}/post")
async def comms_post(cid: int, request: Request, body: dict = Body(default={})) -> dict:
    u = need_user(request)
    not_while_impersonating(u, "comms_post")
    row = _comm_row(cid)
    if not _comms_rights(u, row["incident"])[0]:
        raise HTTPException(403, "the MI owner approves updates (take ownership first)")
    from mi.agents import comms
    await asyncio.to_thread(auto_own, row["incident"], u, "approved an update")
    ch = tuple(c for c in (body.get("channels") or ["warroom", "exec"]) if c in ("warroom", "exec"))
    try:
        return await asyncio.to_thread(comms.post, cid, u.get("display", u["name"]), body.get("warroom_text"),
                                       body.get("exec_text"), ch or ("warroom", "exec"))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/comms/{cid}/save")
def comms_save(cid: int, request: Request, body: dict = Body(...)) -> dict:
    u = need_user(request)
    row = _comm_row(cid)
    if not _comms_rights(u, row["incident"])[0]:
        raise HTTPException(403, "the MI owner edits updates")
    r = db.q1("UPDATE mi_comms SET warroom_text=%s, exec_text=%s, edited=true WHERE id=%s AND status='pending' RETURNING *",
              (str(body.get("warroom_text", row["warroom_text"]))[:6000], str(body.get("exec_text", row["exec_text"]))[:4000], cid))
    if not r:
        raise HTTPException(409, "this update is no longer pending")
    return r


@app.post("/api/comms/{cid}/regenerate")
async def comms_regen(cid: int, request: Request) -> dict:
    u = need_user(request)
    row = _comm_row(cid)
    if not _comms_rights(u, row["incident"])[1]:
        raise HTTPException(403, "only the MI owner or a MIM manager")
    from mi.agents import comms
    r = await asyncio.to_thread(comms.regenerate, cid)
    if not r:
        raise HTTPException(409, "this update is no longer pending")
    return r


@app.post("/api/comms/{cid}/discard")
def comms_discard(cid: int, request: Request) -> dict:
    u = need_user(request)
    row = _comm_row(cid)
    if not _comms_rights(u, row["incident"])[0]:
        raise HTTPException(403, "the MI owner decides on updates")
    from mi.agents import comms
    comms.discard(cid, u.get("display", u["name"]))
    return {"ok": True}


# ---------------------------------------------------------------- AI usage (tokens, requests)
def _llm_status() -> dict:
    from mi import runtime
    return {"mode": runtime.get("llm_mode"), "url_set": bool(runtime.get("litellm_url")),
            "emulator": "mock-litellm" in str(runtime.get("litellm_url") or "") or ":8800" in str(runtime.get("litellm_url") or "")}


@app.get("/api/mi/{number}/ai-usage")
async def ai_usage_mi(number: str, request: Request) -> dict:
    """The AI used by this MI's agents: anyone who can open the MI can see it."""
    need_user(request)
    from mi import usage
    return {**await asyncio.to_thread(usage.for_incident, number), "llm": _llm_status()}


@app.get("/api/me/ai-usage")
async def ai_usage_me(request: Request, days: int = 90) -> dict:
    """The AI used on the MIs I handled — and nothing else."""
    u = need_user(request)
    from mi import usage
    return {**await asyncio.to_thread(usage.for_user, u["name"], u.get("display", u["name"]), max(1, min(days, 365))),
            "llm": _llm_status()}


@app.get("/api/admin/ai-usage")
async def ai_usage_admin(request: Request, days: int = 30, incident: str = "", agent: str = "", model: str = "") -> dict:
    u = need_user(request)
    if not access.is_admin(u):
        raise HTTPException(403, "admins only")
    from mi import usage
    return {**await asyncio.to_thread(usage.overall, max(1, min(days, 365)), incident.strip(), agent.strip(), model.strip()),
            "llm": _llm_status()}


@app.get("/api/mi/{number}/context")
def context_get(number: str, request: Request) -> dict:
    need_user(request)
    from mi.agents import context as ctx
    return ctx.get(number) or {}


@app.post("/api/mi/{number}/context/refresh")
async def context_refresh(number: str, request: Request) -> dict:
    need(request, "warroom_post")
    from mi.agents import context as ctx
    return await asyncio.to_thread(ctx.build, number)


# ------------------------------------------------------------------ ownership + incident views
@app.post("/api/mi/{number}/owner")
def set_owner(number: str, request: Request, body: dict = Body(...)) -> dict:
    """take: an unowned MI · release: nobody · assign: a MIM manager gives it to someone (a reason when it replaces an
    owner). Someone else's MI: ask for it (/owner/request), or its owner hands it over (/owner/handover)."""
    from mi import ownership
    u = need_user(request)
    not_while_impersonating(u, "approve")
    action = body.get("action")
    row = db.q1("SELECT owner, owner_name FROM mi_incident WHERE number=%s", (number,))
    if not row:
        raise HTTPException(404, "no such incident")
    lead = access.can(u["role"], "declare") or access.is_admin(u)
    reason = str(body.get("reason") or "").strip()
    try:
        if action == "take":
            if not (access.can(u["role"], "warroom_post") or lead):
                raise HTTPException(403, "your role can't own incidents")
            if row["owner"] and row["owner"] != u["name"]:
                raise HTTPException(409, f"{row['owner_name'] or row['owner']} owns this MI: ask them for it, or they hand it over")
            out = ownership.change(number, u["name"], "take", u, reason)
        elif action == "release":
            if row["owner"] != u["name"] and not lead:
                raise HTTPException(403, "only the owner or a MIM manager can release it")
            if row["owner"] and row["owner"] != u["name"] and not reason:
                raise HTTPException(400, "a reason is required to release someone else's MI")
            out = ownership.change(number, None, "release", u, reason)
        elif action == "assign":
            if not lead:
                raise HTTPException(403, "only MIM managers and admins can assign incidents")
            if row["owner"] and row["owner"] not in (u["name"], body.get("login")) and not reason:
                raise HTTPException(400, f"{row['owner_name'] or row['owner']} owns this MI: give a reason to reassign it")
            out = ownership.change(number, str(body.get("login") or ""), "assign", u, reason)
        else:
            raise HTTPException(400, "action must be take, release or assign")
    except ownership.OwnershipError as exc:
        raise HTTPException(exc.code, str(exc)) from exc
    return {"ok": True, "owner": out["owner"], "owner_name": out["owner_name"]}


def _own(fn, *a):
    from mi import ownership
    try:
        return fn(*a)
    except ownership.OwnershipError as exc:
        raise HTTPException(exc.code, str(exc)) from exc


@app.post("/api/mi/{number}/owner/handover")
def owner_handover(number: str, request: Request, body: dict = Body(...)) -> dict:
    """The owner delegates the MI to someone (immediately; they are told). Logged with the note."""
    from mi import ownership
    u = need_user(request)
    not_while_impersonating(u, "approve")
    return _own(ownership.handover, number, u, str(body.get("to") or ""), str(body.get("note") or ""))


@app.post("/api/mi/{number}/owner/request")
def owner_request(number: str, request: Request, body: dict = Body(...)) -> dict:
    from mi import ownership
    u = need_user(request)
    not_while_impersonating(u, "approve")
    return _own(ownership.request, number, u, str(body.get("note") or ""))


@app.post("/api/owner-requests/{rid}")
def owner_request_decide(rid: int, request: Request, body: dict = Body(...)) -> dict:
    """{decision: approve | decline (the owner) | cancel (the one who asked), answer}"""
    from mi import ownership
    u = need_user(request)
    not_while_impersonating(u, "approve")
    return _own(ownership.decide, rid, u, str(body.get("decision") or ""), str(body.get("answer") or ""))


@app.post("/api/mi/{number}/owner/takeover")
def owner_takeover(number: str, request: Request, body: dict = Body(...)) -> dict:
    from mi import ownership
    u = need_user(request)
    not_while_impersonating(u, "approve")
    return _own(ownership.takeover, number, u, str(body.get("reason") or ""))


@app.get("/api/owner-requests")
def owner_inbox(request: Request) -> dict:
    from mi import ownership
    return ownership.inbox(need_user(request)["name"])


@app.get("/api/mi/{number}/owner/history")
def owner_history(number: str, request: Request) -> list[dict]:
    from mi import ownership
    need_user(request)
    return ownership.history(number)


@app.get("/api/admin/ownership-log")
def owner_log(request: Request) -> list[dict]:
    from mi import ownership
    u = need_user(request)
    if not access.is_admin(u):
        raise HTTPException(403, "admins only")
    return ownership.history(None)


@app.get("/api/mi/{number}/mentions")
def mentionable(number: str, request: Request) -> list[dict]:
    """Who can be @mentioned in this MI's war room and updates: people in the war room first, then everyone with a
    Cockpit login, then the MI agent. Handle = the Cockpit login (roster people without a login get name.surname)."""
    import re as _re
    need_user(request)
    room = {r["name"]: r for r in db.q("SELECT name, team, status FROM mi_warroom_member WHERE incident=%s", (number,))}
    out, seen = [], set()
    for r in db.q("SELECT login, name, role, team FROM mi_user WHERE enabled ORDER BY name"):
        m = room.get(r["name"])
        out.append({"handle": r["login"], "name": r["name"] or r["login"], "team": r["team"] or (m or {}).get("team", ""),
                    "role": access.roles().get(r["role"], {}).get("label", r["role"]), "in_room": bool(m),
                    "joined": (m or {}).get("status") == "joined", "login": True})
        seen.add(r["name"])
    for name, m in room.items():
        if name not in seen:
            out.append({"handle": _re.sub(r"[^a-z0-9.]+", "", name.lower().replace(" ", ".")), "name": name, "team": m["team"] or "",
                        "role": "war room (no Cockpit login)", "in_room": True, "joined": m["status"] == "joined", "login": False})
    out.sort(key=lambda x: (not x["in_room"], not x["joined"], x["name"].lower()))
    return [{"handle": "mi", "name": "MI agent", "team": "", "role": "ask: status · cause · approvals · next · summary",
             "in_room": True, "joined": True, "login": False, "agent": True}] + out


@app.get("/api/me/mentions")
def my_mentions(request: Request, after: int = 0) -> dict:
    """War-room messages that @mention me (newest first). after=0 returns only the newest id, as a starting point."""
    u = need_user(request)
    pat = r"(^|[^A-Za-z0-9._-])@" + __import__("re").escape(u["name"]) + r"($|[^A-Za-z0-9._-])"
    if not after:
        r = db.q1("SELECT coalesce(max(id),0) AS id FROM mi_warroom_msg")
        return {"last": r["id"], "items": []}
    rows = db.q("SELECT id, incident, author, text, ts FROM mi_warroom_msg WHERE id > %s AND text ~ %s AND author <> %s "
                "AND ts > now() - interval '1 day' ORDER BY id DESC LIMIT 20", (after, pat, u.get("display", u["name"])))
    last = max([after] + [r["id"] for r in rows])
    return {"last": last, "items": [{**r, "ts": r["ts"].isoformat()} for r in rows]}


@app.get("/api/people")
def people(request: Request) -> list[dict]:
    """Who an MI can be assigned to (enabled people whose role can post in war rooms)."""
    need_user(request)
    rows = db.q("SELECT login, name, role, team FROM mi_user WHERE enabled ORDER BY name")
    return [r for r in rows if access.can(r["role"], "warroom_post")]


VIEWS_SQL = {
    "all": "mode='mi' AND NOT historical AND stage NOT IN ('RESOLVED','REJECTED')",
    # Mine = what I own, plus an unowned MI I acted on as a person (resolved, approved, pushed an update…) from any
    # channel, so nothing I handled is lost; resolved ones stay listed for 30 days.
    "mine": "mode='mi' AND NOT historical AND (owner=%(me)s OR (owner IS NULL AND EXISTS (SELECT 1 FROM mi_event e "
            "WHERE e.incident=mi_incident.number AND e.actor_type='human' AND e.actor IN (%(me)s, %(disp)s)))) "
            "AND (stage NOT IN ('RESOLVED','REJECTED') OR coalesce(resolved_at, created_at) > now() - interval '30 days')",
    "unassigned": "mode='mi' AND NOT historical AND stage NOT IN ('RESOLVED','REJECTED') AND owner IS NULL",
    "decision": "mode='mi' AND NOT historical AND number IN (SELECT incident FROM mi_approval WHERE status='pending')",
    "watch": "mode='watch' AND NOT historical AND stage NOT IN ('RESOLVED','REJECTED')",
    "children": "mode='child' AND NOT historical AND stage<>'RESOLVED'",
    "resolved": "mode='mi' AND stage IN ('RESOLVED','REJECTED') AND resolved_at > now() - interval '30 days'",
}


SORTS = {"opened": "created_at", "priority": "priority", "owner": "coalesce(owner_name,'~')",
         "stage": "array_position(ARRAY['DETECTED','QUALIFYING','DECLARED','INVESTIGATING','MITIGATING','MONITORING','RESOLVED','REJECTED','WATCH'], stage)",
         "resolved": "resolved_at", "number": "number"}


@app.get("/api/mis")
async def mi_list(request: Request, view: str = "all", q: str = "", stage: str = "", priority: int = 0,
                  page: int = 1, size: int = 50, sort: str = "opened", dir: str = "desc") -> dict:
    """Paged, searchable MI list for the Incidents page, plus the count of every view (one query each)."""
    u = need_user(request)
    view = view if view in VIEWS_SQL else "all"
    size = max(10, min(size, 100))
    params: dict = {"me": u["name"], "disp": u.get("display", u["name"]), "q": f"%{q.strip()}%", "stage": stage, "prio": priority,
                    "lim": size, "off": (max(page, 1) - 1) * size}
    extra = ""
    if q.strip():
        extra += (" AND (number ILIKE %(q)s OR title ILIKE %(q)s OR coalesce(service,'') ILIKE %(q)s OR coalesce(ci,'') ILIKE %(q)s "
                  "OR coalesce(owner_name,'') ILIKE %(q)s OR impacted_services::text ILIKE %(q)s)")
    if stage:
        extra += " AND stage=%(stage)s"
    if priority:
        extra += " AND priority=%(prio)s"

    def run():
        counts = db.q1("SELECT " + ", ".join(f"count(*) FILTER (WHERE {w}) AS {k}" for k, w in VIEWS_SQL.items())
                       + " FROM mi_incident", params)
        total = db.q1(f"SELECT count(*) AS n FROM mi_incident WHERE {VIEWS_SQL[view]}{extra}", params)["n"]
        col = SORTS.get(sort, "created_at")
        d = "ASC" if dir == "asc" else "DESC"
        order = f"{col} {d} NULLS LAST, created_at DESC"
        rows = db.q(f"SELECT * FROM mi_incident WHERE {VIEWS_SQL[view]}{extra} ORDER BY {order} LIMIT %(lim)s OFFSET %(off)s", params)
        cards = ck.cards_for(rows) if view in ("all", "mine", "unassigned", "decision", "resolved") else [
            {k: r.get(k) for k in ("number", "title", "priority", "stage", "service", "parent", "created_at", "owner", "owner_name")}
            for r in rows]
        return {"view": view, "counts": counts, "total": total, "page": max(page, 1), "size": size, "rows": cards,
                "sort": sort if sort in SORTS else "opened", "dir": "asc" if dir == "asc" else "desc"}
    return await asyncio.to_thread(run)


# ------------------------------------------------------------------ approvals
@app.get("/api/approvals")
def approvals(request: Request, status: str = "pending", limit: int = 500, mine: bool = False) -> list[dict]:
    """Pending: oldest first. Decided: newest first. Bounded either way, so years of history never load at once."""
    u = need_user(request)
    order = "created_at" if status == "pending" else "decided_at DESC NULLS LAST"
    rows = db.q(f"SELECT * FROM mi_approval WHERE status=%s ORDER BY {order} LIMIT %s", (status, max(1, min(limit, 1000))))
    out = [annotate(a, u["role"]) for a in rows]
    return [a for a in out if a["can_decide"]] if mine else out


def annotate(a: dict, role: str) -> dict:
    ok, why = access.can_decide(role, a)
    return {**a, "domain": access.domain_of(a), "can_decide": ok, "why_not": why, "who_can": access.who_can_decide(a)}


async def _decide(approval_id: str, decision: str, by: str, role: str, reason: str = "") -> dict:
    row = db.q1("SELECT * FROM mi_approval WHERE id=%s", (approval_id,))
    if not row:
        raise HTTPException(404, "approval not found")
    if row["status"] != "pending":
        return {"ok": False, "status": row["status"], "decided_by": row["decided_by"]}
    ok, why = access.can_decide(role, row)
    if not ok:
        raise HTTPException(403, f"{why}. Who can: {', '.join(access.who_can_decide(row))}")
    await (await temporal()).get_workflow_handle(row["workflow_id"]).signal(
        "decide", {"decision": decision, "by": by, "reason": reason})
    return {"ok": True}


async def decide_as(u: dict, approval_id: str, decision: str, reason: str = "") -> dict:
    """A person's decision on an approval: the Approve button, Teams and the Commander conversation (AG-UI) all
    come here, so tiers, roles, impersonation and ownership follow the same rules."""
    if decision not in ("approve", "reject"):
        raise HTTPException(400, "decision must be approve or reject")
    not_while_impersonating(u, decision)
    r = await _decide(approval_id, decision, f"{u.get('display', u['name'])} ({u['auth']})", u["role"], reason)
    if u.get("impersonator"):
        await asyncio.to_thread(db.q, "UPDATE mi_approval SET decided_via=%s WHERE id=%s RETURNING 1",
                                (u["impersonator"]["name"], approval_id))
    if decision == "approve" and (not isinstance(r, dict) or r.get("ok", True)) and \
            (access.can(u["role"], "warroom_post") or access.is_admin(u)):
        row = await asyncio.to_thread(db.q1, "SELECT incident FROM mi_approval WHERE id=%s", (approval_id,))
        if row:
            await asyncio.to_thread(auto_own, row["incident"], u,
                                    "declared it" if approval_id.endswith("-declare") else "approved a remediation step")
    return r


@app.post("/api/approvals/{approval_id}/decision")
async def decide(approval_id: str, request: Request, body: dict = Body(...)) -> dict:
    u = need_user(request)
    return await decide_as(u, approval_id, body.get("decision"), body.get("reason", ""))


@app.get("/approvals/{approval_id}", response_class=HTMLResponse)
def approval_page(approval_id: str, request: Request, d: str = "approve"):
    if not user(request):
        return RedirectResponse(f"/login?next=/approvals/{approval_id}?d={d}", 303)
    row = db.q1("SELECT * FROM mi_approval WHERE id=%s", (approval_id,))
    if not row:
        raise HTTPException(404, "approval not found")
    e = html.escape
    dec = "approve" if d == "approve" else "reject"
    from mi import runtime
    return runtime.brand(f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Approval {e(approval_id)}</title><style>body{{background:#0b1222;color:#e2e8f0;font:15px/1.6 system-ui;display:grid;place-items:center;min-height:100vh;margin:0}}
.c{{background:#111a2e;border:1px solid #1e293b;border-radius:12px;padding:24px;width:min(520px,92vw)}}dt{{color:#94a3b8;font-size:12px}}dd{{margin:0 0 10px}}
button{{padding:11px 16px;border:0;border-radius:8px;font-weight:600;cursor:pointer;margin-right:8px;font-size:15px}}.a{{background:#34d399;color:#05261a}}.r{{background:#fb7185;color:#3b0a14}}</style></head>
<body><div class="c"><h2 style="margin-top:0">{e(row['id'])} · Tier {row['tier']}</h2><dl>
<dt>Incident</dt><dd>{e(row['incident'])}</dd><dt>Action</dt><dd>{e(row['title'])}</dd><dt>Why</dt><dd>{e(row['why'] or '')}</dd>
<dt>Blast radius</dt><dd>{e(row['blast_radius'] or '—')}</dd><dt>Rollback</dt><dd>{e(row['rollback'] or '—')}</dd>
<dt>Change</dt><dd>{e(row['change_number'] or '—')}</dd><dt>Status</dt><dd id="s">{e(row['status'])}</dd></dl>
<button class="{'a' if dec == 'approve' else 'r'}" id="go">Confirm: {dec}</button><a href="/" style="color:#22d3ee">Open MI Cockpit</a>
<script>document.getElementById('go').onclick=async()=>{{const r=await fetch('/api/approvals/{e(approval_id)}/decision',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{decision:'{dec}'}})}});
const j=await r.json();document.getElementById('s').textContent=r.ok?(j.ok?'Decision recorded · workflow resumed':'Already '+j.status):(j.detail||'error');}}</script></div></body></html>""")


@app.get("/reports/{number}", response_class=HTMLResponse)
def report_page(number: str, request: Request):
    if not user(request):
        return RedirectResponse(f"/login?next=/reports/{number}", 303)
    row = db.q1("SELECT body FROM mi_report WHERE incident=%s", (number,))
    if not row:
        raise HTTPException(404, "no report yet")
    from mi import runtime
    from mi.api.report_html import render
    return runtime.brand(render(row["body"]))


# ------------------------------------------------------------------ live stream (SSE)
@app.get("/stream")
async def stream(request: Request):
    u = need_user(request)
    from mi import notify

    async def gen():
        r = aioredis.from_url(settings.redis_url, decode_responses=True)
        ps = r.pubsub()
        await ps.subscribe(events.CHANNEL)
        try:
            yield "retry: 2000\n\n"
            while not await request.is_disconnected():
                msg = await ps.get_message(ignore_subscribe_messages=True, timeout=15)
                if not msg:
                    yield ": keep-alive\n\n"
                    continue
                data = msg["data"]
                if '"type": "notify"' in data:      # personal: only to the people it is for
                    try:
                        if not notify.wanted(json.loads(data), u):
                            continue
                    except ValueError:
                        continue
                yield f"data: {data}\n\n"
        finally:
            await ps.unsubscribe(events.CHANNEL)
            await r.aclose()

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


# ------------------------------------------------------------------ governance + integrations
@app.get("/api/governance/tool-calls")
def tool_calls(request: Request) -> list[dict]:
    need_user(request)
    return db.q("SELECT * FROM mi_tool_call ORDER BY id DESC LIMIT 100")


@app.get("/api/integrations/api-calls")
def api_calls(request: Request) -> list[dict]:
    need_user(request)
    return db.q("SELECT * FROM mi_api_call ORDER BY id DESC LIMIT 100")


# ------------------------------------------------------------------ demo controls (presenter)
@app.get("/api/lab/status")
def lab_status(request: Request) -> dict:
    need_user(request)
    from mi.lab import labctl
    return labctl.status()


@app.post("/api/demo/start")
async def demo_start(request: Request, body: dict = Body(default={})) -> dict:
    need(request, "presenter")
    from mi.scenario import SCENARIOS
    name = body.get("scenario", "S3")
    task = asyncio.create_task(SCENARIOS[name]())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return {"started": name}


@app.post("/api/demo/reset")
async def demo_reset(request: Request) -> dict:
    need(request, "presenter")
    client = await temporal()
    async for wf in client.list_workflows("ExecutionStatus='Running'"):
        if wf.workflow_type in ("MajorIncidentWorkflow", "ApprovalWorkflow"):
            try:            # terminating an MI also ends its approval child: that one is then already completed
                await client.get_workflow_handle(wf.id).terminate("demo reset")
            except RPCError:
                pass
    from mi import cli
    await asyncio.to_thread(cli.reset)
    return {"reset": True}


# ------------------------------------------------------------------ agent tool API (governed)
@app.post("/tools/{tool}")
def call_tool(tool: str, body: dict = Body(default={}), x_agent_key: str = Header("")) -> JSONResponse:
    from mi.agents import registry as agent_registry
    reg = agent_registry.agent_for_tool_key(x_agent_key) if x_agent_key else None
    agent = f"agent-{reg['id']}" if reg else next(
        (a for a, k in settings.agent_keys.items() if x_agent_key and hmac.compare_digest(k, x_agent_key)), None)
    if not agent:
        raise HTTPException(401, "unknown agent key")
    from mi import tool_catalog
    try:
        return JSONResponse(registry.call(agent, tool, body.get("args") or {}, incident=body.get("incident")))
    except registry.ToolDenied as exc:
        raise HTTPException(403, str(exc))
    except tool_catalog.ToolError as exc:
        raise HTTPException(502, f"{tool}: {exc}")


# ------------------------------------------------------------------ Teams outgoing webhook (no admin)
# Teams makes one outgoing webhook per team, each with its own security token. Two teams (any names): the war-room
# team calls /teams/outgoing/warroom (full commands), the exec team /teams/outgoing/exec (read-only). /teams/outgoing
# is the older single-team setup.
TEAMS_CHANNELS = {"warroom": "teams_hmac_warroom", "exec": "teams_hmac_exec", "single": "teams_hmac"}


def teams_signature_ok(token: str, raw: bytes, authorization: str) -> bool:
    try:
        key = base64.b64decode(token.strip())
    except Exception:
        return False
    expected = base64.b64encode(hmac.new(key, raw, hashlib.sha256).digest()).decode()
    return hmac.compare_digest(authorization.removeprefix("HMAC ").strip(), expected)


def teams_check_signature(channel: str, raw: bytes, authorization: str) -> None:
    """The token of this channel's webhook. A channel without a token: refused, except the older single-team URL when
    no token is set at all (kept for setups made before the tokens existed)."""
    token = getattr(settings, TEAMS_CHANNELS[channel], "") or ""
    if token:
        if not teams_signature_ok(token, raw, authorization):
            raise HTTPException(401, "bad HMAC: the security token in Admin → Integrations → Teams does not match this team's webhook")
        return
    if channel == "single" and not any(getattr(settings, a, "") for a in TEAMS_CHANNELS.values()):
        return
    raise HTTPException(401, f"no security token set for the {channel} team's outgoing webhook (Admin → Integrations → Teams)")


@app.post("/teams/outgoing")
async def teams_outgoing(request: Request, authorization: str = Header("")) -> dict:
    return await _teams_outgoing(request, authorization, "single")


@app.post("/teams/outgoing/warroom")
async def teams_outgoing_warroom(request: Request, authorization: str = Header("")) -> dict:
    return await _teams_outgoing(request, authorization, "warroom")


@app.post("/teams/outgoing/exec")
async def teams_outgoing_exec(request: Request, authorization: str = Header("")) -> dict:
    return await _teams_outgoing(request, authorization, "exec")


async def _teams_outgoing(request: Request, authorization: str, channel: str) -> dict:
    raw = await request.body()
    teams_check_signature(channel, raw, authorization)
    msg = json.loads(raw)
    text = re.sub(r"<at>.*?</at>", "", msg.get("text", "")).replace("&nbsp;", " ").strip()
    frm = msg.get("from") or {}
    who = frm.get("name", "Teams user")
    parts = text.split()
    cmd = parts[0].lower() if parts else "help"
    if channel == "exec" and cmd not in ("status", "summary"):
        reply = ("This channel is read-only. Commands: status · summary <INC>. "
                 "Approvals and war-room notes go in the war-room channel or the MI Cockpit.")
    elif cmd == "status":
        rows = db.q("SELECT number, stage, title FROM mi_incident WHERE mode='mi' AND stage<>'RESOLVED' ORDER BY created_at")
        reply = "\n".join(f"• {r['number']} — {r['stage']} — {r['title']}" for r in rows) or "No active major incidents."
    elif cmd == "summary" and len(parts) < 2:
        reply = "Which MI? summary <INC>, e.g. summary INC0010000"
    elif cmd == "summary" and len(parts) > 1:
        row = db.q1("SELECT body FROM mi_summary WHERE incident=%s ORDER BY version DESC LIMIT 1", (parts[1],))
        reply = row["body"]["exec"] if row else f"No summary for {parts[1]} yet."
    elif cmd in ("approve", "reject") and len(parts) > 1:
        from mi import m365
        login, _how = m365.cockpit_login(who, frm.get("aadObjectId"))
        if not login:
            reply = (f"{who}: no Cockpit user with this Entra identity. Sign in to the Cockpit once with it, or add "
                     f"'{who}:<cockpit login>' to Admin → Integrations → Teams → Teams name → Cockpit login.")
        else:
            role = access.by_login(login)["role"]
            try:
                res = await _decide(parts[1], cmd, f"{login} (Teams)", role, " ".join(parts[2:]))
                reply = f"{parts[1]}: {cmd}d by {who}." if res.get("ok") else f"{parts[1]} already {res.get('status')}."
            except HTTPException as exc:
                reply = f"Not allowed: {exc.detail}"
    else:
        # anything else said to @MI in the channel goes into the war room of the MI it names (or the only active one)
        m = re.search(r"INC\d{7}", text)
        active = [r["number"] for r in db.q(f"SELECT number FROM mi_incident WHERE {ck.ACTIVE}")]
        target = m.group(0) if m else (active[0] if len(active) == 1 else None)
        if target and warroom.is_open(target):
            row = warroom.post(target, who, "teams", text[:2000], "Teams")
            tags = ", ".join(t.replace("_", " ") for t in row["tags"]) or "noted"
            reply = f"Captured in the {target} war room ({tags})."
        else:
            reply = ("Which MI? Mention the incident number (e.g. INC0010000). "
                     "Commands: status · summary <INC> · approve <ID> · reject <ID> <reason>")
    events.emit(None, who, "teams_message", f"Teams ({channel}): {text[:120]}", actor_type="human")
    return {"type": "message", "text": reply}


@app.get("/healthz")
def health() -> dict:
    return {"ok": True}


@app.get("/readyz")
async def ready() -> JSONResponse:
    """Readiness for Kubernetes: Postgres, Redis and Temporal reachable (cached 5 s, so probes stay cheap)."""
    from mi import readiness
    res = await asyncio.to_thread(readiness.check, True, True, 5.0)
    return JSONResponse(res, status_code=200 if res["ok"] else 503)
