"""Mail emulator: an SMTP server (port 2525) that keeps every message, and a web mailbox to read them (port 8025).
Stands in for your SMTP relay / Exchange Online in the demo; the Graph emulator hands /me/sendMail mail to it too.

  SMTP  :2525  (EHLO, optional AUTH LOGIN/PLAIN accepted, STARTTLS not offered)
  GET   /                  mailbox (newest first)       GET /messages        JSON list
  GET   /messages/{id}     one message (HTML part)      POST /reset          empty the mailbox
Run: uvicorn mi.mocks.mail_app:app --port 8025
"""
from __future__ import annotations

import datetime as dt
import email
import email.policy
import html
import os
import threading

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse

app = FastAPI(title="Mail emulator")
BOX: list[dict] = []
LOCK = threading.Lock()
_ctl = None


class Handler:
    async def handle_DATA(self, server, session, envelope):  # noqa: N802 (aiosmtpd API)
        msg = email.message_from_bytes(envelope.content, policy=email.policy.default)
        body_html = msg.get_body(("html",))
        body_text = msg.get_body(("plain",))
        atts = [{"name": p.get_filename(), "type": p.get_content_type(), "size": len(p.get_payload(decode=True) or b"")}
                for p in msg.iter_attachments()]
        with LOCK:
            BOX.append({"id": len(BOX) + 1, "received": dt.datetime.now(dt.timezone.utc).isoformat(),
                        "from": str(msg.get("From", envelope.mail_from)), "to": list(envelope.rcpt_tos),
                        "subject": str(msg.get("Subject", "")), "reply_to": str(msg.get("Reply-To", "")),
                        "html": body_html.get_content() if body_html else "",
                        "text": body_text.get_content() if body_text else "", "attachments": atts})
            del BOX[:-500]
        return "250 Message accepted"


class _Auth:
    async def __call__(self, server, session, envelope, mechanism, auth_data):
        from aiosmtpd.smtp import AuthResult
        return AuthResult(success=True)


@app.on_event("startup")
def start_smtp() -> None:
    global _ctl
    from aiosmtpd.controller import Controller
    _ctl = Controller(Handler(), hostname="0.0.0.0", port=int(os.environ.get("SMTP_PORT_LISTEN", "2525")),
                      authenticator=_Auth(), auth_require_tls=False)
    _ctl.start()


@app.on_event("shutdown")
def stop_smtp() -> None:
    if _ctl:
        _ctl.stop()


@app.get("/messages")
def messages() -> list[dict]:
    with LOCK:
        return [{k: v for k, v in m.items() if k not in ("html", "text")} for m in reversed(BOX)]


@app.get("/messages/{mid}", response_class=HTMLResponse)
def message(mid: int) -> str:
    with LOCK:
        m = next((x for x in BOX if x["id"] == mid), None)
    if not m:
        raise HTTPException(404, "no such message")
    return m["html"] or f"<pre>{html.escape(m['text'])}</pre>"


@app.post("/reset")
def reset() -> dict:
    with LOCK:
        BOX.clear()
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def mailbox() -> str:
    with LOCK:
        rows = list(reversed(BOX))
    e = html.escape
    items = "".join(
        f"<tr><td>{e(m['received'][11:19])}</td><td>{e(m['from'])}</td><td>{e(', '.join(m['to']))}</td>"
        f"<td><a href='/messages/{m['id']}' target='view'>{e(m['subject'])}</a></td>"
        f"<td>{e(', '.join(a['name'] or '' for a in m['attachments']))}</td></tr>" for m in rows) or \
        "<tr><td colspan=5>No mail yet.</td></tr>"
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Mail emulator</title><style>body{{font:14px system-ui;margin:0;display:grid;grid-template-rows:auto 1fr;height:100vh}}
header{{padding:10px 16px;background:#0f172a;color:#fff}}main{{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);min-height:0}}
@media(max-width:800px){{main{{grid-template-columns:1fr}}}}table{{width:100%;border-collapse:collapse;font-size:13px}}
td{{padding:6px 8px;border-bottom:1px solid #eee;vertical-align:top}}section{{overflow:auto}}iframe{{width:100%;height:100%;border:0;border-left:1px solid #ddd}}</style></head>
<body><header>Mail emulator · {len(rows)} message(s) · SMTP on port 2525</header><main><section><table>{items}</table></section>
<iframe name="view" title="Message"></iframe></main></body></html>"""
