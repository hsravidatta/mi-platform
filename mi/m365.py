"""Microsoft 365 / Teams for Major Incidents, using the MIM manager's own delegated Entra ID token (Microsoft Graph).

- Connect: a person connects their M365 account (OAuth code + PKCE, same Entra app as sign-in; or the emulator).
  Their refresh token is stored encrypted; the platform acts on their behalf (delegated permissions only).
- Per-MI channels: ServiceNow creates the MI's war-room channel with a scheduled meeting in it (the one place where
  SMEs and the MIM manager talk and meet) and writes both links onto the MI; the meeting is also found from its invite
  in the channel. The exec channel is the MIM manager's: pasted on the MI, or the default. Both can be set in the MI
  workspace (paste a link or pick from the person's teams).
- Out: agent updates → war-room channel, approved exec updates / RCA → exec channel (ChannelMessage.Send), via an outbox so a
  Graph outage never blocks the MI. Fallback: Workflows webhook, then Cockpit only.
- In: new channel messages → war room (ChannelMessage.Read.All, admin consent), meeting transcripts →
  war room after the meeting ends (OnlineMeetingTranscript.Read.All, admin consent; standard/shared channels only, not
  private channels). Uploaded transcript files work without any consent.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import html
import logging
import re
import secrets
import urllib.parse
from typing import Any

import httpx

from mi import db, events, runtime
from mi.config import settings

log = logging.getLogger("mi.m365")

SQL = """
CREATE TABLE IF NOT EXISTS mi_m365_token (
  login TEXT PRIMARY KEY,
  upn TEXT,
  display TEXT,
  access_token TEXT,           -- encrypted
  refresh_token TEXT,          -- encrypted
  expires_at TIMESTAMPTZ,
  scopes TEXT,
  source TEXT,                 -- connect | sign-in | emulator
  connected_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_error TEXT
);
CREATE TABLE IF NOT EXISTS mi_teams_binding (
  incident TEXT NOT NULL,
  purpose TEXT NOT NULL,       -- warroom | exec
  team_id TEXT NOT NULL,
  channel_id TEXT NOT NULL,
  team_name TEXT,
  channel_name TEXT,
  web_url TEXT,
  source TEXT NOT NULL,        -- servicenow | manual | default
  bound_by TEXT,
  poster_login TEXT,
  bound_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  read_since TIMESTAMPTZ,
  read_error TEXT,
  PRIMARY KEY (incident, purpose)
);
CREATE TABLE IF NOT EXISTS mi_teams_meeting (
  incident TEXT PRIMARY KEY,
  join_url TEXT NOT NULL,
  meeting_id TEXT,
  source TEXT,
  seen_transcripts JSONB NOT NULL DEFAULT '[]',
  last_error TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS mi_teams_outbox (
  id BIGSERIAL PRIMARY KEY,
  incident TEXT,
  purpose TEXT NOT NULL,
  html TEXT NOT NULL,
  card JSONB,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  sent_at TIMESTAMPTZ,
  via TEXT,
  message_id TEXT,
  attempts INT NOT NULL DEFAULT 0,
  error TEXT
);
CREATE INDEX IF NOT EXISTS mi_teams_outbox_pending ON mi_teams_outbox (sent_at) WHERE sent_at IS NULL;
ALTER TABLE mi_m365_token ADD COLUMN IF NOT EXISTS issued_by TEXT;     -- emulator | live: never mixed
ALTER TABLE mi_m365_token ADD COLUMN IF NOT EXISTS aad_oid TEXT;
CREATE TABLE IF NOT EXISTS mi_aad_link (       -- Entra object id ↔ Cockpit login (from sign-in or Connect)
  oid TEXT PRIMARY KEY,
  login TEXT NOT NULL,
  upn TEXT,
  name TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS mi_transcript (
  id BIGSERIAL PRIMARY KEY,
  incident TEXT NOT NULL,
  source TEXT NOT NULL,        -- graph | upload
  name TEXT,
  content TEXT NOT NULL,
  lines INT,
  added_by TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

BASE_SCOPES = ["openid", "profile", "email", "offline_access", "User.Read", "Team.ReadBasic.All",
               "Channel.ReadBasic.All", "ChannelMessage.Send", "OnlineMeetings.Read"]
READ_SCOPE = "ChannelMessage.Read.All"
TRANSCRIPT_SCOPE = "OnlineMeetingTranscript.Read.All"


def init() -> None:
    db.q(SQL)


# ------------------------------------------------------------------ endpoints and scopes
def mode() -> str:
    return getattr(settings, "m365_mode", "emulator")


def graph_url() -> str:
    return settings.graph_url.rstrip("/") if mode() == "emulator" else "https://graph.microsoft.com/v1.0"


def authority() -> str:
    if mode() == "emulator":
        return settings.graph_url.rstrip("/").removesuffix("/v1.0")
    return f"https://login.microsoftonline.com/{settings.entra_tenant_id or 'organizations'}"


ADMIN_CONSENT_SCOPES = (READ_SCOPE, TRANSCRIPT_SCOPE)    # only an admin can approve these


def scopes(admin_consent: bool = True) -> list[str]:
    """What Connect asks for. admin_consent=False: only what people can approve themselves (used at Cockpit sign-in,
    so a missing admin consent never blocks signing in)."""
    s = list(BASE_SCOPES)
    if getattr(settings, "m365_read_messages", False):
        s.append(READ_SCOPE)
    if getattr(settings, "m365_read_transcripts", False):
        s.append(TRANSCRIPT_SCOPE)
    if getattr(settings, "email_mode", "") == "graph":
        s.append("Mail.Send")               # share RCA reports from the sender's own mailbox
    return s if admin_consent else [x for x in s if x not in ADMIN_CONSENT_SCOPES]


def redirect_uri() -> str:
    return settings.public_base_url.rstrip("/") + "/auth/m365/callback"


def _client(**kw) -> httpx.Client:
    return httpx.Client(timeout=kw.pop("timeout", 20), verify=runtime.verify(), trust_env=True, **kw)


# ------------------------------------------------------------------ connect (OAuth code + PKCE)
def _secret() -> dict:
    """A client secret only if one is configured: a public-client registration (PKCE, no secret) must not send one."""
    return {"client_secret": settings.entra_client_secret} if settings.entra_client_secret else {}


def authorize_url(session: dict, login_hint: str = "", nxt: str = "/", admin_consent: bool = True) -> str:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    scope = " ".join(scopes(admin_consent))
    session["m365"] = {"state": state, "verifier": verifier, "next": nxt if nxt.startswith("/") else "/", "scope": scope}
    q = {"client_id": settings.entra_client_id, "response_type": "code", "redirect_uri": redirect_uri(),
         "response_mode": "query", "scope": scope, "state": state, "code_challenge": challenge,
         "code_challenge_method": "S256", "prompt": "select_account"}
    if login_hint:
        q["login_hint"] = login_hint
    return f"{authority()}/oauth2/v2.0/authorize?{urllib.parse.urlencode(q)}"


def exchange_code(code: str, verifier: str, scope: str | None = None) -> dict:
    with _client() as c:
        r = c.post(f"{authority()}/oauth2/v2.0/token", data={
            "client_id": settings.entra_client_id, **_secret(),
            "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri(),
            "code_verifier": verifier, "scope": scope or " ".join(scopes())})
    if r.status_code != 200:
        raise RuntimeError(_aad_error(r))
    return r.json()


def emulator_token(upn: str, consent: list[str]) -> dict:
    with _client() as c:
        r = c.post(f"{authority()}/oauth2/v2.0/token", data={"grant_type": "urn:emulator", "upn": upn,
                                                            "scope": " ".join(scopes()), "consent": " ".join(consent)})
    r.raise_for_status()
    return r.json()


def _aad_error(r) -> str:
    try:
        e = r.json()
        code = (e.get("error_codes") or [None])[0]
        hint = {65001: "consent missing: an admin must grant consent for the requested permissions",
                700016: "app not found in tenant", 7000215: "client secret wrong", 7000222: "client secret expired",
                90094: "admin approval required for these permissions"}.get(code, "")
        return f"AADSTS{code}: {hint or e.get('error_description', '')[:240]}"
    except Exception:
        return f"HTTP {r.status_code}: {r.text[:200]}"


def store_tokens(login: str, tok: dict, source: str) -> dict:
    me = graph_get(None, "/me", access_token=tok["access_token"])
    exp = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=int(tok.get("expires_in", 3600)) - 60)
    issued = "emulator" if mode() == "emulator" else "live"
    db.q("INSERT INTO mi_m365_token (login, upn, display, access_token, refresh_token, expires_at, scopes, source, "
         "connected_at, last_error, issued_by, aad_oid) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,now(),NULL,%s,%s) "
         "ON CONFLICT (login) DO UPDATE SET "
         "upn=EXCLUDED.upn, display=EXCLUDED.display, access_token=EXCLUDED.access_token, "
         # a refresh token from the other mode must never survive a reconnect
         "refresh_token=CASE WHEN mi_m365_token.issued_by IS DISTINCT FROM EXCLUDED.issued_by THEN EXCLUDED.refresh_token "
         "ELSE COALESCE(EXCLUDED.refresh_token, mi_m365_token.refresh_token) END, expires_at=EXCLUDED.expires_at, "
         "scopes=EXCLUDED.scopes, source=EXCLUDED.source, connected_at=now(), last_error=NULL, "
         "issued_by=EXCLUDED.issued_by, aad_oid=EXCLUDED.aad_oid",
         (login, me.get("userPrincipalName"), me.get("displayName"), runtime.encrypt(tok["access_token"]),
          runtime.encrypt(tok["refresh_token"]) if tok.get("refresh_token") else None, exp, tok.get("scope", ""), source,
          issued, me.get("id")))
    link_identity(me.get("id"), login, me.get("userPrincipalName"), me.get("displayName"))
    events.emit(None, login, "m365_connected", f"{me.get('displayName')} connected Microsoft 365 ({source})",
                actor_type="human")
    return me


def _issuer(r: dict) -> str:
    """Which mode issued a stored token: the emulator's tokens start with 'emu.'. Backfills the column."""
    if r.get("issued_by"):
        return r["issued_by"]
    raw = ""
    for k in ("refresh_token", "access_token"):
        if r.get(k):
            try:
                raw = runtime.decrypt(r[k]) or ""
            except Exception:
                raw = ""
            if raw:
                break
    who = "emulator" if raw.startswith("emu.") else "live"
    db.q("UPDATE mi_m365_token SET issued_by=%s WHERE login=%s", (who, r["login"]))
    return who


def tokens() -> list[dict]:
    """Stored connections usable in the current mode. A connection made against the emulator is ignored in live mode
    (and the other way round): sending an emulator token to Entra fails as a malformed request (AADSTS9002313)."""
    m = "emulator" if mode() == "emulator" else "live"
    return [r for r in db.q("SELECT * FROM mi_m365_token ORDER BY connected_at DESC") if _issuer(r) == m]


def foreign_tokens() -> list[dict]:
    m = "emulator" if mode() == "emulator" else "live"
    return [r for r in db.q("SELECT * FROM mi_m365_token") if _issuer(r) != m]


def link_identity(oid: str | None, login: str, upn: str | None = None, name: str | None = None) -> None:
    """Remember a person's Entra object id, so Teams messages and commands map to their Cockpit login by themselves."""
    if oid and login:
        db.q("INSERT INTO mi_aad_link (oid, login, upn, name) VALUES (%s,%s,%s,%s) ON CONFLICT (oid) DO UPDATE SET "
             "login=EXCLUDED.login, upn=EXCLUDED.upn, name=EXCLUDED.name, updated_at=now()", (oid, login, upn, name))


def cockpit_login(name: str | None, oid: str | None = None) -> tuple[str | None, str]:
    """The Cockpit login of a Teams user. Only people whose Teams identity is *not* their Cockpit identity need the
    explicit "Teams name → Cockpit login" setting. Order: the setting, their Entra object id (seen at sign-in or
    Connect), their name matching exactly one Cockpit user or connected person. Returns (login, how)."""
    explicit = settings.teams_approvers or {}
    if name and name in explicit:
        return explicit[name], "Teams name → Cockpit login setting"
    if oid:
        r = db.q1("SELECT login FROM mi_aad_link WHERE oid=%s", (oid,))
        if r:
            return r["login"], "same Entra identity"
    if name:
        n = name.strip().lower()
        hits = {r["login"] for r in db.q("SELECT login FROM mi_user WHERE enabled AND lower(name)=%s", (n,))}
        hits |= {r["login"] for r in db.q("SELECT login FROM mi_aad_link WHERE lower(name)=%s", (n,))}
        hits |= {r["login"] for r in tokens() if (r.get("display") or "").strip().lower() == n}
        if len(hits) == 1:
            return hits.pop(), "same name"
    return None, "no Cockpit user with this Entra identity or name"


def remove_foreign() -> list[str]:
    """Delete connections made in the other mode (they are never used in this one). Returns who they belonged to."""
    gone = [r["display"] or r["login"] for r in foreign_tokens()]
    for r in foreign_tokens():
        db.q("DELETE FROM mi_m365_token WHERE login=%s", (r["login"],))
    return gone


def disconnect(login: str) -> None:
    db.q("DELETE FROM mi_m365_token WHERE login=%s", (login,))


def granted(scopes_str: str | None) -> set[str]:
    """Scopes as Entra granted them, short names (Entra may answer https://graph.microsoft.com/X for X)."""
    return {x.rsplit("/", 1)[-1] for x in (scopes_str or "").split()}


def admin_consent_seen(need: list[str], try_refresh: bool = False) -> tuple[bool, str]:
    """Is admin consent visible in a stored connection? A token issued before the consent lacks the scopes; with
    try_refresh, the newest connection is refreshed asking for every scope, which picks up a consent given since."""
    rows = tokens()
    for r in rows:
        if set(need) <= granted(r["scopes"]):
            return True, r["display"] or r["login"]
    if try_refresh and rows:
        try:
            access_token(rows[0]["login"], force=True)
            r = next((x for x in tokens() if x["login"] == rows[0]["login"]), None)
            if r and set(need) <= granted(r["scopes"]):
                return True, r["display"] or r["login"]
        except Exception as exc:
            log.info("refresh to check admin consent failed: %s", exc)
    return False, ""


def status(login: str) -> dict:
    r = next((x for x in tokens() if x["login"] == login), None)
    if not r:
        other = next((x for x in foreign_tokens() if x["login"] == login), None)
        return {"connected": False, "mode": mode(),
                **({"note": f"connected earlier in {_issuer(other)} mode: connect again"} if other else {})}
    r = {k: r[k] for k in ("login", "upn", "display", "expires_at", "scopes", "source", "connected_at", "last_error")}
    sc = granted(r["scopes"])
    return {"connected": True, "mode": mode(), **r, "can_send": "ChannelMessage.Send" in sc,
            "can_read": READ_SCOPE in sc, "can_transcripts": TRANSCRIPT_SCOPE in sc}


def access_token(login: str, force: bool = False) -> str:
    r = next((x for x in tokens() if x["login"] == login), None)
    if not r:
        if any(x["login"] == login for x in foreign_tokens()):
            raise RuntimeError(f"{login} connected Microsoft 365 in {'live' if mode() == 'emulator' else 'emulator'} mode: "
                               "connect again in this mode")
        raise RuntimeError(f"{login} has not connected Microsoft 365")
    if not force and r["expires_at"] and r["expires_at"] > dt.datetime.now(dt.timezone.utc) and r["access_token"]:
        return runtime.decrypt(r["access_token"])
    if not r["refresh_token"]:
        raise RuntimeError(f"{login}'s Microsoft 365 session expired: connect again")
    have, want = granted(r["scopes"]), scopes()
    # ask for every scope the platform uses, so a consent given after this person connected (admin consent for
    # reading channels / transcripts) is picked up at the next refresh; if Entra refuses, ask for what they had
    tries = [" ".join(want)] + ([r["scopes"]] if r["scopes"] and not set(want) <= have else [])
    resp = None
    for scope in tries:
        data = {"grant_type": "refresh_token", "refresh_token": runtime.decrypt(r["refresh_token"]), "scope": scope}
        if mode() != "emulator":
            data.update(client_id=settings.entra_client_id, **_secret())
        with _client() as c:
            resp = c.post(f"{authority()}/oauth2/v2.0/token", data=data)
        if resp.status_code == 200:
            break
    if resp.status_code != 200:
        err = _aad_error(resp)
        db.q("UPDATE mi_m365_token SET last_error=%s WHERE login=%s", (err, login))
        raise RuntimeError(f"token refresh failed for {login}: {err}")
    tok = resp.json()
    exp = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=int(tok.get("expires_in", 3600)) - 60)
    db.q("UPDATE mi_m365_token SET access_token=%s, refresh_token=COALESCE(%s, refresh_token), expires_at=%s, "
         "scopes=COALESCE(NULLIF(%s,''), scopes), last_error=NULL WHERE login=%s",
         (runtime.encrypt(tok["access_token"]), runtime.encrypt(tok["refresh_token"]) if tok.get("refresh_token") else None,
          exp, tok.get("scope", ""), login))
    return tok["access_token"]


# ------------------------------------------------------------------ Graph calls
class GraphError(RuntimeError):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status


def _graph(method: str, login: str | None, path: str, access_token: str | None = None, **kw) -> Any:
    tok = access_token or globals()["access_token"](login)
    url = path if path.startswith("http") else graph_url() + path
    with _client() as c:
        r = c.request(method, url, headers={"Authorization": f"Bearer {tok}"}, **kw)
    if r.status_code >= 400:
        try:
            msg = r.json().get("error", {}).get("message", r.text[:200])
        except Exception:
            msg = r.text[:200]
        hint = " (admin consent for this permission is needed)" if r.status_code == 403 and "scope" in msg.lower() else ""
        raise GraphError(r.status_code, f"Graph {method} {path.split('?')[0]}: HTTP {r.status_code} {msg}{hint}")
    ctype = r.headers.get("content-type", "")
    return r.json() if "json" in ctype else r.text


def graph_get(login: str | None, path: str, **kw) -> Any:
    return _graph("GET", login, path, **kw)


def joined_teams(login: str) -> list[dict]:
    teams = graph_get(login, "/me/joinedTeams").get("value", [])
    out = []
    for t in teams:
        try:
            ch = graph_get(login, f"/teams/{t['id']}/channels").get("value", [])
        except GraphError:
            ch = []
        out.append({"id": t["id"], "name": t.get("displayName"),
                    "channels": [{"id": c["id"], "name": c.get("displayName"), "webUrl": c.get("webUrl")} for c in ch]})
    return out


# ------------------------------------------------------------------ links
def parse_channel_link(link: str) -> dict | None:
    """https://teams.microsoft.com/l/channel/<channelId>/<name>?groupId=<teamId>&tenantId=..."""
    try:
        u = urllib.parse.urlsplit(link.strip())
        parts = u.path.split("/")
        i = parts.index("channel")
        channel_id = urllib.parse.unquote(parts[i + 1])
        name = urllib.parse.unquote(parts[i + 2]) if len(parts) > i + 2 else ""
        qs = urllib.parse.parse_qs(u.query)
        team_id = qs.get("groupId", [""])[0]
        if channel_id and team_id:
            return {"team_id": team_id, "channel_id": channel_id, "channel_name": name, "web_url": link.strip(),
                    "tenant_id": qs.get("tenantId", [""])[0]}
    except (ValueError, IndexError):
        pass
    return None


def is_meeting_link(link: str) -> bool:
    return "/l/meetup-join/" in (link or "")


# ------------------------------------------------------------------ bindings
def bindings(incident: str) -> dict:
    rows = {r["purpose"]: r for r in db.q("SELECT * FROM mi_teams_binding WHERE incident=%s", (incident,))}
    meet = db.q1("SELECT * FROM mi_teams_meeting WHERE incident=%s", (incident,))
    return {"warroom": rows.get("warroom"), "exec": rows.get("exec"), "meeting": meet}


def bind(incident: str, purpose: str, link_or_ids: dict | str, source: str, by: str, poster: str | None = None) -> dict:
    b = parse_channel_link(link_or_ids) if isinstance(link_or_ids, str) else dict(link_or_ids)
    if not b:
        if isinstance(link_or_ids, str) and "/l/team/" in link_or_ids:
            raise ValueError("this is a link to the team, not to a channel: in Teams use … next to the channel → "
                             "Get link to channel")
        raise ValueError("not a Teams channel link (use 'Get link to channel' in Teams)")
    if source == "manual" and mode() == "emulator" and b.get("tenant_id") and b["tenant_id"] != EMULATOR_TENANT:
        raise ValueError("Microsoft 365 is in emulator mode, so this real Teams channel can't be reached (HTTP 404). "
                         "An admin sets Admin → Integrations → Microsoft Teams → Teams integration = live, then you connect "
                         "Microsoft 365 again and set the channel.")
    b.pop("tenant_id", None)
    db.q("INSERT INTO mi_teams_binding (incident, purpose, team_id, channel_id, team_name, channel_name, web_url, source, "
         "bound_by, poster_login, read_since) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now()) "
         "ON CONFLICT (incident, purpose) DO UPDATE SET team_id=EXCLUDED.team_id, channel_id=EXCLUDED.channel_id, "
         "team_name=EXCLUDED.team_name, channel_name=EXCLUDED.channel_name, web_url=EXCLUDED.web_url, "
         "source=EXCLUDED.source, bound_by=EXCLUDED.bound_by, poster_login=COALESCE(EXCLUDED.poster_login, "
         "mi_teams_binding.poster_login), bound_at=now(), read_error=NULL",
         (incident, purpose, b["team_id"], b["channel_id"], b.get("team_name"), b.get("channel_name"), b.get("web_url"),
          source, by, poster))
    events.emit(incident, by, "teams_bound", f"Teams {purpose} channel set ({source}): "
                f"{b.get('team_name') or ''} / {b.get('channel_name') or b['channel_id'][:24]}",
                actor_type="human" if source == "manual" else "system")
    return b


def bind_meeting(incident: str, join_url: str, source: str, by: str) -> None:
    db.q("INSERT INTO mi_teams_meeting (incident, join_url, source) VALUES (%s,%s,%s) ON CONFLICT (incident) DO UPDATE "
         "SET join_url=EXCLUDED.join_url, source=EXCLUDED.source, meeting_id=NULL, updated_at=now()",
         (incident, join_url.strip(), source))
    events.emit(incident, by, "teams_bound", f"War-room meeting set ({source})", actor_type="system")


def unbind(incident: str, purpose: str) -> None:
    if purpose == "meeting":
        db.q("DELETE FROM mi_teams_meeting WHERE incident=%s", (incident,))
    else:
        db.q("DELETE FROM mi_teams_binding WHERE incident=%s AND purpose=%s", (incident, purpose))


def bind_from_servicenow(incident: str, record: dict) -> list[str]:
    """ServiceNow (MIM + Teams integration) creates each MI's war-room channel with its scheduled meeting and writes
    both links onto the MI record. The exec channel is not created by ServiceNow: the MIM manager pastes it."""
    done = []
    for purpose, field in (("warroom", settings.m365_sn_field_warroom),):
        link = (record.get(field) or "").strip() if field else ""
        if link and not db.q1("SELECT 1 AS x FROM mi_teams_binding WHERE incident=%s AND purpose=%s AND source='manual'",
                              (incident, purpose)):
            cur = db.q1("SELECT web_url FROM mi_teams_binding WHERE incident=%s AND purpose=%s", (incident, purpose))
            if not cur or cur["web_url"] != link:
                try:
                    bind(incident, purpose, link, "servicenow", "ServiceNow")
                    done.append(purpose)
                except ValueError:
                    log.warning("%s: %s is not a Teams channel link", incident, field)
    link = (record.get(settings.m365_sn_field_meeting) or "").strip() if settings.m365_sn_field_meeting else ""
    if link and is_meeting_link(link):
        cur = db.q1("SELECT join_url FROM mi_teams_meeting WHERE incident=%s", (incident,))
        if not cur or cur["join_url"] != link:
            bind_meeting(incident, link, "servicenow", "ServiceNow")
            done.append("meeting")
    return done


_EMU_EXEC: dict = {}


def default_link(purpose: str) -> str:
    """Admin default; in emulator mode the emulator's standing "MI Exec Updates" channel stands in for the exec
    channel a MIM team keeps (so the demo shows exec posting without anyone pasting a link)."""
    v = {"warroom": settings.m365_default_warroom, "exec": settings.m365_default_exec}.get(purpose, "") or ""
    if v or purpose != "exec" or mode() != "emulator":
        return v
    if not _EMU_EXEC.get("link"):
        try:
            _EMU_EXEC["link"] = httpx.get(settings.graph_url.rstrip("/").removesuffix("/v1.0") + "/lab/exec-channel",
                                          timeout=3).json()["link"]
        except Exception:
            return ""
    return _EMU_EXEC["link"]


def bind_defaults(incident: str) -> None:
    for purpose, link in (("warroom", default_link("warroom")), ("exec", default_link("exec"))):
        if link and not db.q1("SELECT 1 AS x FROM mi_teams_binding WHERE incident=%s AND purpose=%s", (incident, purpose)):
            try:
                bind(incident, purpose, link, "default", "Admin default")
            except ValueError:
                pass


# ------------------------------------------------------------------ outbox (agent → channel)
def card_html(card: dict) -> str:
    """Our Adaptive-Card-ish dict (mi.clients.teams.card) → simple HTML for a Graph channel message."""
    try:
        body = card["attachments"][0]["content"]["body"]
        acts = card["attachments"][0]["content"].get("actions", [])
    except (KeyError, IndexError, TypeError):
        return html.escape(str(card))[:4000]
    out = ["<p><b>[MI Agent]</b></p>"]
    for b in body:
        if b.get("type") == "TextBlock":
            t = html.escape(b.get("text", ""))
            out.append(f"<p><b>{t}</b></p>" if b.get("weight") == "Bolder" else f"<p>{t}</p>")
        elif b.get("type") == "FactSet":
            out.append("<ul>" + "".join(f"<li><b>{html.escape(f['title'])}:</b> {html.escape(str(f['value']))}</li>"
                                        for f in b.get("facts", [])) + "</ul>")
    if acts:
        out.append("<p>" + " · ".join(f"<a href=\"{html.escape(a.get('url', ''))}\">{html.escape(a.get('title', ''))}</a>"
                                       for a in acts) + "</p>")
    return "".join(out)


def enqueue(incident: str | None, purpose: str, card: dict | None = None, text: str | None = None) -> None:
    h = runtime.brand(card_html(card) if card else f"<p><b>[MI Agent]</b> {html.escape(text or '')}</p>")
    db.q("INSERT INTO mi_teams_outbox (incident, purpose, html, card) VALUES (%s,%s,%s,%s)",
         (incident, purpose, h, db.j(card) if card else None))


TEAMS_MIRROR = {"finding", "hypothesis", "investigation_open", "action_executed", "verify", "change_created",
                "awaiting_manual", "manual_resolution", "step_skipped", "state_change"}


def mirror_text(incident: str, author: str, text: str, team: str = "") -> None:
    """Copy a war-room line to the MI's Teams war-room channel (if one is set)."""
    try:
        if mode() == "off" or not db.q1("SELECT 1 AS x FROM mi_teams_binding WHERE incident=%s AND purpose='warroom'",
                                        (incident,)):
            return
        db.q("INSERT INTO mi_teams_outbox (incident, purpose, html) VALUES (%s,'warroom',%s)",
             (incident, f"<p><b>[MI Agent]</b> <b>{html.escape(author)}</b>{(' · ' + html.escape(team)) if team else ''}: "
                        f"{html.escape(text)}</p>"))
    except Exception as exc:
        log.debug("mirror to Teams skipped: %s", exc)


def _poster(incident: str, binding: dict) -> str | None:
    """Whose token posts for this MI: who bound the channel, else the MI's owner, else the MIM manager who declared it,
    else any connected MIM manager."""
    own = db.q1("SELECT owner FROM mi_incident WHERE number=%s", (incident,)) or {}
    cands = [binding.get("poster_login"), own.get("owner"), binding.get("bound_by")]
    dec = db.q1("SELECT decided_by FROM mi_approval WHERE id=%s", (f"{incident}-declare",))
    if dec and dec["decided_by"]:
        cands.append(dec["decided_by"].split(" (")[0])
    tokens = {r["login"]: r for r in globals()["tokens"]()}
    by_display = {r["display"]: r["login"] for r in tokens.values() if r["display"]}
    for c in cands:
        if not c:
            continue
        login = c if c in tokens else by_display.get(c)
        if login and "ChannelMessage.Send" in (tokens[login]["scopes"] or ""):
            return login
    from mi import access
    for login, r in tokens.items():
        if "ChannelMessage.Send" in (r["scopes"] or "") and access.by_login(login)["role"] == "mim_manager":
            return login
    return None


def explain(err: str | None) -> str:
    """Turn a Graph/Teams error into what to do about it."""
    e = (err or "").lower()
    if not e:
        return ""
    if "no connected mim manager" in e or "no teams route" in e:
        return "Nobody who can post is connected: the MI owner or a MIM manager connects Microsoft 365 (profile menu), then Sync now."
    if "403" in e or "forbidden" in e:
        return ("Microsoft refused the post: the poster must be a member of that team and have consented to "
                "ChannelMessage.Send (connect Microsoft 365 again); a tenant policy may also block app posts.")
    if "404" in e or "not found" in e:
        if mode() == "emulator":
            return ("Not found in the built-in Teams EMULATOR: Microsoft 365 is in emulator mode, so a real channel can't be "
                    "reached. Set Admin → Integrations → Microsoft Teams → Teams integration = live, connect Microsoft 365 "
                    "again, and set the channel. (Diagnose checks every step.)")
        return ("Team or channel not found for the poster: check the link is 'Get link to channel' of that channel, the "
                "poster is a member, and signed in to the channel's tenant (Diagnose checks every step).")
    if "401" in e or "invalid_grant" in e or "expired" in e or "token" in e:
        return "The Microsoft 365 sign-in has expired: the poster connects Microsoft 365 again."
    if "429" in e or "throttl" in e:
        return "Microsoft is throttling: the platform retries automatically."
    return "See the error; Admin → Integrations → Microsoft Teams → Test & health checks the connection."


EMULATOR_TENANT = "00000000-0000-4000-8000-00000000c0de"


def _token_claims(login: str) -> dict:
    """Unverified claims of the poster's access token (only to compare tenant and user; Graph validates it)."""
    import base64
    import json as _json
    try:
        tok = access_token(login)
        part = tok.split(".")[1]
        return _json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except Exception:
        return {}


def diagnose(incident: str, purpose: str) -> list[dict]:
    """Why a post to this MI's channel fails: mode, tenant, team, membership, channel — checked one by one with the
    poster's own token. Each item: name, status ok|warn|fail, detail."""
    out: list[dict] = []
    b = db.q1("SELECT * FROM mi_teams_binding WHERE incident=%s AND purpose=%s", (incident, purpose))
    if not b:
        return [{"name": "Channel", "status": "fail", "detail": "no channel set for this MI"}]
    link_tenant = (parse_channel_link(b["web_url"]) or {}).get("tenant_id", "") if b.get("web_url") else ""
    if mode() == "emulator":
        if link_tenant and link_tenant != EMULATOR_TENANT:
            out.append({"name": "Microsoft 365 mode", "status": "fail",
                        "detail": "Microsoft 365 is in EMULATOR mode, but this is a link to a real Teams channel: posts go "
                                  "to the built-in emulator, which doesn't have it (HTTP 404). Set Admin → Integrations → "
                                  "Microsoft Teams → Teams integration = live (with your Entra app), then connect Microsoft 365 again."})
            return out
        out.append({"name": "Microsoft 365 mode", "status": "ok", "detail": "emulator (demo channels)"})
    else:
        out.append({"name": "Microsoft 365 mode", "status": "ok", "detail": "live (graph.microsoft.com)"})
    login = _poster(incident, b)
    if not login:
        out.append({"name": "Poster", "status": "fail", "detail": "nobody connected who can post (ChannelMessage.Send)"})
        return out
    claims = _token_claims(login)
    who = claims.get("upn") or claims.get("preferred_username") or login
    out.append({"name": "Poster", "status": "ok", "detail": f"{who} (signed in to tenant {claims.get('tid', '?')})"})
    if link_tenant and claims.get("tid") and link_tenant.lower() != claims["tid"].lower():
        out.append({"name": "Tenant", "status": "fail",
                    "detail": f"the channel belongs to tenant {link_tenant}, but {who} signed in to {claims['tid']}: "
                              "sign in with an account of the channel's tenant (or the Entra app's tenant is wrong)"})
        return out
    try:
        t = graph_get(login, f"/teams/{b['team_id']}")
        out.append({"name": "Team", "status": "ok", "detail": f"{t.get('displayName')} ({b['team_id']})"})
    except GraphError as e:
        out.append({"name": "Team", "status": "fail",
                    "detail": f"{e} — the groupId in the link is not a team this account can see (wrong link, deleted "
                              "team, a plain Microsoft 365 group without Teams, or not a member)"})
        return out
    try:
        mine = {x["id"] for x in graph_get(login, "/me/joinedTeams").get("value", [])}
        out.append({"name": "Membership", "status": "ok" if b["team_id"] in mine else "fail",
                    "detail": "member of the team" if b["team_id"] in mine else f"{who} is not a member of this team: add them in Teams"})
    except GraphError as e:
        out.append({"name": "Membership", "status": "warn", "detail": str(e)[:200]})
    try:
        ch = graph_get(login, f"/teams/{b['team_id']}/channels/{urllib.parse.quote(b['channel_id'], safe='')}")
        kind = ch.get("membershipType", "standard")
        out.append({"name": "Channel", "status": "ok" if kind == "standard" else "warn",
                    "detail": f"{ch.get('displayName')} · {kind}" + ("" if kind == "standard" else
                              " — for private/shared channels the poster must also be a member of the channel")})
    except GraphError as e:
        out.append({"name": "Channel", "status": "fail",
                    "detail": f"{e} — the channel id in the link isn't in this team (deleted, renamed with a new link, or the "
                              "link is of another channel): copy 'Get link to channel' again, or use Pick from my teams"})
    return out


def flush(limit: int = 30) -> dict:
    sent = failed = 0
    rows = db.q("SELECT * FROM mi_teams_outbox WHERE sent_at IS NULL AND attempts < 5 ORDER BY id LIMIT %s", (limit,))
    for r in rows:
        via, mid, err = None, None, None
        b = db.q1("SELECT * FROM mi_teams_binding WHERE incident=%s AND purpose=%s", (r["incident"], r["purpose"])) \
            if r["incident"] else None
        if b and mode() != "off":
            login = _poster(r["incident"], b)
            if login:
                try:
                    msg = _graph("POST", login, f"/teams/{b['team_id']}/channels/{b['channel_id']}/messages",
                                 json={"body": {"contentType": "html", "content": r["html"]}})
                    via, mid = f"graph as {login}", msg.get("id")
                except Exception as exc:
                    err = str(exc)[:400]
            else:
                err = "no connected MIM manager with Teams permission (Connect Microsoft 365)"
        if not via and r["card"]:
            from mi.clients import teams
            url = settings.teams_url_exec if r["purpose"] == "exec" else settings.teams_url_warroom
            if url:
                try:
                    teams.post_webhook(url, r["card"])
                    via = "workflows webhook"
                except Exception as exc:
                    err = ((err + " | ") if err else "") + str(exc)[:300]
        if via or (not b and not r["card"]):
            db.q("UPDATE mi_teams_outbox SET sent_at=now(), via=%s, message_id=%s, attempts=attempts+1, error=%s "
                 "WHERE id=%s", (via or "cockpit only", mid, err, r["id"]))
            sent += 1 if via else 0
        else:
            db.q("UPDATE mi_teams_outbox SET attempts=attempts+1, error=%s, sent_at=CASE WHEN attempts>=4 THEN now() "
                 "ELSE NULL END, via=CASE WHEN attempts>=4 THEN 'gave up' ELSE NULL END WHERE id=%s",
                 (err or "no Teams route (no channel set for this MI and no webhook)", r["id"]))
            failed += 1
    return {"sent": sent, "failed": failed}


# ------------------------------------------------------------------ pull: channel messages → war room
def _strip_html(h: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", h or ""))).strip()


def pull_messages(incident: str) -> int:
    if not getattr(settings, "m365_read_messages", False):
        return 0
    from mi import warroom
    n = 0
    for purpose in ("warroom",):
        b = db.q1("SELECT * FROM mi_teams_binding WHERE incident=%s AND purpose=%s", (incident, purpose))
        if not b:
            continue
        login = _poster(incident, b)
        if not login:
            continue
        try:
            msgs = graph_get(login, f"/teams/{b['team_id']}/channels/{b['channel_id']}/messages?$top=50").get("value", [])
        except Exception as exc:
            db.q("UPDATE mi_teams_binding SET read_error=%s WHERE incident=%s AND purpose=%s", (str(exc)[:300], incident, purpose))
            continue
        since = b["read_since"]
        posted = {r["message_id"] for r in db.q("SELECT message_id FROM mi_teams_outbox WHERE incident=%s AND "
                                                "message_id IS NOT NULL", (incident,))}
        newest = since
        for m in sorted(msgs, key=lambda x: x.get("createdDateTime", "")):
            ts = dt.datetime.fromisoformat(m["createdDateTime"].replace("Z", "+00:00"))
            raw = (m.get("body") or {}).get("content", "")
            join = re.search(r"https://teams\.microsoft\.com/l/meetup-join/[^\s\"'<>]+", raw)
            if join and purpose == "warroom" and not db.q1("SELECT 1 AS x FROM mi_teams_meeting WHERE incident=%s", (incident,)):
                bind_meeting(incident, html.unescape(join.group(0)), "channel", "war-room channel")   # the scheduled meeting's invite
            if (since and ts <= since) or m.get("id") in posted:
                continue
            text = _strip_html(raw)
            if not text or text.startswith("[MI Agent]"):
                continue
            u = (m.get("from") or {}).get("user") or {}
            who = u.get("displayName") or "Teams user"
            login, _how = cockpit_login(who, u.get("id"))
            if login:                                  # shown as the Cockpit person, e.g. for @mentions and ownership
                from mi import access
                d = access.by_login(login).get("display")
                who = d if d and d != login else who
            warroom.post(incident, who, "teams", text[:2000], team="Teams")
            n += 1
            newest = max(newest or ts, ts)
        db.q("UPDATE mi_teams_binding SET read_since=%s, read_error=NULL WHERE incident=%s AND purpose=%s",
             (newest or dt.datetime.now(dt.timezone.utc), incident, purpose))
    return n


# ------------------------------------------------------------------ transcripts
def parse_vtt(text: str) -> list[tuple[str, str, str]]:
    """WebVTT (Teams) or plain 'Name: text' lines → [(time, speaker, text)]."""
    out, ts = [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line == "WEBVTT" or line.isdigit():
            continue
        m = re.match(r"^(\d{2}:\d{2}:\d{2})[.,]\d{3}\s+-->", line)
        if m:
            ts = m.group(1)
            continue
        v = re.match(r"^<v\s+([^>]+)>(.*?)(</v>)?$", line)
        if v:
            out.append((ts, v.group(1).strip(), v.group(2).strip()))
            continue
        p = re.match(r"^([A-Z][\w .'\-]{1,40}):\s+(.+)$", line)
        if p:
            out.append((ts, p.group(1).strip(), p.group(2).strip()))
    return [x for x in out if x[2]]


def ingest_transcript(incident: str, content: str, source: str, name: str, by: str) -> dict:
    """Store a transcript and feed it, speaker turn by turn, through the Scribe into the war room."""
    from mi import warroom
    from mi.agents import scribe
    lines = parse_vtt(content)
    db.q("INSERT INTO mi_transcript (incident, source, name, content, lines, added_by) VALUES (%s,%s,%s,%s,%s,%s)",
         (incident, source, name, content[:500000], len(lines), by))
    turns: list[list] = []
    for ts, who, text in lines:            # merge consecutive lines of the same speaker
        if turns and turns[-1][1] == who:
            turns[-1][2] += " " + text
        else:
            turns.append([ts, who, text])
    captured = 0
    for ts, who, text in turns:
        tags = scribe.classify(text, incident)
        if not any(t in tags for t in ("decision", "action", "customer_impact", "hypothesis", "observation")):
            continue
        warroom.post(incident, who, "transcript", f"(war-room meeting {ts}) {text}"[:2000], team="War-room meeting")
        captured += 1
    events.emit(incident, "agent-scribe", "transcript_ingested",
                f"Transcript '{name}' ({source}): {len(lines)} lines, {len(turns)} speaker turns, {captured} captured "
                "for RCA and comms", payload={"lines": len(lines), "captured": captured})
    return {"lines": len(lines), "turns": len(turns), "captured": captured}


def pull_transcripts(incident: str) -> int:
    if not getattr(settings, "m365_read_transcripts", False):
        return 0
    m = db.q1("SELECT * FROM mi_teams_meeting WHERE incident=%s", (incident,))
    if not m:
        return 0
    b = db.q1("SELECT * FROM mi_teams_binding WHERE incident=%s AND purpose='warroom'", (incident,)) or {}
    login = _poster(incident, b) if b else None
    if not login:
        return 0
    try:
        mid = m["meeting_id"]
        if not mid:
            q = urllib.parse.quote(f"JoinWebUrl eq '{m['join_url']}'")
            found = graph_get(login, f"/me/onlineMeetings?$filter={q}").get("value", [])
            if not found:
                raise RuntimeError("meeting not found for this join link (the connected user must be the organizer "
                                   "or an attendee)")
            mid = found[0]["id"]
            db.q("UPDATE mi_teams_meeting SET meeting_id=%s WHERE incident=%s", (mid, incident))
        seen = set(m["seen_transcripts"] or [])
        n = 0
        for t in graph_get(login, f"/me/onlineMeetings/{mid}/transcripts").get("value", []):
            if t["id"] in seen:
                continue
            content = graph_get(login, f"/me/onlineMeetings/{mid}/transcripts/{t['id']}/content?$format=text/vtt")
            ingest_transcript(incident, content, "graph", f"bridge transcript {t.get('createdDateTime', '')[:16]}", login)
            seen.add(t["id"])
            n += 1
        db.q("UPDATE mi_teams_meeting SET seen_transcripts=%s, last_error=NULL, updated_at=now() WHERE incident=%s",
             (db.j(sorted(seen)), incident))
        return n
    except Exception as exc:
        db.q("UPDATE mi_teams_meeting SET last_error=%s, updated_at=now() WHERE incident=%s", (str(exc)[:300], incident))
        return 0


def sync() -> dict:
    """One pass: bindings from ServiceNow, send the outbox, read channels and transcripts for running MIs."""
    if mode() == "off":
        return {"mode": "off"}
    from mi.clients.servicenow import ServiceNow
    out = {"bound": 0, "pulled": 0, "transcripts": 0}
    active = db.q("SELECT number, sys_id FROM mi_incident WHERE mode='mi' AND NOT historical AND declared_at IS NOT NULL "
                  "AND (stage NOT IN ('RESOLVED','REJECTED') OR resolved_at > now() - interval '30 minutes')")
    fields = [f for f in (settings.m365_sn_field_warroom, settings.m365_sn_field_meeting) if f]
    for inc in active:
        if fields:
            try:
                rec = ServiceNow().find_one("incident", f"number={inc['number']}") or {}
                out["bound"] += len(bind_from_servicenow(inc["number"], rec))
            except Exception as exc:
                log.debug("SN teams fields: %s", exc)
        bind_defaults(inc["number"])
        out["pulled"] += pull_messages(inc["number"])
        out["transcripts"] += pull_transcripts(inc["number"])
    out.update(flush())
    return out


def overview(incident: str) -> dict:
    b = bindings(incident)
    ob = db.q("SELECT id, purpose, created_at, sent_at, via, attempts, error, left(regexp_replace(html, '<[^>]+>', ' ', 'g'), 140) "
              "AS preview FROM mi_teams_outbox WHERE incident=%s ORDER BY id DESC LIMIT 20", (incident,))
    tr = db.q("SELECT id, source, name, lines, added_by, created_at FROM mi_transcript WHERE incident=%s ORDER BY id DESC",
              (incident,))
    poster = _poster(incident, b["warroom"] or b["exec"] or {}) if (b["warroom"] or b["exec"]) else None
    for o in ob:
        o["hint"] = explain(o["error"]) if o.get("error") and (not o.get("via") or o["via"] in ("gave up",)) else ""
    return {"mode": mode(), "bindings": b, "outbox": ob, "transcripts": tr, "poster": poster,
            "read_messages": getattr(settings, "m365_read_messages", False),
            "read_transcripts": getattr(settings, "m365_read_transcripts", False),
            "sn_fields": {"warroom": settings.m365_sn_field_warroom, "meeting": settings.m365_sn_field_meeting},
            "default_exec": bool(settings.m365_default_exec)}
