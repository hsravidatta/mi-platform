"""Microsoft Entra ID sign-in for the MI Cockpit: OpenID Connect authorization code flow with PKCE.

Needs an app registration in your tenant (an admin may have to create it): Web platform, redirect URI
{PUBLIC_BASE_URL}/auth/entra/callback, a client secret, ID token with optional claims `groups` and/or App roles
(MI.Manager, MI.AppEngineer, ...). Claims are mapped to a person and role by mi.access (config/access.yaml).
"""
from __future__ import annotations

import base64
import hashlib
import html
import logging
import secrets
from functools import lru_cache
from urllib.parse import urlencode

import httpx
import jwt
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from mi import access, events
from mi.config import settings

log = logging.getLogger("mi.entra")
router = APIRouter()


def _authority() -> str:
    return f"https://login.microsoftonline.com/{settings.entra_tenant_id}"


def _redirect_uri() -> str:
    return settings.public_base_url.rstrip("/") + "/auth/entra/callback"


@lru_cache(maxsize=1)
def _jwks() -> jwt.PyJWKClient:
    return jwt.PyJWKClient(f"{_authority()}/discovery/v2.0/keys", cache_keys=True)


def validate_id_token(token: str, nonce: str, signing_key=None) -> dict:
    key = signing_key or _jwks().get_signing_key_from_jwt(token).key
    claims = jwt.decode(token, key, algorithms=["RS256"], audience=settings.entra_client_id,
                        issuer=f"{_authority()}/v2.0", options={"require": ["exp", "iat", "aud", "iss"]})
    if claims.get("nonce") != nonce:
        raise jwt.InvalidTokenError("nonce mismatch")
    if claims.get("tid") and claims["tid"] != settings.entra_tenant_id:
        raise jwt.InvalidTokenError("wrong tenant")
    return claims


def _fail(request: Request, why: str, login: str = "?", method: str = "entra") -> None:
    from mi import governance
    governance.record_signin(login, method, "failed", request, reason=why)


def _sign_in(request: Request, ident: dict, method: str = "entra") -> None:
    request.session["user"] = ident
    from mi import governance
    governance.record_signin(ident["name"], method, "success", request, display=ident.get("display"),
                             reason=f"role {ident.get('role_label')} ({ident.get('role_source') or 'mapped'})")
    events.emit(None, ident["display"], "sign_in",
                f"{ident['display']} signed in with Entra ID as {ident['role_label']} ({ident.get('role_source')})",
                actor_type="human")


BASIC_SCOPES = "openid profile email"
# Entra answers these when the user may not approve what was asked (e.g. "Need admin approval", user consent off)
CONSENT_ERRORS = ("access_denied", "consent_required", "interaction_required", "AADSTS65001", "AADSTS90094", "AADSTS90095")


def _signin_scopes(teams: bool = True) -> str:
    """Plain sign-in, or sign-in that also connects Teams. Never asks for permissions only an admin can approve
    (ChannelMessage.Read.All, OnlineMeetingTranscript.Read.All): those would block everyone's sign-in until consent
    is granted. People get them with Connect Microsoft 365 once the admin has consented."""
    from mi import m365
    if teams and settings.m365_scopes_at_signin and m365.mode() == "live":
        return " ".join(m365.scopes(admin_consent=False))
    return BASIC_SCOPES


@router.get("/auth/entra/login")
def entra_login(request: Request, next: str = "/", basic: int = 0):
    if not (settings.auth_entra_enabled and settings.entra_tenant_id and settings.entra_client_id):
        raise HTTPException(404, "Entra ID sign-in is not configured (AUTH_ENTRA_ENABLED, ENTRA_TENANT_ID, ENTRA_CLIENT_ID)")
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    scope = _signin_scopes(teams=not basic)
    request.session["entra"] = {"state": state, "nonce": nonce, "verifier": verifier, "scope": scope,
                                "next": next if next.startswith("/") else "/"}
    q = {"client_id": settings.entra_client_id, "response_type": "code", "redirect_uri": _redirect_uri(),
         "response_mode": "query", "scope": scope, "state": state, "nonce": nonce,
         "code_challenge": challenge, "code_challenge_method": "S256"}
    return RedirectResponse(f"{_authority()}/oauth2/v2.0/authorize?{urlencode(q)}", 303)


