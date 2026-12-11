"""Microsoft 365 connect + per-MI Teams channels, transcript upload."""
from __future__ import annotations

import asyncio
import html

from fastapi import APIRouter, Body, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse

from mi import access, db, m365, runtime
from mi.config import settings

router = APIRouter()


def _user(request: Request) -> dict:
    from mi.api.app import need_user
    return need_user(request)


def _no_impersonation(u: dict) -> None:
    if u.get("impersonator"):
        raise HTTPException(403, "Not while impersonating: Microsoft 365 acts with a person's own sign-in")


def _can_bind(u: dict) -> bool:
    return access.can(u["role"], "warroom_post") or access.is_admin(u)


# ------------------------------------------------------------------ connect
@router.get("/auth/m365/connect")
def connect(request: Request, login_hint: str = "", next: str = "/", basic: int = 0):
    u = _user(request)
    _no_impersonation(u)
    if m365.mode() == "off":
        raise HTTPException(400, "Teams integration is off (Admin → Connections → Microsoft Teams)")
    if m365.mode() == "emulator":
        upn = login_hint or u.get("upn") or f"{u['name']}@northwind.example"
        return HTMLResponse(EMU.replace("%UPN%", html.escape(upn)).replace("%NEXT%", html.escape(next))
                            .replace("%READ%", "checked" if settings.m365_read_messages else "")
                            .replace("%TR%", "checked" if settings.m365_read_transcripts else ""))
    if not (settings.entra_tenant_id and settings.entra_client_id):
        raise HTTPException(400, "Set the Entra ID app (tenant ID and client ID) in Admin → Sign-in first")
    return RedirectResponse(m365.authorize_url(request.session, login_hint or u.get("upn") or "", next,
                                               admin_consent=not basic), 303)


