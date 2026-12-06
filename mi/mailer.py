"""Outgoing e-mail for the MI Cockpit (RCA reports and other shares).

Two ways to send, chosen in Admin → Integrations → Email:
  smtp  - your relay or Exchange Online SMTP AUTH (the bundled mail emulator by default)
  graph - the sender's own Microsoft 365 mailbox through Microsoft Graph POST /me/sendMail (delegated Mail.Send)

Recipients are always checked against the allowed domains (Admin; empty = the domains of registered users), on
the server, whoever sends. Every message is logged in mi_email.
"""
from __future__ import annotations

import base64
import logging
import re
import smtplib
import ssl
import time
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from mi import db
from mi.config import settings

log = logging.getLogger("mi.mailer")

SQL = """
CREATE TABLE IF NOT EXISTS mi_email (
  id BIGSERIAL PRIMARY KEY,
  ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  incident TEXT,
  kind TEXT NOT NULL,
  sender TEXT NOT NULL,
  recipients JSONB NOT NULL,
  subject TEXT NOT NULL,
  via TEXT NOT NULL,
  status TEXT NOT NULL,
  error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS mi_email_incident ON mi_email (incident, ts);
"""

ADDR = re.compile(r"^[A-Za-z0-9._%+'-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,}$")


class MailError(Exception):
    pass


def registered_domains() -> list[str]:
    rows = db.q("SELECT DISTINCT lower(split_part(upn, '@', 2)) AS d FROM mi_user WHERE upn LIKE '%%@%%' AND enabled")
    return sorted(r["d"] for r in rows if r["d"])


def allowed_domains() -> list[str]:
    cfg = [d.strip().lower().lstrip("@") for d in (settings.email_allowed_domains or "").replace(";", ",").split(",")]
    cfg = [d for d in cfg if d]
    return cfg or registered_domains()


def domain_ok(addr: str, allowed: list[str]) -> bool:
    dom = addr.rsplit("@", 1)[-1].lower()
    return any(dom == a or (a.startswith("*.") and dom.endswith(a[1:])) for a in allowed)


def check_recipients(addrs: list[str]) -> list[str]:
    """Normalised, de-duplicated, valid and allowed — or MailError naming what is refused."""
    allowed = allowed_domains()
    out, bad, outside = [], [], []
    for a in addrs:
        a = (a or "").strip().strip("<>").lower()
        if not a:
            continue
        if not ADDR.match(a):
            bad.append(a)
        elif not domain_ok(a, allowed):
            outside.append(a)
        elif a not in out:
            out.append(a)
    if bad:
        raise MailError(f"Not an e-mail address: {', '.join(bad)}")
    if outside:
        raise MailError(f"Only addresses in {', '.join(allowed) or 'no allowed domain'} can receive reports; "
                        f"refused: {', '.join(outside)}")
    if not out:
        raise MailError("Add at least one recipient")
    if len(out) > 50:
        raise MailError("At most 50 recipients per message")
    return out


def _smtp_send(msg: EmailMessage) -> None:
    host, port, sec = settings.smtp_host, int(settings.smtp_port or 25), (settings.smtp_security or "none")
    ctx = ssl.create_default_context()
    try:
        from mi import runtime
        v = runtime.verify()
        if isinstance(v, str):
            ctx.load_verify_locations(v)
    except Exception:
        pass
    cls = smtplib.SMTP_SSL if sec == "ssl" else smtplib.SMTP
    kw = {"context": ctx} if sec == "ssl" else {}
    with cls(host, port, timeout=20, **kw) as s:
        s.ehlo()
        if sec == "starttls":
            s.starttls(context=ctx)
            s.ehlo()
        if settings.smtp_user:
            s.login(settings.smtp_user, settings.smtp_password or "")
        s.send_message(msg)


def _graph_send(login: str, to: list[str], subject: str, html: str, attachments: list[tuple[str, str, bytes]]) -> None:
    from mi import m365
    body = {"message": {"subject": subject, "body": {"contentType": "HTML", "content": html},
                        "toRecipients": [{"emailAddress": {"address": a}} for a in to],
                        "attachments": [{"@odata.type": "#microsoft.graph.fileAttachment", "name": n, "contentType": ct,
                                         "contentBytes": base64.b64encode(b).decode()} for n, ct, b in attachments]},
            "saveToSentItems": True}
    m365._graph("POST", login, "/me/sendMail", json=body)


def send(*, kind: str, incident: str | None, sender_login: str, sender_name: str, sender_upn: str | None,
         to: list[str], subject: str, html: str, text: str,
         attachments: list[tuple[str, str, bytes]] | None = None) -> dict:
    mode = (settings.email_mode or "off").lower()
    if mode == "off":
        raise MailError("E-mail is turned off (Admin → Integrations → Email)")
    to = check_recipients(to)
    attachments = attachments or []
    t0 = time.time()
    try:
        if mode == "graph":
            _graph_send(sender_login, to, subject, html, attachments)
            via = "graph"
        else:
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = formataddr((f"{sender_name} via {settings.email_from_name}", settings.email_from))
            if sender_upn and "@" in sender_upn:
                msg["Reply-To"] = sender_upn
            msg["To"] = ", ".join(to)
            msg["Message-ID"] = make_msgid(domain=settings.email_from.split("@")[-1] or None)
            msg.set_content(text)
            msg.add_alternative(html, subtype="html")
            for name, ctype, data in attachments:
                main, sub = ctype.split("/", 1)
                msg.add_attachment(data, maintype=main, subtype=sub, filename=name)
            _smtp_send(msg)
            via = f"smtp {settings.smtp_host}:{settings.smtp_port}"
    except MailError:
        raise
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"[:400]
        db.q1("INSERT INTO mi_email (incident, kind, sender, recipients, subject, via, status, error) "
              "VALUES (%s,%s,%s,%s,%s,%s,'failed',%s) RETURNING id", (incident, kind, sender_login, db.j(to), subject, mode, err))
        raise MailError(f"Could not send: {err}") from exc
    try:
        from mi import telemetry
        telemetry.add("emails", len(to), kind=kind, status="sent")
    except Exception:
        pass
    row = db.q1("INSERT INTO mi_email (incident, kind, sender, recipients, subject, via, status) "
                "VALUES (%s,%s,%s,%s,%s,%s,'sent') RETURNING id, ts", (incident, kind, sender_login, db.j(to), subject, via))
    return {"id": row["id"], "to": to, "via": via, "ms": int((time.time() - t0) * 1000)}


def history(incident: str) -> list[dict]:
    rows = db.q("SELECT id, ts, kind, sender, recipients, subject, via, status, error FROM mi_email WHERE incident=%s "
                "ORDER BY id DESC LIMIT 50", (incident,))
    for r in rows:
        r["ts"] = r["ts"].isoformat()
    return rows