@router.get("/auth/entra/callback")
async def entra_callback(request: Request, code: str = "", state: str = "", error: str = "", error_description: str = ""):
    pending = request.session.pop("entra", None)
    if error:
        asked_teams = bool(pending) and pending.get("scope", BASIC_SCOPES) != BASIC_SCOPES
        if asked_teams and any(e in f"{error} {error_description}" for e in CONSENT_ERRORS):
            # the Teams permissions were refused (or need an admin): sign in without them, connect Teams later
            log.warning("Entra refused the Teams permissions at sign-in (%s: %s); retrying a plain sign-in",
                        error, error_description[:200])
            from urllib.parse import quote
            return RedirectResponse(f"/auth/entra/login?basic=1&next={quote(pending.get('next') or '/')}", 303)
        _fail(request, f"Entra ID: {error}: {(error_description or '')[:200]}")
        return RedirectResponse(f"/login?err={html.escape(error_description or error)[:200]}", 303)
    if not pending or not secrets.compare_digest(state, pending["state"]):
        return RedirectResponse("/login?err=Sign-in+expired,+please+try+again", 303)
    from mi import runtime
    async with httpx.AsyncClient(timeout=15, verify=runtime.verify()) as c:
        r = await c.post(f"{_authority()}/oauth2/v2.0/token", data={
            "client_id": settings.entra_client_id,
            **({"client_secret": settings.entra_client_secret} if settings.entra_client_secret else {}),
            "grant_type": "authorization_code", "code": code, "redirect_uri": _redirect_uri(),
            "code_verifier": pending["verifier"], "scope": pending.get("scope") or BASIC_SCOPES})
    if r.status_code != 200:
        log.warning("Entra token exchange failed: %s %s", r.status_code, r.text[:300])
        _fail(request, f"token exchange failed (HTTP {r.status_code})")
        return RedirectResponse("/login?err=Entra+ID+token+exchange+failed", 303)
    try:
        claims = validate_id_token(r.json()["id_token"], pending["nonce"])
    except Exception as exc:
        log.warning("Entra ID token rejected: %s", exc)
        _fail(request, f"ID token rejected: {exc}")
        return RedirectResponse("/login?err=Entra+ID+token+rejected", 303)
    if "_claim_names" in claims and "groups" in claims["_claim_names"]:
        log.warning("groups overage for %s: use App roles for role mapping", claims.get("preferred_username"))
    ident = access.entra_identity(claims)
    if not ident:
        _fail(request, "no MI Cockpit role for this Entra account (unlisted or disabled)",
              claims.get("preferred_username") or claims.get("upn") or "?")
        return RedirectResponse("/login?err=Your+Entra+account+has+no+MI+Cockpit+role", 303)
    _sign_in(request, ident)
    try:                                           # their Entra object id: Teams messages from them map to this login
        from mi import m365
        m365.link_identity(claims.get("oid"), ident["name"], ident.get("upn"), claims.get("name"))
    except Exception as exc:
        log.warning("could not link the Entra identity: %s", exc)
    tok = r.json()
    if tok.get("refresh_token") and "ChannelMessage.Send" in tok.get("scope", ""):
        try:                                       # same token, kept for Teams (delegated Graph)
            from mi import m365
            m365.store_tokens(ident["name"], tok, "sign-in")
            from mi.api.m365_api import _first_photo
            _first_photo(ident["name"])
        except Exception as exc:
            log.warning("could not keep Teams token from sign-in: %s", exc)
    return RedirectResponse(pending["next"], 303)


# ------------------------------------------------------------------ demo: show the mapping without a tenant
SIM = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Simulated Entra sign-in</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b1222;color:#e2e8f0;font:15px/1.5 system-ui}
form{background:#111a2e;border:1px solid #1e293b;border-radius:12px;padding:24px;width:min(460px,92vw)}label{display:block;font-size:13px;margin:10px 0 4px}
input{width:100%;box-sizing:border-box;padding:9px;border-radius:8px;border:1px solid #334155;background:#0b1222;color:#e2e8f0}
button{margin-top:16px;width:100%;padding:10px;border:0;border-radius:8px;background:#22d3ee;color:#04202a;font-weight:600}p{color:#94a3b8;font-size:13px}</style></head>
<body><form method="post"><h2 style="margin:0">Simulated Entra ID sign-in</h2><p>Demo only (AUTH_ENTRA_SIMULATE=true). Builds the claims an Entra ID token would carry and runs them through the same mapping as a real sign-in.</p>
<label>UPN (preferred_username)</label><input name="upn" value="ryan.mitchell@northwind.example">
<label>Display name (for unlisted users)</label><input name="name" value="">
<label>Groups claim (comma-separated)</label><input name="groups" value="" placeholder="SG-Application-Engineers">
<label>App roles claim (comma-separated)</label><input name="roles" value="" placeholder="MI.InfraEngineer">
<button>Sign in</button></form></body></html>"""


@router.get("/auth/entra/simulate", response_class=HTMLResponse)
def simulate_page():
    if not settings.auth_entra_simulate:
        raise HTTPException(404)
    return SIM


@router.post("/auth/entra/simulate")
async def simulate(request: Request):
    if not settings.auth_entra_simulate:
        raise HTTPException(404)
    f = await request.form()
    split = lambda k: [x.strip() for x in str(f.get(k, "")).split(",") if x.strip()]  # noqa: E731
    claims = {"preferred_username": str(f.get("upn", "")), "name": str(f.get("name", "")) or None,
              "groups": split("groups"), "roles": split("roles")}
    ident = access.entra_identity(claims)
    if not ident:
        _fail(request, "no MI Cockpit role for this account", claims["preferred_username"] or "?", "entra-simulated")
        return RedirectResponse("/login?err=No+MI+Cockpit+role+for+that+account", 303)
    ident["auth"] = "entra (simulated)"
    _sign_in(request, ident, "entra-simulated")
    return RedirectResponse("/", 303)