EMU = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sign in to Microsoft 365 (emulator)</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#f3f2f1;font:15px/1.5 'Segoe UI',system-ui;color:#323130}
form{background:#fff;padding:32px 40px;width:min(440px,92vw);box-shadow:0 2px 6px rgba(0,0,0,.2)}h1{font-size:22px;font-weight:600;margin:6px 0 14px}
input[type=text]{width:100%;box-sizing:border-box;border:0;border-bottom:1px solid #605e5c;padding:6px 0;font:inherit}
.p{font-size:13px;color:#605e5c}.perm{font-size:13px;margin:4px 0}button{margin-top:20px;background:#0067b8;color:#fff;border:0;padding:8px 32px;font:inherit;float:right}
.logo{font-weight:600;color:#737373}</style></head><body><form method="post" action="/auth/m365/emulator">
<div class="logo">Microsoft (emulator)</div><h1>Connect Microsoft 365</h1>
<label class="p">Work email</label><input type="text" name="upn" value="%UPN%"><input type="hidden" name="next" value="%NEXT%">
<p class="p">MI Cockpit will act on your behalf in Microsoft Teams: read your teams and channels, post messages to the
MI's channels, and find the war-room meetings.</p>
<div class="perm"><b>Needs admin consent in a real tenant</b> (tick = your admin has granted it):</div>
<div class="perm"><label><input type="checkbox" name="consent" value="ChannelMessage.Read.All" %READ%> Read channel messages (ChannelMessage.Read.All)</label></div>
<div class="perm"><label><input type="checkbox" name="consent" value="OnlineMeetingTranscript.Read.All" %TR%> Read meeting transcripts (OnlineMeetingTranscript.Read.All)</label></div>
<button>Accept</button></form></body></html>"""


def _first_photo(login: str) -> None:
    """On first connect, take the Microsoft 365 profile photo if the person has none yet (best effort)."""
    from mi import profile
    try:
        if not profile.get(login)["has_photo"]:
            profile.sync_from_m365(login)
    except Exception:
        pass


@router.post("/auth/m365/emulator")
def emulator_connect(request: Request, upn: str = Form(...), next: str = Form("/"), consent: list[str] = Form(default=[])):
    u = _user(request)
    if m365.mode() != "emulator":
        raise HTTPException(404)
    tok = m365.emulator_token(upn.strip().lower(), consent)
    m365.store_tokens(u["name"], tok, "emulator")
    _first_photo(u["name"])
    return RedirectResponse(next if next.startswith("/") else "/", 303)


@router.get("/auth/m365/callback")
def callback(request: Request, code: str = "", state: str = "", error: str = "", error_description: str = ""):
    u = _user(request)
    pending = request.session.pop("m365", None)
    if error:
        from mi.api.entra import CONSENT_ERRORS
        asked_admin = bool(pending) and any(s in pending.get("scope", "") for s in m365.ADMIN_CONSENT_SCOPES)
        if asked_admin and any(e in f"{error} {error_description}" for e in CONSENT_ERRORS):
            # reading channels / transcripts needs an admin's consent that isn't there yet: connect without them
            from urllib.parse import quote
            return RedirectResponse(f"/auth/m365/connect?basic=1&next={quote(pending.get('next') or '/')}", 303)
        return RedirectResponse(f"/#/m365?err={html.escape((error_description or error)[:200])}", 303)
    if not pending or state != pending["state"]:
        return RedirectResponse("/#/m365?err=expired", 303)
    try:
        tok = m365.exchange_code(code, pending["verifier"], pending.get("scope"))
        m365.store_tokens(u["name"], tok, "connect")
        _first_photo(u["name"])
    except Exception as exc:
        return RedirectResponse(f"/#/m365?err={html.escape(str(exc)[:200])}", 303)
    return RedirectResponse(pending["next"], 303)


@router.get("/api/m365/me")
def me(request: Request) -> dict:
    u = _user(request)
    return m365.status(u["name"]) | {"scopes_requested": m365.scopes()}


@router.post("/api/m365/disconnect")
def disconnect(request: Request) -> dict:
    u = _user(request)
    m365.disconnect(u["name"])
    runtime.audit(f"{u.get('display', u['name'])}", "m365", u["name"], "disconnected Microsoft 365")
    return {"ok": True}


@router.get("/api/m365/teams")
async def my_teams(request: Request) -> dict:
    u = _user(request)
    try:
        return {"teams": await asyncio.to_thread(m365.joined_teams, u["name"])}
    except Exception as exc:
        raise HTTPException(400, str(exc))


# ------------------------------------------------------------------ per-MI channels
@router.get("/api/mi/{number}/teams")
def mi_teams(number: str, request: Request) -> dict:
    u = _user(request)
    return m365.overview(number) | {"me": m365.status(u["name"]), "can_edit": _can_bind(u)}


@router.put("/api/mi/{number}/teams")
def set_channel(number: str, request: Request, body: dict = Body(...)) -> dict:
    u = _user(request)
    _no_impersonation(u)
    if not _can_bind(u):
        raise HTTPException(403, "your role can't change this MI's Teams channels")
    purpose = body.get("purpose")
    if purpose not in ("warroom", "exec", "meeting"):
        raise HTTPException(400, "purpose: warroom | exec | meeting")
    poster = u["name"] if m365.status(u["name"]).get("connected") else None
    try:
        if purpose == "meeting":
            link = (body.get("link") or "").strip()
            if not m365.is_meeting_link(link):
                raise ValueError("not a Teams meeting join link (…/l/meetup-join/…)")
            m365.bind_meeting(number, link, "manual", u.get("display", u["name"]))
        elif body.get("link"):
            m365.bind(number, purpose, body["link"], "manual", u.get("display", u["name"]), poster)
        else:
            ids = {k: body.get(k) for k in ("team_id", "channel_id", "team_name", "channel_name", "web_url")}
            if not (ids["team_id"] and ids["channel_id"]):
                raise ValueError("give a channel link, or pick a team and channel")
            m365.bind(number, purpose, ids, "manual", u.get("display", u["name"]), poster)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if poster:
        db.q("UPDATE mi_teams_binding SET poster_login=%s WHERE incident=%s", (poster, number))
    if purpose in ("warroom", "exec"):           # prove it works now: post a short "connected" note and send it
        inc = db.q1("SELECT title, stage FROM mi_incident WHERE number=%s", (number,)) or {}
        m365.enqueue(number, purpose, text=f"{number} · {inc.get('title', '')} — this channel is now connected to the MI "
                     f"Cockpit by {u.get('display', u['name'])}. Stage: {inc.get('stage', '')}. "
                     + ("War-room updates and agent activity will appear here." if purpose == "warroom"
                        else "Approved executive updates will appear here."))
        return {"ok": True, "post": _send_now(number, purpose)}
    return {"ok": True}


def _send_now(number: str, purpose: str) -> dict:
    m365.flush()
    last = db.q1("SELECT via, error, sent_at FROM mi_teams_outbox WHERE incident=%s AND purpose=%s ORDER BY id DESC LIMIT 1",
                 (number, purpose)) or {}
    ok = bool(last.get("via")) and last["via"] not in ("cockpit only", "gave up")
    checks = [] if ok else m365.diagnose(number, purpose)
    first = next((c for c in checks if c["status"] == "fail"), None)
    hint = "" if ok else (first["detail"] if first else m365.explain(last.get("error")))
    return {"ok": ok, "via": last.get("via"), "error": last.get("error"), "hint": hint, "checks": checks}


@router.delete("/api/mi/{number}/teams/{purpose}")
def clear_channel(number: str, purpose: str, request: Request) -> dict:
    u = _user(request)
    if not _can_bind(u):
        raise HTTPException(403, "not allowed")
    m365.unbind(number, purpose)
    return {"ok": True}


@router.post("/api/mi/{number}/teams/sync")
async def sync_now(number: str, request: Request) -> dict:
    _user(request)
    return await asyncio.to_thread(m365.sync)


@router.post("/api/mi/{number}/teams/test")
async def test_post(number: str, request: Request, body: dict = Body(default={})) -> dict:
    u = _user(request)
    purpose = body.get("purpose", "warroom")
    m365.enqueue(number, purpose, text=f"Connection test from the MI Cockpit by {u.get('display', u['name'])}.")
    r = await asyncio.to_thread(_send_now, number, purpose)
    return {**r, "last": {"via": r["via"], "error": r["error"]}}


@router.get("/api/mi/{number}/teams/diagnose")
async def teams_diagnose(number: str, request: Request, purpose: str = "warroom") -> dict:
    _user(request)
    return {"checks": await asyncio.to_thread(m365.diagnose, number, purpose)}


@router.post("/api/mi/{number}/transcript")
async def upload_transcript(number: str, request: Request, file: UploadFile | None = File(default=None),
                            text: str = Form(default="")) -> dict:
    u = _user(request)
    if not access.can(u["role"], "warroom_post"):
        raise HTTPException(403, "your role can't add transcripts")
    if file is not None:
        raw = await file.read()
        if len(raw) > 5_000_000:
            raise HTTPException(400, "file larger than 5 MB")
        name = file.filename or "transcript"
        if name.lower().endswith(".docx"):
            content = _docx_text(raw)
        else:
            content = raw.decode("utf-8", errors="replace")
    else:
        name, content = "pasted transcript", text
    if not content.strip():
        raise HTTPException(400, "empty transcript")
    res = await asyncio.to_thread(m365.ingest_transcript, number, content, "upload", name, u.get("display", u["name"]))
    if not res["lines"]:
        raise HTTPException(400, "no speaker lines found: use a Teams .vtt / .docx transcript or 'Name: text' lines")
    return res


def _docx_text(raw: bytes) -> str:
    """Teams 'Download as .docx' transcript → 'Speaker: text' lines (no extra dependency)."""
    import io
    import re
    import zipfile
    try:
        xml = zipfile.ZipFile(io.BytesIO(raw)).read("word/document.xml").decode("utf-8", "replace")
    except Exception:
        raise HTTPException(400, "not a .docx file")
    paras = [re.sub(r"<[^>]+>", "", p) for p in re.findall(r"<w:p[ >].*?</w:p>", xml, re.S)]
    lines, speaker = [], None
    for p in (x.strip() for x in paras):
        if not p:
            continue
        m = re.match(r"^(\d{1,2}:\d{2}(?::\d{2})?)\s+(.+)$", p)       # "0:01 Ravi Kumar" headers
        if m and len(m.group(2)) < 50:
            speaker = m.group(2)
            continue
        lines.append(f"{speaker}: {p}" if speaker else p)
    return "\n".join(lines)
