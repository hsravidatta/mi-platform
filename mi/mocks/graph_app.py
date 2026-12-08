"""Microsoft Graph + Entra ID token emulator for Teams in the demo (no tenant needed).

Implements the Graph calls the platform makes, with the same paths and permission checks as Microsoft Graph:
  POST /oauth2/v2.0/token                                   (emulator grant, refresh_token)
  GET  /v1.0/me, /v1.0/me/photo/$value, /v1.0/me/joinedTeams, /v1.0/teams/{id}/channels
  GET|POST /v1.0/teams/{id}/channels/{id}/messages          (Read needs ChannelMessage.Read.All, Send needs ChannelMessage.Send)
  GET  /v1.0/me/onlineMeetings?$filter=JoinWebUrl eq '...'  (OnlineMeetings.Read)
  GET  /v1.0/me/onlineMeetings/{id}/transcripts[/{tid}/content]   (OnlineMeetingTranscript.Read.All)
Admin-consent permissions are only granted if the emulator's consent page ticked them, so both paths can be shown.
Lab endpoints (/lab/...) let ServiceNow 'create' the MI's channels and let the scenario play people typing in Teams.
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import threading
import urllib.parse
import uuid

from fastapi import Body, FastAPI, Form, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from mi import avatar

app = FastAPI(title="Microsoft Graph emulator")
LOCK = threading.Lock()
TENANT = "00000000-0000-4000-8000-00000000c0de"
ADMIN_CONSENT = {"ChannelMessage.Read.All", "OnlineMeetingTranscript.Read.All"}
PEOPLE = {
    "priya.nair@northwind.example": "Priya Nair", "ryan.mitchell@northwind.example": "Ryan Mitchell",
    "maxwell.okafor@northwind.example": "Maxwell Okafor", "ravi.kumar@northwind.example": "Ravi Kumar",
    "rahul.iyer@northwind.example": "Rahul Iyer", "sofia.martins@northwind.example": "Sofia Martins",
    "kavya.rao@northwind.example": "Kavya Rao", "meera.pillai@northwind.example": "Meera Pillai",
}


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _cid() -> str:
    return f"19:{uuid.uuid4().hex}@thread.tacv2"


def _link(tid: str, cid: str, name: str) -> str:
    return (f"https://teams.microsoft.com/l/channel/{urllib.parse.quote(cid, safe='')}/{urllib.parse.quote(name)}"
            f"?groupId={tid}&tenantId={TENANT}")


def _seed() -> dict:
    t1, t2 = "6f1e2d3c-0000-4000-8000-00000000a001", "6f1e2d3c-0000-4000-8000-00000000a002"
    st = {"teams": {t1: {"name": "Major Incidents", "channels": {}}, t2: {"name": "IT Operations", "channels": {}}},
          "meetings": {}}
    for tid, names in ((t1, ["General"]), (t2, ["General", "MI Exec Updates"])):
        for n in names:          # standing channels keep fixed ids, so links to them survive an emulator restart
            cid = f"19:{tid[-4:]}-{n.lower().replace(' ', '-')}@thread.tacv2"
            st["teams"][tid]["channels"][cid] = {"name": n, "messages": []}
    return st


STATE = _seed()


# ------------------------------------------------------------------ tokens
def _tok(payload: dict) -> str:
    return "emu." + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")


def _read(tok: str) -> dict:
    try:
        raw = tok.split(".", 1)[1]
        return json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    except Exception:
        raise HTTPException(401, "invalid token")


@app.post("/oauth2/v2.0/token")
def token(grant_type: str = Form(...), upn: str = Form(""), scope: str = Form(""), consent: str = Form(""),
          refresh_token: str = Form("")) -> dict:
    if grant_type == "client_credentials":           # app-only (SharePoint search): application permissions
        p = {"upn": "app", "scp": ["Sites.Read.All", "Files.Read.All"], "app": True}
        return {"token_type": "Bearer", "expires_in": 3600, "access_token": _tok({**p, "kind": "access"})}
    if grant_type == "refresh_token":
        p = _read(refresh_token)
    elif grant_type == "urn:emulator":
        req = set(scope.split())
        granted = sorted((req - ADMIN_CONSENT) | (req & set(consent.split())))
        p = {"upn": upn.lower(), "scp": granted}
    else:
        raise HTTPException(400, "unsupported_grant_type (the emulator uses urn:emulator)")
    return {"token_type": "Bearer", "expires_in": 3600, "scope": " ".join(p["scp"]),
            "access_token": _tok({**p, "kind": "access"}), "refresh_token": _tok({**p, "kind": "refresh"})}


def _who(authorization: str, need: str | None = None) -> dict:
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "InvalidAuthenticationToken")
    p = _read(authorization[7:])
    if need and need not in p.get("scp", []):
        raise HTTPException(403, detail={"error": {"code": "Forbidden", "message":
                            f"Missing scope permissions on the request. API requires one of '{need}'."}})
    return p


@app.exception_handler(HTTPException)
async def graph_errors(request: Request, exc: HTTPException):
    body = exc.detail if isinstance(exc.detail, dict) else {"error": {"code": str(exc.status_code), "message": exc.detail}}
    return JSONResponse(body, status_code=exc.status_code)


# ------------------------------------------------------------------ Graph
@app.get("/v1.0/me")
def me(authorization: str = Header("")) -> dict:
    p = _who(authorization, "User.Read")
    return {"id": uuid.uuid5(uuid.NAMESPACE_DNS, p["upn"]).hex, "userPrincipalName": p["upn"], "mail": p["upn"],
            "displayName": PEOPLE.get(p["upn"]) or p["upn"].split("@")[0].replace(".", " ").title()}


@app.get("/v1.0/me/photo/$value")
def my_photo(authorization: str = Header("")) -> Response:
    """Profile photo (JPEG in Microsoft 365; a generated PNG of the initials here). User.Read is enough."""
    p = _who(authorization, "User.Read")
    if p["upn"].startswith("nophoto"):
        raise HTTPException(404, detail={"error": {"code": "ImageNotFound", "message": "Exception of type 'Microsoft.Fast.Profile.Core.Exception.ImageNotFoundException' was thrown."}})
    return Response(avatar.png(PEOPLE.get(p["upn"]) or p["upn"].split("@")[0], 160), media_type="image/png")


@app.get("/v1.0/me/joinedTeams")
def joined(authorization: str = Header("")) -> dict:
    _who(authorization, "Team.ReadBasic.All")
    return {"value": [{"id": tid, "displayName": t["name"]} for tid, t in STATE["teams"].items()]}


@app.get("/v1.0/teams/{tid}")
def team(tid: str, authorization: str = Header("")) -> dict:
    _who(authorization, "Team.ReadBasic.All")
    t = STATE["teams"].get(tid)
    if not t:
        raise HTTPException(404, {"error": {"code": "NotFound", "message": "No team found with Group Id " + tid}})
    return {"id": tid, "displayName": t["name"], "tenantId": TENANT}


@app.get("/v1.0/teams/{tid}/channels/{cid}")
def channel(tid: str, cid: str, authorization: str = Header("")) -> dict:
    _who(authorization, "Channel.ReadBasic.All")
    c = (STATE["teams"].get(tid) or {}).get("channels", {}).get(cid)
    if not c:
        raise HTTPException(404, {"error": {"code": "NotFound", "message": "Channel not found"}})
    return {"id": cid, "displayName": c["name"], "membershipType": "standard", "webUrl": _link(tid, cid, c["name"])}


@app.get("/v1.0/teams/{tid}/channels")
def channels(tid: str, authorization: str = Header("")) -> dict:
    _who(authorization, "Channel.ReadBasic.All")
    t = STATE["teams"].get(tid) or {}
    return {"value": [{"id": cid, "displayName": c["name"], "webUrl": _link(tid, cid, c["name"])}
                      for cid, c in t.get("channels", {}).items()]}


def _channel(tid: str, cid: str) -> dict:
    c = (STATE["teams"].get(tid) or {}).get("channels", {}).get(cid)
    if not c:
        raise HTTPException(404, "Channel not found")
    return c


@app.get("/v1.0/teams/{tid}/channels/{cid}/messages")
def list_messages(tid: str, cid: str, authorization: str = Header(""), top: int = 50) -> dict:
    _who(authorization, "ChannelMessage.Read.All")
    with LOCK:
        return {"value": list(reversed(_channel(tid, cid)["messages"]))[:top]}


@app.post("/v1.0/teams/{tid}/channels/{cid}/messages", status_code=201)
def send_message(tid: str, cid: str, body: dict = Body(...), authorization: str = Header("")) -> dict:
    p = _who(authorization, "ChannelMessage.Send")
    with LOCK:
        m = _msg(p["upn"], (body.get("body") or {}).get("content", ""), (body.get("body") or {}).get("contentType", "text"))
        _channel(tid, cid)["messages"].append(m)
    return m


@app.post("/v1.0/me/sendMail", status_code=202)
def send_mail(body: dict = Body(...), authorization: str = Header("")) -> None:
    """Graph sendMail (Mail.Send, delegated): the emulator relays the message to the mail emulator over SMTP."""
    import base64
    import os
    import smtplib
    from email.message import EmailMessage
    p = _who(authorization, "Mail.Send")
    m = body.get("message") or {}
    to = [r["emailAddress"]["address"] for r in m.get("toRecipients", [])]
    if not to:
        raise HTTPException(400, {"error": {"code": "ErrorInvalidRecipients", "message": "At least one recipient is required"}})
    em = EmailMessage()
    em["Subject"] = m.get("subject", "")
    em["From"] = p["upn"]
    em["To"] = ", ".join(to)
    b = m.get("body") or {}
    if (b.get("contentType") or "").lower() == "html":
        em.set_content("This message is HTML.")
        em.add_alternative(b.get("content", ""), subtype="html")
    else:
        em.set_content(b.get("content", ""))
    for a in m.get("attachments", []):
        main, sub = (a.get("contentType") or "application/octet-stream").split("/", 1)
        em.add_attachment(base64.b64decode(a.get("contentBytes", "")), maintype=main, subtype=sub, filename=a.get("name"))
    host, port = os.environ.get("MAIL_EMU_HOST", "localhost"), int(os.environ.get("MAIL_EMU_PORT", "2525"))
    with smtplib.SMTP(host, port, timeout=10) as s:
        s.send_message(em)


def _msg(upn: str, content: str, ctype: str = "text") -> dict:
    return {"id": str(int(dt.datetime.now().timestamp() * 1000)) + uuid.uuid4().hex[:4], "createdDateTime": _now(),
            "from": {"user": {"id": uuid.uuid5(uuid.NAMESPACE_DNS, upn).hex, "userPrincipalName": upn,
                              "displayName": PEOPLE.get(upn) or upn.split("@")[0].replace(".", " ").title()}},
            "body": {"contentType": ctype, "content": content}}


@app.get("/v1.0/me/onlineMeetings")
def find_meeting(request: Request, authorization: str = Header("")) -> dict:
    _who(authorization, "OnlineMeetings.Read")
    f = request.query_params.get("$filter", "")
    url = f.split("eq", 1)[-1].strip().strip("'") if "JoinWebUrl" in f else ""
    with LOCK:
        return {"value": [{"id": mid, "joinWebUrl": m["join_url"], "subject": m["subject"]}
                          for mid, m in STATE["meetings"].items() if m["join_url"] == url]}


@app.get("/v1.0/me/onlineMeetings/{mid}/transcripts")
def transcripts(mid: str, authorization: str = Header("")) -> dict:
    _who(authorization, "OnlineMeetingTranscript.Read.All")
    m = STATE["meetings"].get(mid) or {}
    return {"value": [{"id": t["id"], "createdDateTime": t["created"]} for t in m.get("transcripts", [])]}


@app.get("/v1.0/me/onlineMeetings/{mid}/transcripts/{tid}/content")
def transcript_content(mid: str, tid: str, authorization: str = Header("")) -> PlainTextResponse:
    _who(authorization, "OnlineMeetingTranscript.Read.All")
    m = STATE["meetings"].get(mid) or {}
    t = next((t for t in m.get("transcripts", []) if t["id"] == tid), None)
    if not t:
        raise HTTPException(404, "transcript not found")
    return PlainTextResponse(t["vtt"], media_type="text/vtt")


# ------------------------------------------------------------------ lab (demo staging)
@app.post("/lab/provision")
def provision(body: dict = Body(...)) -> dict:
    """What ServiceNow's Teams integration does when an MI is accepted: create the MI's war-room channel and schedule
    a meeting in it (a proper invite, posted in the channel). The exec channel is not created here."""
    inc, title = body["incident"], body.get("title", "")
    tid = next(iter(STATE["teams"]))
    with LOCK:
        cid, name = _cid(), f"{inc} War Room"
        mid = uuid.uuid4().hex
        join = f"https://teams.microsoft.com/l/meetup-join/19%3ameeting_{mid}%40thread.v2/0?context=%7b%22Tid%22%3a%22{TENANT}%22%7d"
        STATE["meetings"][mid] = {"join_url": join, "subject": f"{inc} war room", "transcripts": [], "channel": cid}
        STATE["teams"][tid]["channels"][cid] = {"name": name, "messages": [
            _msg("servicenow@northwind.example", f"Channel created by ServiceNow for {inc}: {title}"),
            _msg("servicenow@northwind.example", f'Meeting scheduled: {inc} war room. '
                                                 f'<a href="{join}">Join the meeting</a>')]}
    return {"warroom": _link(tid, cid, name), "meeting": join}


@app.get("/lab/exec-channel")
def exec_channel() -> dict:
    """The standing executive-leadership channel (created by the MIM team, not by ServiceNow)."""
    for tid, t in STATE["teams"].items():
        for cid, c in t["channels"].items():
            if c["name"] == "MI Exec Updates":
                return {"link": _link(tid, cid, c["name"])}
    raise HTTPException(404, "no exec channel")


@app.post("/lab/message")
def lab_message(body: dict = Body(...)) -> dict:
    """Someone types in a Teams channel (link or ids)."""
    from mi.m365 import parse_channel_link
    b = parse_channel_link(body["channel_link"]) if body.get("channel_link") else body
    upn = body.get("upn") or (body.get("from", "someone").lower().replace(" ", ".") + "@northwind.example")
    PEOPLE.setdefault(upn, body.get("from") or upn)
    with LOCK:
        m = _msg(upn, body["text"])
        _channel(b["team_id"], b["channel_id"])["messages"].append(m)
    return m


@app.post("/lab/transcript")
def lab_transcript(body: dict = Body(...)) -> dict:
    """Add a transcript to the meeting with this join URL: lines = [[hh:mm:ss, speaker, text], ...]."""
    with LOCK:
        mid = next((k for k, m in STATE["meetings"].items() if m["join_url"] == body["join_url"]), None)
        if not mid:
            raise HTTPException(404, "meeting not found")
        vtt = ["WEBVTT", ""]
        for i, (ts, who, text) in enumerate(body["lines"], 1):
            vtt += [str(i), f"{ts}.000 --> {ts}.900", f"<v {who}>{text}</v>", ""]
        STATE["meetings"][mid]["transcripts"].append({"id": uuid.uuid4().hex, "created": _now(), "vtt": "\n".join(vtt)})
    return {"ok": True, "meeting": mid}


@app.get("/lab/state")
def lab_state() -> dict:
    with LOCK:
        return {"teams": {tid: {"name": t["name"], "channels": {cid: {"name": c["name"], "messages": len(c["messages"]),
                                                                      "link": _link(tid, cid, c["name"])}
                                                                for cid, c in t["channels"].items()}}
                          for tid, t in STATE["teams"].items()},
                "meetings": {k: {"join_url": m["join_url"], "transcripts": len(m["transcripts"])}
                             for k, m in STATE["meetings"].items()}}


@app.post("/lab/reset")
def lab_reset() -> dict:
    global STATE
    with LOCK:
        STATE = _seed()
    return {"ok": True}


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


# ------------------------------------------------------------------ SharePoint (site "IT Operations") via Microsoft Search
SP_SITE = {"id": "northwind.sharepoint.com,5e1c0f6b-1d0b-4a8e-9a43-1f6c1e0d2b71,0f9c2b0e-7a1d-4c55-b3c9-8d0d3c1f2a64",
           "name": "ITOperations", "displayName": "IT Operations", "webUrl": "https://northwind.sharepoint.com/sites/ITOperations"}
SP_DRIVE = "b!aXRvcHMtZG9jcw"


def _sp_docs() -> list[dict]:
    from mi.mocks import corpus
    return corpus.SHAREPOINT


@app.get("/v1.0/sites/{site}")
def sp_site(site: str, authorization: str = Header("")) -> dict:
    _who(authorization, "Sites.Read.All")
    return SP_SITE


@app.post("/v1.0/search/query")
def sp_search(body: dict = Body(...), authorization: str = Header("")) -> dict:
    """Microsoft Search over the IT Operations document library (driveItem / listItem)."""
    p = _who(authorization)
    if not ({"Sites.Read.All", "Files.Read.All"} & set(p.get("scp", []))):
        raise HTTPException(403, detail={"error": {"code": "Forbidden", "message": "Requires Sites.Read.All or Files.Read.All"}})
    from mi.mocks import corpus
    out = []
    for req in body.get("requests") or []:
        if p.get("app") and not req.get("region"):
            raise HTTPException(400, detail={"error": {"code": "BadRequest", "message":
                                "Region is required when request with application permission."}})
        q = corpus.tokens(((req.get("query") or {}).get("queryString") or "").replace("*", ""))
        hits = []
        for d in _sp_docs():
            toks = corpus.tokens(f"{d['title']} {d['title']} {d['text']}")
            score = sum(toks.count(t) for t in set(q))
            if score:
                import re as _re
                sent = max(_re.split(r"(?<=[.!?])\s+", d["text"]), key=lambda s: len(set(q) & set(corpus.tokens(s))))
                hits.append((score, {"hitId": d["id"], "summary": sent[:280], "resource": {
                    "@odata.type": "#microsoft.graph.driveItem", "id": d["id"], "name": d["title"],
                    "webUrl": f"{SP_SITE['webUrl']}/Shared%20Documents/{urllib.parse.quote(d['title'])}",
                    "lastModifiedDateTime": d["updated"] + "T08:00:00Z",
                    "parentReference": {"siteId": SP_SITE["id"], "driveId": SP_DRIVE}}}))
        hits.sort(key=lambda x: -x[0])
        size = int(req.get("size") or 10)
        out.append({"searchTerms": q, "hitsContainers": [{"hits": [dict(h, rank=i + 1) for i, (_, h) in enumerate(hits[:size])],
                                                          "total": len(hits), "moreResultsAvailable": len(hits) > size}]})
    return {"value": out}


@app.get("/v1.0/drives/{drive}/items/{item}/content")
def sp_content(drive: str, item: str, authorization: str = Header("")):
    _who(authorization)
    d = next((x for x in _sp_docs() if x["id"] == item), None)
    if not d:
        raise HTTPException(404, "itemNotFound")
    return PlainTextResponse(d["text"])
