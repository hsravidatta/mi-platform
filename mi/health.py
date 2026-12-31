"""Connection tests (step-by-step diagnostics) and automatic health checks for every integration.

diagnose(id, overrides)  full test from Admin → Connections (can test unsaved values), returns each step
quick(id)                light read-only check run every HEALTH_INTERVAL_S by HealthCheckWorkflow
record(results)          stores history, tracks state changes, raises integration_down / integration_recovered
"""
from __future__ import annotations

import base64
import datetime as dt
import email.utils
import os
import socket
import ssl
import time
import urllib.parse
from contextlib import contextmanager
from typing import Any, Callable

import httpx

from mi import db, events, runtime
from mi.config import settings

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"


# ------------------------------------------------------------------ helpers
class Steps:
    def __init__(self) -> None:
        self.items: list[dict] = []

    def add(self, name: str, status: str, detail: str = "", ms: int | None = None, hint: str = "") -> str:
        self.items.append({"name": name, "status": status, "detail": detail, "ms": ms, "hint": hint})
        return status

    def result(self) -> dict:
        worst = FAIL if any(s["status"] == FAIL for s in self.items) else WARN if any(
            s["status"] == WARN for s in self.items) else OK
        return {"status": worst, "steps": self.items}


@contextmanager
def overridden(values: dict[str, Any]):
    """Temporarily apply unsaved form values (Test before Save). Secrets left blank keep the saved value."""
    saved = {}
    try:
        for k, v in (values or {}).items():
            d = runtime.BY_KEY.get(k)
            if not d or not d.attr or (d.kind == "secret" and not v):
                continue
            saved[d.attr] = getattr(settings, d.attr)
            setattr(settings, d.attr, runtime._cast(d, v))
        yield
    finally:
        for attr, v in saved.items():
            setattr(settings, attr, v)


def _proxy_for(url: str) -> str | None:
    host = urllib.parse.urlsplit(url).hostname or ""
    for n in (os.environ.get("NO_PROXY") or "").split(","):
        n = n.strip().lstrip(".")
        if n and (host == n or host.endswith("." + n)):
            return None
    scheme = urllib.parse.urlsplit(url).scheme
    return os.environ.get("HTTPS_PROXY" if scheme == "https" else "HTTP_PROXY") or None


def network_steps(st: Steps, url: str, label: str = "", allow_path: bool = False) -> bool:
    """URL → DNS → TCP/TLS (direct, unless a proxy is used). Returns False if the host is unreachable."""
    u = urllib.parse.urlsplit(url or "")
    if u.scheme not in ("http", "https") or not u.hostname:
        st.add(f"{label}URL", FAIL, f"'{url}' is not a valid http(s) URL")
        return False
    if u.path not in ("", "/") and not allow_path:
        st.add(f"{label}URL", WARN, f"has a path '{u.path}': use the base URL only")
    proxy = _proxy_for(url)
    if proxy:
        st.add(f"{label}Proxy", OK, f"calls go through {proxy}; DNS and TLS are checked by the proxy")
        return True
    port = u.port or (443 if u.scheme == "https" else 80)
    t = time.time()
    try:
        ip = socket.getaddrinfo(u.hostname, port, proto=socket.IPPROTO_TCP)[0][4][0]
        st.add(f"{label}DNS", OK, f"{u.hostname} → {ip}", int((time.time() - t) * 1000))
    except OSError as exc:
        st.add(f"{label}DNS", FAIL, f"cannot resolve {u.hostname}: {exc}", hint=(
            "From inside the container the corporate DNS or a proxy may be needed: set Admin → Network → HTTPS proxy"))
        return False
    t = time.time()
    try:
        with socket.create_connection((u.hostname, port), timeout=6) as sock:
            if u.scheme == "https":
                ctx = ssl.create_default_context(cafile=getattr(settings, "ca_bundle", "") or None)
                if not getattr(settings, "tls_verify", True):
                    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
                with ctx.wrap_socket(sock, server_hostname=u.hostname) as tls:
                    cert = tls.getpeercert() or {}
                    issuer = dict(x[0] for x in cert.get("issuer", [])).get("organizationName", "?")
                    exp = cert.get("notAfter")
                    days = (dt.datetime.strptime(exp, "%b %d %H:%M:%S %Y %Z") - dt.datetime.utcnow()).days if exp else None
                    st.add(f"{label}TLS", WARN if days is not None and days < 14 else OK,
                           f"{tls.version()}, issuer {issuer}" + (f", expires in {days} days" if days is not None else ""),
                           int((time.time() - t) * 1000))
            else:
                st.add(f"{label}TCP", OK, f"connected to port {port}", int((time.time() - t) * 1000))
    except ssl.SSLCertVerificationError as exc:
        st.add(f"{label}TLS", FAIL, f"certificate not trusted: {exc.verify_message}", hint=(
            "Corporate TLS inspection? Paste your root CA in Admin → Network → Extra CA certificates. "
            "(Postman often works because it uses the laptop's certificate store or has SSL verification off.)"))
        return False
    except (OSError, ssl.SSLError) as exc:
        st.add(f"{label}TCP/TLS", FAIL, f"cannot connect to {u.hostname}:{port}: {exc}", hint=(
            "Blocked by a firewall, or a proxy is required from this host: set Admin → Network → HTTPS proxy"))
        return False
    return True


def _client(**kw) -> httpx.Client:
    return httpx.Client(timeout=kw.pop("timeout", 12), verify=runtime.verify(), trust_env=True, **kw)


def net_hint(exc: Exception) -> str:
    n = type(exc).__name__
    if n == "ProxyError":
        return "The proxy refused or failed the request: ask for this host to be allowed, or check the proxy URL/credentials"
    if n in ("ConnectTimeout", "ConnectError"):
        return "No connection from this host: firewall, wrong URL, or a proxy is required (Admin → Network)"
    if n == "ReadTimeout":
        return "Connected but no answer in time: instance slow or waking up; raise the timeout or retry"
    if "SSL" in n or "certificate" in str(exc).lower():
        return "TLS problem: add your corporate CA in Admin → Network, or check the URL"
    return ""


def _ms(t: float) -> int:
    return int((time.time() - t) * 1000)


# ------------------------------------------------------------------ ServiceNow
def diag_servicenow(deep: bool = True) -> dict:
    from mi.clients.servicenow import explain
    st = Steps()
    url = settings.snow_url.rstrip("/")
    mode = settings.itsm_adapter
    st.add("Mode", OK, f"{mode} → {url}" + (" (built-in emulator)" if mode != "pdi" else ""))
    if mode == "pdi" and ".service-now.com" not in url:
        st.add("Instance URL", WARN, "doesn't look like https://<instance>.service-now.com")
    if not network_steps(st, url):
        return st.result()
    user = settings.snow_user
    if not user or not settings.snow_password:
        st.add("Credentials", FAIL, "user or password is empty")
        return st.result()
    with _client(base_url=url, auth=(user, settings.snow_password), headers={"Accept": "application/json"}) as c:
        t = time.time()
        try:
            r = c.get("/api/now/table/sys_user", params={"sysparm_query": f"user_name={user}", "sysparm_limit": 1,
                                                        "sysparm_fields": "user_name,time_zone,active,locked_out,"
                                                                          "web_service_access_only,sys_id"})
        except httpx.HTTPError as exc:
            st.add("Authenticate", FAIL, f"{type(exc).__name__}: {exc}", _ms(t), net_hint(exc))
            return st.result()
        if r.status_code >= 400 or "json" not in r.headers.get("content-type", "") or "hibernat" in r.text[:2000].lower():
            st.add("Authenticate", FAIL, explain(r), _ms(t))
            return st.result()
        rows = r.json().get("result", [])
        st.add("Authenticate", OK, f"signed in as {user} (Basic auth)", _ms(t))
        if r.headers.get("date"):
            skew = abs((email.utils.parsedate_to_datetime(r.headers["date"]) - dt.datetime.now(dt.timezone.utc)).total_seconds())
            st.add("Clock", WARN if skew > 120 else OK, f"instance clock differs by {int(skew)} s")
        if rows and mode == "pdi":
            tz = rows[0].get("time_zone") or "(system default)"
            st.add("User time zone", OK if tz in ("GMT", "UTC", "Etc/UTC") else WARN, tz,
                   hint="" if tz in ("GMT", "UTC", "Etc/UTC") else
                   "Set the integration user's Time zone to GMT so dates in work notes and queries line up")
        elif mode == "pdi":
            st.add("User record", WARN, "can't read its own sys_user record (fine, but time zone can't be checked)")
        t = time.time()
        r = c.get("/api/now/table/incident", params={"sysparm_limit": 1, "sysparm_fields": "number,major_incident_state"})
        if r.status_code >= 400:
            st.add("Read incidents", FAIL, explain(r), _ms(t))
            return st.result()
        st.add("Read incidents", OK, f"{r.headers.get('x-total-count', '?')} incidents visible", _ms(t))
        if not deep:
            return st.result()
        t = time.time()
        r = c.get("/api/now/table/incident", params={"sysparm_query": settings.snow_mi_query, "sysparm_limit": 50,
                                                      "sysparm_fields": "number,priority,major_incident_state",
                                                      "sysparm_display_value": "true"})
        if r.status_code >= 400:
            st.add("Major incidents query", FAIL, explain(r), _ms(t), hint="check 'Which incidents are major incidents'")
        else:
            rows = r.json().get("result", [])
            st.add("Major incidents query", OK, f"{len(rows)} open: " + (", ".join(
                f"{x.get('number')} ({x.get('major_incident_state') or 'P' + str(x.get('priority', '?'))[:1]})" for x in rows[:6])
                or "none right now"), _ms(t))
        for on, label, table, why in (
                (settings.snow_mod_change, "Module · Change Management", "change_request", "read change_request (itil or change_manager)"),
                (settings.snow_mod_problem, "Module · Problem Management", "problem", "read/create problem (problem_manager)"),
                (settings.snow_mod_itom, "Module · ITOM: CMDB", "cmdb_rel_ci", "read cmdb_ci and cmdb_rel_ci (cmdb_read)"),
                (settings.snow_mod_itom, "Module · ITOM: Event Management alerts", "em_alert", "read em_alert (evt_mgmt_user)")):
            if not on:
                st.add(label, OK, "off")
                continue
            t = time.time()
            r = c.get(f"/api/now/table/{table}", params={"sysparm_limit": 1, "sysparm_fields": "sys_id"})
            st.add(label, OK if r.status_code < 400 else FAIL,
                   f"{table} readable ({r.headers.get('x-total-count', '?')} records)" if r.status_code < 400 else explain(r),
                   _ms(t), hint="" if r.status_code < 400 else f"the integration user needs to {why}")
        st.items.append(check_numbers(c))
        from mi.api.cockpit import intake_status
        i = intake_status()
        st.add("MI intake agent", {"ok": OK, "stalled": WARN}.get(i["state"], FAIL),
               {"ok": f"polling: last read {i['age_s']} s ago, {i['open_mis']} open MI(s) at the last sweep",
                "stalled": f"last read {i['age_s']} s ago", "failing": i["error"] or "last read failed",
                "never": "has not polled yet"}[i["state"]],
               hint={"ok": "", "stalled": "is the worker running? (Agents page → Temporal workers)",
                     "failing": "it keeps retrying with back-off; fix the cause above",
                     "never": "press 'Start pollers' here (or on the host: docker compose exec api mi start-pollers)"}[i["state"]])
        if mode == "pdi":
            def field_exists(table: str, element: str) -> bool | None:
                rr = c.get("/api/now/table/sys_dictionary", params={
                    "sysparm_query": f"name={table}^element={element}", "sysparm_limit": 1, "sysparm_fields": "element"})
                return None if rr.status_code >= 400 else bool(rr.json().get("result"))
            for table, element, need, why in (
                    ("incident", "major_incident_state", FAIL, "activate the Major Incident Management plugin"),
                    ("task", "u_external_id", WARN, "add String field u_external_id on task (seed idempotency)"),
                    ("cmdb_ci", "u_external_id", WARN, "add String field u_external_id on cmdb_ci"),
                    ("problem", "u_open_actions", WARN, "add String field u_open_actions on problem")):
                ok = field_exists(table, element)
                st.add(f"Field {table}.{element}", OK if ok else (WARN if ok is None else need),
                       "present" if ok else ("can't read the dictionary (needs admin to check)" if ok is None else "missing"),
                       hint="" if ok else why)
            rr = c.get("/api/now/table/sys_user_has_role", params={
                "sysparm_query": f"user.user_name={user}", "sysparm_fields": "role.name", "sysparm_limit": 200})
            if rr.status_code < 400:
                roles = {x.get("role.name") for x in rr.json().get("result", [])}
                missing = [x for x in ("itil", "major_incident_manager") if x not in roles and "admin" not in roles]
                st.add("Roles", WARN if missing else OK, ", ".join(sorted(r for r in roles if r)[:8]) or "none visible",
                       hint=f"grant {', '.join(missing)}" if missing else "")
            rr = c.get("/api/now/table/change_request", params={"sysparm_limit": 1, "sysparm_fields": "number"})
            st.add("Change records (read)", OK if rr.status_code < 400 else WARN,
                   "readable" if rr.status_code < 400 else explain(rr),
                   hint="" if rr.status_code < 400 else "the Context agent and linked changes read change_request (itil)")
    return st.result()


def check_numbers(c=None, limit: int = 30) -> dict:
    """The incident numbers the Cockpit shows (and their parent links) against ServiceNow, read back by sys_id."""
    from mi import db
    from mi.clients.servicenow import explain
    t = time.time()
    rows = db.q("SELECT number, sys_id, parent FROM mi_incident WHERE NOT historical AND sys_id IS NOT NULL "
                "ORDER BY updated_at DESC LIMIT %s", (limit,))
    if not rows:
        return {"name": "Incident numbers match", "status": OK, "detail": "nothing to compare yet", "ms": _ms(t), "hint": ""}
    own = c is None
    if own:
        c = _snow_client()
    try:
        ids = ",".join(r["sys_id"] for r in rows)
        r = c.get("/api/now/table/incident", params={"sysparm_query": f"sys_idIN{ids}", "sysparm_limit": len(rows),
                                                      "sysparm_fields": "sys_id,number,parent_incident",
                                                      "sysparm_exclude_reference_link": "true"})
        if r.status_code >= 400:
            return {"name": "Incident numbers match", "status": WARN, "detail": explain(r), "ms": _ms(t), "hint": ""}
        sn = {x["sys_id"]: x for x in r.json().get("result", [])}
    finally:
        if own:
            c.close()
    missing = [x["number"] for x in rows if x["sys_id"] not in sn]
    wrong = [f"{x['number']} is {sn[x['sys_id']]['number']} in ServiceNow" for x in rows
             if x["sys_id"] in sn and sn[x["sys_id"]].get("number") != x["number"]]
    if wrong:
        return {"name": "Incident numbers match", "status": FAIL, "detail": "; ".join(wrong[:5]), "ms": _ms(t),
                "hint": "the Cockpit shows a different number than ServiceNow: report this as a bug"}
    if missing:
        return {"name": "Incident numbers match", "status": WARN, "ms": _ms(t),
                "detail": f"{len(rows) - len(missing)} match; not found in ServiceNow: {', '.join(missing[:6])}",
                "hint": "deleted in ServiceNow, or created on another instance before the URL changed"}
    return {"name": "Incident numbers match", "status": OK, "ms": _ms(t),
            "detail": f"all {len(rows)} incidents the Cockpit tracks have the same number in ServiceNow"}


def _snow_client() -> httpx.Client:
    from mi import runtime
    return httpx.Client(base_url=settings.snow_url.rstrip("/"), auth=(settings.snow_user, settings.snow_password),
                        timeout=settings.snow_timeout, verify=runtime.verify(), headers={"Accept": "application/json"})


def quick_servicenow() -> dict:
    return diag_servicenow(deep=False)


# ------------------------------------------------------------------ OpsRamp
def diag_opsramp(deep: bool = True) -> dict:
    st = Steps()
    url = settings.opsramp_url.rstrip("/")
    emulated = "api.opsramp.com" not in url
    st.add("Mode", OK, f"{'emulator' if emulated else 'OpsRamp'} → {url}, tenant {settings.opsramp_tenant}")
    if not network_steps(st, url):
        return st.result()
    with _client(base_url=url) as c:
        t = time.time()
        try:
            r = c.post("/tenancy/auth/oauth/token", data={"grant_type": "client_credentials",
                                                          "client_id": settings.opsramp_client_id,
                                                          "client_secret": settings.opsramp_client_secret})
        except httpx.HTTPError as exc:
            st.add("OAuth token", FAIL, f"{type(exc).__name__}: {exc}", _ms(t), net_hint(exc))
            return st.result()
        if r.status_code >= 400:
            st.add("OAuth token", FAIL, f"HTTP {r.status_code}: {r.text[:200]}", _ms(t), "check client ID/secret and tenant")
            return st.result()
        tok = r.json().get("access_token")
        st.add("OAuth token", OK, f"token issued, expires in {r.json().get('expires_in')} s", _ms(t))
        t = time.time()
        since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S 0000")
        r = c.get(f"/api/v2/tenants/{settings.opsramp_tenant}/alerts/search", headers={"Authorization": f"Bearer {tok}"},
                  params={"queryString": f"startDate:{since}", "pageSize": 1})
        st.add("alerts/search", OK if r.status_code < 400 else FAIL,
               f"{r.json().get('totalResults', '?')} alerts in 5 min" if r.status_code < 400 else f"HTTP {r.status_code}",
               _ms(t))
    return st.result()


# ------------------------------------------------------------------ Dynatrace / AppDynamics / Splunk
def _obs_mode(st: "Steps", url: str, product: str, hint: str = "") -> bool:
    emulated = any(h in url for h in ("localhost", "127.0.0.1", "mock-observability"))
    st.add("Mode", OK, f"{'emulator' if emulated else product} → {url}")
    return network_steps(st, url, allow_path=True)       # e.g. Dynatrace Managed: https://<host>/e/<environment-id>


def diag_dynatrace(deep: bool = True) -> dict:
    st = Steps()
    url = settings.dynatrace_url.rstrip("/")
    if not _obs_mode(st, url, "Dynatrace"):
        return st.result()
    from mi.clients.observability import Dynatrace
    t = time.time()
    try:
        p = Dynatrace().problems(120)
        st.add("Problems API (problems.read)", OK, f"{len(p)} open problem(s) in 2 h", _ms(t))
    except Exception as exc:
        st.add("Problems API (problems.read)", FAIL, str(exc)[:220], _ms(t), net_hint(exc) or
               "create an API token with problems.read and entities.read")
        return st.result()
    if deep:
        t = time.time()
        try:
            e = Dynatrace().entities()
            st.add("Entities API (entities.read)", OK, f"{len(e)} host entities", _ms(t))
        except Exception as exc:
            st.add("Entities API (entities.read)", WARN, str(exc)[:200], _ms(t), "add the entities.read scope to the token")
    return st.result()


def diag_appdynamics(deep: bool = True) -> dict:
    st = Steps()
    url = settings.appd_url.rstrip("/")
    if not _obs_mode(st, url, "AppDynamics"):
        return st.result()
    from mi.clients.observability import AppDynamics
    AppDynamics._tok.clear()
    t = time.time()
    try:
        AppDynamics()._token()
        st.add("OAuth token (API client)", OK, f"{settings.appd_client_id}@{settings.appd_account}", _ms(t))
    except Exception as exc:
        st.add("OAuth token (API client)", FAIL, str(exc)[:220], _ms(t), net_hint(exc) or
               "Administration → API Clients: create a client, generate a secret, give it a read-only role")
        return st.result()
    t = time.time()
    try:
        apps = AppDynamics().applications()
        st.add("Applications", OK, f"{len(apps)} application(s)", _ms(t))
        if deep and apps:
            t = time.time()
            v = AppDynamics().violations(apps[0]["name"], 60)
            st.add("Health-rule violations", OK, f"{len(v)} in 60 min on {apps[0]['name']}", _ms(t))
    except Exception as exc:
        st.add("Applications", FAIL, str(exc)[:220], _ms(t), "the API client's role needs read access to applications")
    return st.result()


def diag_splunk(deep: bool = True) -> dict:
    st = Steps()
    url = settings.splunk_url.rstrip("/")
    if not _obs_mode(st, url, "Splunk"):
        return st.result()
    if ":8089" not in url and "localhost" not in url and "mock-observability" not in url:
        st.add("Port", WARN, "the Splunk REST API normally listens on 8089", hint="use https://<splunk>:8089")
    from mi.clients.observability import Splunk
    t = time.time()
    try:
        info = Splunk().info()
        st.add("Authenticate (token)", OK, f"Splunk {info.get('version', '?')} · {info.get('serverName', '')}", _ms(t))
    except Exception as exc:
        st.add("Authenticate (token)", FAIL, str(exc)[:220], _ms(t), net_hint(exc) or "Settings → Tokens: create a token")
        return st.result()
    if deep:
        t = time.time()
        try:
            r = Splunk().search(f"index={settings.splunk_index} error", "-15m", 5)
            st.add(f"Search index={settings.splunk_index}", OK, f"{len(r)} matching event(s) in 15 min", _ms(t))
        except Exception as exc:
            st.add(f"Search index={settings.splunk_index}", FAIL, str(exc)[:220], _ms(t),
                   "the token's user needs the search capability and access to the index")
    return st.result()


# ------------------------------------------------------------------ e-mail
def diag_email(deep: bool = True) -> dict:
    st = Steps()
    mode = (settings.email_mode or "off").lower()
    if mode == "off":
        st.add("Mode", SKIP, "E-mail is off: reports can't be shared by e-mail")
        return {"status": SKIP, "steps": st.items}
    from mi import mailer
    try:
        doms = mailer.allowed_domains()
        st.add("Allowed recipient domains", OK if doms else FAIL,
               ", ".join(doms) + ("" if settings.email_allowed_domains else " (from registered users)") if doms else "none",
               hint="" if doms else "set the allowed domains, or give users an e-mail (UPN) in Admin → Users")
    except Exception as exc:
        st.add("Allowed recipient domains", FAIL, str(exc)[:200])
    if mode == "graph":
        from mi import m365
        n = sum(1 for r in m365.tokens() if "Mail.Send" in (r["scopes"] or ""))
        st.add("Senders with Mail.Send", OK if n else WARN, f"{n} person(s) connected with Mail.Send",
               hint="" if n else "each sender connects Microsoft 365 from the profile menu (consents to Mail.Send)")
        return st.result()
    import smtplib
    import socket
    host, port, sec = settings.smtp_host, int(settings.smtp_port or 25), settings.smtp_security or "none"
    t = time.time()
    try:
        socket.create_connection((host, port), timeout=6).close()
        st.add("TCP", OK, f"{host}:{port}", _ms(t))
    except Exception as exc:
        st.add("TCP", FAIL, f"{host}:{port}: {exc}", _ms(t), "check the host, the port and the firewall")
        return st.result()
    if not deep:
        return st.result()
    t = time.time()
    try:
        import ssl
        ctx = ssl.create_default_context()
        cls = smtplib.SMTP_SSL if sec == "ssl" else smtplib.SMTP
        with (cls(host, port, timeout=10, context=ctx) if sec == "ssl" else cls(host, port, timeout=10)) as s:
            code, banner = s.ehlo()
            st.add("EHLO", OK if code == 250 else FAIL, banner.decode(errors="replace").splitlines()[0][:120], _ms(t))
            if sec == "starttls":
                t = time.time()
                s.starttls(context=ctx)
                s.ehlo()
                st.add("STARTTLS", OK, "encrypted", _ms(t))
            elif sec == "none" and "localhost" not in host and "mock-mail" not in host:
                st.add("Encryption", WARN, "mail is sent unencrypted", hint="use STARTTLS (587) or SSL (465)")
            if settings.smtp_user:
                t = time.time()
                s.login(settings.smtp_user, settings.smtp_password or "")
                st.add("Authenticate", OK, settings.smtp_user, _ms(t))
            t = time.time()
            code, _ = s.mail(settings.email_from)
            st.add(f"Sender {settings.email_from}", OK if code == 250 else FAIL, f"MAIL FROM accepted ({code})", _ms(t),
                   "" if code == 250 else "the relay doesn't let this account send as this address")
            s.rset()
    except smtplib.SMTPAuthenticationError as exc:
        st.add("Authenticate", FAIL, str(exc)[:200], _ms(t), "for Exchange Online enable SMTP AUTH on the mailbox")
    except Exception as exc:
        st.add("SMTP", FAIL, f"{type(exc).__name__}: {exc}"[:220], _ms(t), net_hint(exc))
    return st.result()


# ------------------------------------------------------------------ OpenTelemetry
def diag_otel(deep: bool = True) -> dict:
    st = Steps()
    if not settings.otel_endpoint:
        st.add("Endpoint", SKIP if not settings.otel_enabled else FAIL, "no OTLP endpoint set")
        return st.result() if settings.otel_enabled else {"status": SKIP, "steps": st.items}
    if not network_steps(st, settings.otel_endpoint, allow_path=True):
        return st.result()
    if not deep and not settings.otel_enabled:
        return {"status": SKIP, "steps": st.items}
    from mi import telemetry
    r = telemetry.test()
    for x in r["steps"]:
        st.add(x["name"], x["status"], x.get("detail", ""), x.get("ms"))
    return st.result()


# ------------------------------------------------------------------ LiteLLM
def diag_litellm(deep: bool = True) -> dict:
    st = Steps()
    if settings.llm_mode == "rules":
        st.add("Mode", SKIP, "LLM mode is 'rules': no model calls are made (nothing to check)")
        return {"status": SKIP, "steps": st.items}
    url = (settings.litellm_url or "").rstrip("/")
    if not url:
        st.add("Base URL", FAIL, "LLM mode is not 'rules' but the LiteLLM base URL is empty")
        return st.result()
    if not network_steps(st, url):
        return st.result()
    with _client(base_url=url, headers={"Authorization": f"Bearer {settings.litellm_key}"} if settings.litellm_key else {}) as c:
        t = time.time()
        r = c.get("/v1/models")
        if r.status_code >= 400:
            st.add("/v1/models", FAIL, f"HTTP {r.status_code}: {r.text[:200]}", _ms(t),
                   "401 = wrong key; 404 = base URL should not include /v1")
            return st.result()
        names = {m.get("id") for m in r.json().get("data", [])}
        st.add("/v1/models", OK, f"{len(names)} models available", _ms(t))
        for alias in (settings.model_fast, settings.model_reasoning):
            st.add(f"Model '{alias}'", OK if alias in names else FAIL, "available" if alias in names else "not served",
                   hint="" if alias in names else "add it to model_list in your LiteLLM config, or change the alias")
        if deep and settings.model_fast in names:
            t = time.time()
            r = c.post("/v1/chat/completions", json={"model": settings.model_fast, "max_tokens": 5,
                                                     "messages": [{"role": "user", "content": "Reply with OK"}]})
            st.add("Test prompt (fast)", OK if r.status_code < 400 else FAIL,
                   "answered" if r.status_code < 400 else f"HTTP {r.status_code}: {r.text[:160]}", _ms(t))
    return st.result()


# ------------------------------------------------------------------ Teams
def _diag_teams_url(url: str, label: str, deep: bool, send: bool) -> dict:
    st = Steps()
    if not url:
        st.add(label, SKIP, "not configured: cards are only shown in the MI Cockpit")
        return {"status": SKIP, "steps": st.items}
    host = urllib.parse.urlsplit(url).hostname or ""
    st.add("URL", OK if any(h in host for h in ("logic.azure.com", "powerplatform.com", "office.com")) else WARN, host)
    if not network_steps(st, url, allow_path=True):       # a Workflows URL is a full URL (path + signature), not a base URL
        return st.result()
    if send:
        from mi.clients import teams
        t = time.time()
        try:
            teams.post_webhook(url, teams.card("✅ MI Cockpit connection test",
                                               text="If you can read this, the Workflows webhook works."))
            st.add("Send test card", OK, "posted", _ms(t))
        except Exception as exc:
            st.add("Send test card", FAIL, str(exc)[:300], _ms(t),
                   "Use Microsoft Teams (per-MI channels with the MIM manager's token) instead, or set the flow's "
                   "'Who can trigger' to Anyone" if "sign-in" in str(exc) else "the flow may be off or deleted")
    else:
        st.add("Send test card", SKIP, "use 'Send test card' to post a card to the channel")
    return st.result()


def diag_teams_warroom(deep: bool = True, send: bool = False) -> dict:
    return _diag_teams_url(settings.teams_url_warroom, "War-room channel", deep, send)


def diag_teams_exec(deep: bool = True, send: bool = False) -> dict:
    return _diag_teams_url(settings.teams_url_exec, "Exec channel", deep, send)


def diag_teams_outgoing(deep: bool = True) -> dict:
    """One outgoing webhook per Teams team, each with its own token: war-room team, exec team, or one team (older)."""
    st = Steps()
    pub = (settings.public_base_url or "").rstrip("/")
    public = pub.startswith("https://") and "localhost" not in pub
    hooks = (("War-room team", "teams_hmac_warroom", "/teams/outgoing/warroom", "full commands"),
             ("Exec team", "teams_hmac_exec", "/teams/outgoing/exec", "read-only: status, summary"),
             ("Single team (older setup)", "teams_hmac", "/teams/outgoing", "full commands"))
    two = bool(settings.teams_hmac_warroom or settings.teams_hmac_exec)
    for label, attr, path, what in hooks:
        token = getattr(settings, attr, "")
        if attr == "teams_hmac" and two and not token:
            continue                                   # the two-team setup is in use: the single URL is not needed
        if token:
            try:
                ok_b64 = len(base64.b64decode(token.strip(), validate=True)) > 0
            except Exception:
                ok_b64 = False
            st.add(f"{label}: token", OK if ok_b64 else FAIL, "set" if ok_b64 else "not a valid token (Teams shows a base64 text)",
                   hint="" if ok_b64 else "copy the security token again from the dialog Teams showed when the webhook was created")
        else:
            st.add(f"{label}: token", WARN if attr != "teams_hmac" else SKIP,
                   "not set: @MI messages from this team are refused" if attr != "teams_hmac" else "not set",
                   hint="in that team: Manage team → Apps → Create an outgoing webhook, then paste its security token here")
        st.add(f"{label}: callback URL", OK if public else WARN, f"{pub}{path} ({what})",
               hint="" if public else "Teams needs a public HTTPS address with a trusted certificate (Admin → public base URL)")
    n = len(settings.teams_approvers or {})
    linked = (db.q1("SELECT count(*) AS n FROM mi_aad_link") or {"n": 0})["n"]
    st.add("Teams people → Cockpit users", OK,
           f"{linked} matched by their Entra identity (signed in or connected once)"
           + (f" · {n} exception(s) in Teams name → Cockpit login" if n else " · no exceptions needed"),
           hint="people who sign in to the Cockpit with the Entra ID they use in Teams need no mapping")
    last = db.q1("SELECT ts FROM mi_event WHERE kind='teams_message' ORDER BY id DESC LIMIT 1")
    st.add("Last message from Teams", OK if last else SKIP, str(last["ts"])[:19] if last else "none yet")
    return st.result()


# ------------------------------------------------------------------ Microsoft 365 (delegated Graph)
def diag_m365(deep: bool = True) -> dict:
    from mi import m365
    st = Steps()
    mode = m365.mode()
    if mode == "off":
        st.add("Teams integration", SKIP, "off: only the Workflows webhook fallback is used")
        return {"status": SKIP, "steps": st.items}
    st.add("Mode", OK, f"{mode} · Graph {m365.graph_url()}")
    if mode == "live":
        for name, val in (("Entra app (tenant / client / secret)", settings.entra_tenant_id and settings.entra_client_id
                           and settings.entra_client_secret),):
            st.add(name, OK if val else FAIL, "set" if val else "missing: Admin → Sign-in (SSO)",
                   hint="" if val else "the same app registration is used for sign-in and Teams")
        st.add("Redirect URI to add in the app registration", OK, m365.redirect_uri(),
               hint="Authentication → Web → add this URI next to the sign-in one")
        st.add("Delegated permissions to add", OK, ", ".join(m365.scopes()),
               hint="ChannelMessage.Read.All and OnlineMeetingTranscript.Read.All need an admin to grant consent once")
        need_admin = [x for x in m365.scopes() if x in m365.ADMIN_CONSENT_SCOPES]
        if settings.m365_scopes_at_signin:
            st.add("Asked at Cockpit sign-in", OK, ", ".join(m365.scopes(admin_consent=False)),
                   hint=("never the admin-only ones (" + ", ".join(need_admin) + "): sign-in is not blocked while consent "
                         "is missing; if Entra still refuses, sign-in retries without Teams") if need_admin else "")
        if need_admin:
            granted, who = m365.admin_consent_seen(need_admin, try_refresh=deep)
            if granted:
                st.add("Admin consent", OK, f"granted: {', '.join(need_admin)} (in {who}'s connection)")
            else:
                st.add("Admin consent", WARN, f"not seen yet in any connection: {', '.join(need_admin)}",
                       hint="If an admin has not granted it: Entra admin center → App registrations → this app → API "
                            "permissions → Grant admin consent. If it is granted: the people who connected before it "
                            "connect Microsoft 365 again once (profile menu); until then they can post but not read")
        if not network_steps(st, "https://graph.microsoft.com"):
            return st.result()
    else:
        if not network_steps(st, m365.graph_url().removesuffix("/v1.0")):
            return st.result()
    rows = m365.tokens()                               # newest first; only tokens issued in this mode
    stale = m365.foreign_tokens()
    if stale:
        # left over from the other mode (e.g. connected while Teams ran on the emulator): never sent, never counted
        other = "emulator" if mode == "live" else "live"
        st.add(f"Old {other} connections (ignored)", SKIP,
               f"{len(stale)} from {other} mode, not used now: {', '.join(r['display'] or r['login'] for r in stale[:6])}",
               hint="nothing to fix: they connect again from their profile menu if they need Teams, or remove them")
        st.items[-1]["action"] = {"label": f"Remove {len(stale)}", "post": "/api/admin/m365/foreign",
                                  "confirm": f"Remove {len(stale)} old {other} connection(s)? They can connect again any time."}
    senders = [r for r in rows if "ChannelMessage.Send" in (r["scopes"] or "")]
    st.add("Connected people", OK if senders else WARN,
           f"{len(rows)} connected, {len(senders)} can post" + (": " + ", ".join(r["display"] or r["login"] for r in senders[:5]) if senders else ""),
           hint="" if senders else "a MIM manager clicks 'Connect Microsoft 365' (header menu or MI workspace → Teams)")
    errs = [r for r in rows if r["last_error"]]
    if errs:
        st.add("Token refresh", WARN, f"{errs[0]['display'] or errs[0]['login']}: {errs[0]['last_error'][:160]}",
               hint="that person connects again")
    if senders and deep:
        t = time.time()
        who = senders[0]["display"] or senders[0]["login"]
        try:
            me = m365.graph_get(senders[0]["login"], "/me")
            st.add("Graph /me with a stored token", OK, f"{me.get('displayName')} <{me.get('userPrincipalName')}> "
                   f"(token of {who}, connected {str(senders[0]['connected_at'])[:16]})", _ms(t))
            teams_ = m365.graph_get(senders[0]["login"], "/me/joinedTeams").get("value", [])
            st.add("Teams visible", OK, f"{len(teams_)} team(s)")
        except Exception as exc:
            st.add("Graph /me with a stored token", FAIL, f"token of {who}: {str(exc)[:220]}", _ms(t),
                   net_hint(exc) or f"{who} connects Microsoft 365 again (profile menu)")
    fails = db.q1("SELECT count(*) AS n, max(error) AS e FROM mi_teams_outbox WHERE error IS NOT NULL "
                  "AND created_at > now() - interval '1 hour'")
    if fails and fails["n"]:
        st.add("Posting (last hour)", WARN, f"{fails['n']} message(s) with errors: {(fails['e'] or '')[:160]}")
    return st.result()


# ------------------------------------------------------------------ Entra ID
def diag_entra(deep: bool = True) -> dict:
    st = Steps()
    if not settings.auth_entra_enabled:
        st.add("Entra ID sign-in", SKIP, "disabled (local accounts only)")
        if not settings.entra_tenant_id:
            return {"status": SKIP, "steps": st.items}
    tid, cid = settings.entra_tenant_id, settings.entra_client_id
    for name, val in (("Tenant ID", tid), ("Client ID", cid), ("Client secret", settings.entra_client_secret)):
        st.add(name, OK if val else FAIL, "set" if val else "missing")
    if not (tid and cid):
        return st.result()
    base = "https://login.microsoftonline.com"
    if not network_steps(st, base):
        return st.result()
    with _client() as c:
        t = time.time()
        r = c.get(f"{base}/{tid}/v2.0/.well-known/openid-configuration")
        st.add("OpenID discovery", OK if r.status_code == 200 else FAIL,
               r.json().get("issuer", "") if r.status_code == 200 else f"HTTP {r.status_code}: tenant not found?", _ms(t))
        if r.status_code != 200 or not settings.entra_client_secret:
            return st.result()
        t = time.time()
        r = c.post(f"{base}/{tid}/oauth2/v2.0/token", data={
            "grant_type": "client_credentials", "client_id": cid, "client_secret": settings.entra_client_secret,
            "scope": "https://graph.microsoft.com/.default"})
        if r.status_code == 200:
            st.add("Client ID + secret", OK, "accepted by Entra ID", _ms(t))
        else:
            err = r.json() if "json" in r.headers.get("content-type", "") else {}
            code = (err.get("error_codes") or [None])[0]
            why = {7000215: "the secret value is wrong (copy the Value, not the Secret ID)",
                   7000222: "the secret has expired: create a new one", 700016: "no app with this client ID in the tenant",
                   90002: "tenant not found"}.get(code, err.get("error_description", r.text)[:200])
            st.add("Client ID + secret", FAIL, f"AADSTS{code}: {why}" if code else why, _ms(t))
    st.add("Redirect URI to register", OK, f"{settings.public_base_url.rstrip('/')}/auth/entra/callback",
           hint="must match exactly in the app registration (platform: Web)")
    return st.result()


# ------------------------------------------------------------------ internal and A2A
def diag_agents(deep: bool = True) -> dict:
    from mi.agents import registry as agent_registry
    st = Steps()
    regs = [(a["id"], a["url"].rstrip("/")) for a in agent_registry.agents(include_disabled=False)]
    for lob, url in regs or settings.agent_urls.items():
        t = time.time()
        try:
            r = httpx.get(f"{url}/.well-known/agent-card.json", timeout=4)
            card = r.json() if r.status_code == 200 else {}
            st.add(f"{lob} agent", OK if r.status_code == 200 else FAIL,
                   f"{card.get('name', '')} v{card.get('version', '?')}" if card else f"HTTP {r.status_code}", _ms(t))
        except Exception as exc:
            st.add(f"{lob} agent", FAIL, f"{url}: {type(exc).__name__}", _ms(t))
    return st.result()


def diag_platform(deep: bool = True) -> dict:
    st = Steps()
    t = time.time()
    try:
        db.q1("SELECT 1 AS x")
        st.add("PostgreSQL", OK, "query ok", _ms(t))
    except Exception as exc:
        st.add("PostgreSQL", FAIL, str(exc)[:200], _ms(t))
    t = time.time()
    try:
        import redis
        redis.Redis.from_url(settings.redis_url, socket_timeout=3).ping()
        st.add("Redis", OK, "ping ok", _ms(t))
    except Exception as exc:
        st.add("Redis", FAIL, str(exc)[:200], _ms(t))
    for name, target in (("NATS", settings.nats_url), ("Temporal", settings.temporal_host)):
        hostport = target.split("://")[-1]
        host, _, port = hostport.rpartition(":")
        t = time.time()
        try:
            socket.create_connection((host, int(port)), timeout=3).close()
            st.add(name, OK, f"{hostport} reachable", _ms(t))
        except OSError as exc:
            st.add(name, FAIL, f"{hostport}: {exc}", _ms(t))
    last = db.q1("SELECT max(ts) AS ts FROM mi_health_check")
    if last and last["ts"]:
        age = (dt.datetime.now(dt.timezone.utc) - last["ts"]).total_seconds()
        st.add("Scheduled health checks", OK if age < 3 * settings.health_interval_s else WARN,
               f"last run {int(age)} s ago", hint="" if age < 3 * settings.health_interval_s else
               "the health-check workflow isn't running: is a worker up? (mi start-pollers starts it)")
    return st.result()


def diag_lab(deep: bool = True) -> dict:
    """Demo lab only (simulated SAP and Salesforce/CPI behind the scenarios); not an integration."""
    st = Steps()
    for name, url in (("SAP lab", settings.lab_sap_url), ("Salesforce + CPI lab", settings.lab_sfdc_url)):
        t = time.time()
        try:
            r = httpx.get(f"{url}/lab/status", timeout=4)
            st.add(name, OK if r.status_code == 200 else FAIL, f"HTTP {r.status_code}", _ms(t))
        except Exception as exc:
            st.add(name, FAIL, f"{url}: {type(exc).__name__}", _ms(t))
    return st.result()


# ------------------------------------------------------------------ TLS certificate
def _tls_targets() -> list[tuple[str, int, str]]:
    """Where to read the certificate people see: the public address first, then the in-cluster ingress (Kubernetes)
    or the nginx proxy (Docker Compose), asking for the public host name (SNI)."""
    pub = urllib.parse.urlparse(settings.public_base_url or "")
    host = pub.hostname or ""
    out = []
    if host and pub.scheme == "https":
        out.append((host, pub.port or 443, host))
    extra = os.environ.get("MI_TLS_CHECK_ADDR", "")          # host:port, when neither of the below fits
    if extra:
        h, _, p = extra.partition(":")
        out.append((h, int(p or 443), host or h))
    out += [("ingress-nginx-controller.ingress-nginx.svc.cluster.local", 443, host or "localhost"),
            ("nginx", 443, host or "localhost")]
    return out


def _read_cert(addr: str, port: int, sni: str) -> tuple[bytes, bool, str]:
    """The served certificate (DER), whether the default (public) CA list trusts it for sni, and why not."""
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    with socket.create_connection((addr, port), timeout=4) as sock, ctx.wrap_socket(sock, server_hostname=sni) as tls:
        der = tls.getpeercert(binary_form=True)
    why = ""
    try:
        with socket.create_connection((addr, port), timeout=4) as sock, \
                ssl.create_default_context().wrap_socket(sock, server_hostname=sni):
            pass
        trusted = True
    except ssl.SSLCertVerificationError as exc:
        trusted, why = False, exc.verify_message or str(exc)
    except Exception as exc:
        trusted, why = False, str(exc)
    return der, trusted, why


def diag_tls(deep: bool = True) -> dict:
    """The HTTPS certificate in front of the Cockpit: who issued it, names, expiry (amber < 30 days, red < 7)."""
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    st = Steps()
    pub = settings.public_base_url or ""
    if not pub.startswith("https://"):
        st.add("Public base URL", WARN, pub or "not set", hint="Admin → General → Public base URL: https://<your DNS name>")
    der = None
    for addr, port, sni in _tls_targets():
        t = time.time()
        try:
            der, trusted, why = _read_cert(addr, port, sni)
            st.add("Read from", OK, f"{addr}:{port} (as {sni})", _ms(t))
            break
        except Exception:
            continue
    if der is None:
        st.add("Certificate", WARN, "could not reach the HTTPS front door from here",
               hint="set MI_TLS_CHECK_ADDR=host:port for the address that serves the Cockpit")
        return st.result()
    c = x509.load_der_x509_certificate(der)
    cn = lambda n: ", ".join(a.value for a in n.get_attributes_for_oid(NameOID.COMMON_NAME)) or n.rfc4514_string()
    try:
        names = c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        sans = [str(v) for v in names.get_values_for_type(x509.DNSName)] + [str(v) for v in names.get_values_for_type(x509.IPAddress)]
    except x509.ExtensionNotFound:
        sans = []
    self_signed = c.issuer == c.subject
    st.add("Issued by", WARN if self_signed else OK, cn(c.issuer) + (" (self-signed)" if self_signed else ""),
           hint="install your certificate: make k8s-cert CERT=… KEY=… CHAIN=… HOST=…" if self_signed else "")
    st.add("Names", OK, ", ".join(sans[:8]) or cn(c.subject))
    host = urllib.parse.urlparse(pub).hostname
    if host and not self_signed:
        def covers(name: str) -> bool:
            return name == host or (name.startswith("*.") and host.split(".", 1)[-1] == name[2:])
        st.add(f"Covers {host}", OK if any(covers(n) for n in sans + [cn(c.subject)]) else FAIL,
               "yes" if any(covers(n) for n in sans + [cn(c.subject)]) else "no: browsers will refuse it",
               hint="" if any(covers(n) for n in sans) else "get a certificate for this name, or fix the public base URL")
    end = c.not_valid_after_utc
    days = (end - dt.datetime.now(dt.timezone.utc)).days
    st.add("Expires", FAIL if days < 7 else WARN if days < 30 else OK,
           f"{end:%d %b %Y} ({'expired' if days < 0 else f'{days} days left'})",
           hint="renew it, then run make k8s-cert again with the new files" if days < 30 else "")
    if not self_signed:
        st.add("Trusted by public CAs", OK if trusted else SKIP,
               "yes: Microsoft Teams can call the callback URLs" if trusted else
               f"no ({why[:80]}): fine for company browsers that trust your CA; Microsoft Teams cannot call "
               "/teams/outgoing/... with it")
    return st.result()


# ------------------------------------------------------------------ Kubernetes
def diag_cluster(deep: bool = True) -> dict:
    """Admin → Cluster in one line: services ready, nodes ready, pods not ready, shared volume on several nodes."""
    from mi import cluster
    st = Steps()
    if not cluster.in_cluster():
        st.add("Kubernetes", SKIP, "not running on Kubernetes")
        return {"status": SKIP, "steps": st.items}
    t = time.time()
    o = cluster.overview()
    st.add("API server", OK, f"{o.get('flavour')} {o.get('version') or '?'} · namespace {o['namespace']} · "
           f"{'production' if o.get('profile') == 'prod' else 'dev'} profile", _ms(t))
    r = o.get("readiness", [])
    gaps = [x["item"] for x in r if not x["ok"]]
    st.add("Production readiness", SKIP, f"{len(r) - len(gaps)}/{len(r)} in place"
           + (f"; open: {', '.join(gaps[:3])}{'…' if len(gaps) > 3 else ''}" if gaps else ""),
           hint="Admin → Cluster → Production readiness" + (" (expected in dev)" if o.get("profile") != "prod" else ""))
    for n in o["nodes"]:
        st.add(f"Node {n['name']}", OK if n["ready"] and not n["pressure"] else FAIL if not n["ready"] else WARN,
               ("ready" if n["ready"] else "NOT ready") + (f" · {', '.join(n['pressure'])}" if n["pressure"] else "")
               + (f" · {n['instance']}" if n["instance"] else ""))
    for d in o["deployments"]:
        down = d["desired"] > 0 and d["ready"] == 0
        st.add(f"Service {d['name']}", OK if d["ready"] >= d["desired"] else (WARN if d["tier"] == "lab" or not down else FAIL),
               f"{d['ready']}/{d['desired']} ready" + (f" · {d['restarts']} restarts" if d["restarts"] else ""),
               hint="Admin → Cluster: pod status, last restart reason and logs" if d["ready"] < d["desired"] else "")
    for v in o["volumes"]:
        if v["warn"]:
            st.add(f"Volume {v['name']}", WARN, v["warn"])
    for note in o["notes"]:
        st.add("Note", SKIP, note)
    return st.result()


# ------------------------------------------------------------------ registry
CONNECTORS: dict[str, dict] = {
    "servicenow": {"name": "ServiceNow", "group": "servicenow", "diag": diag_servicenow, "quick": quick_servicenow,
                   "critical": True},
    "opsramp": {"name": "OpsRamp", "group": "opsramp", "diag": diag_opsramp, "quick": lambda: diag_opsramp(False),
                "critical": True},
    "dynatrace": {"name": "Dynatrace", "group": "dynatrace", "diag": diag_dynatrace, "quick": lambda: diag_dynatrace(False),
                  "critical": False},
    "appdynamics": {"name": "AppDynamics", "group": "appdynamics", "diag": diag_appdynamics,
                    "quick": lambda: diag_appdynamics(False)},
    "splunk": {"name": "Splunk", "group": "splunk", "diag": diag_splunk, "quick": lambda: diag_splunk(False)},
    "otel": {"name": "OpenTelemetry export", "group": "telemetry", "diag": diag_otel, "quick": lambda: diag_otel(False)},
    "email": {"name": "E-mail", "group": "email", "diag": diag_email, "quick": lambda: diag_email(False)},
    "litellm": {"name": "LiteLLM", "group": "litellm", "diag": diag_litellm, "quick": lambda: diag_litellm(False)},
    "m365": {"name": "Microsoft Teams (per-MI channels)", "group": "teams", "diag": diag_m365,
             "quick": lambda: diag_m365(False), "critical": False},
    "teams_warroom": {"name": "Teams: war-room webhook (fallback)", "group": "teams", "diag": diag_teams_warroom,
                      "quick": lambda: diag_teams_warroom(False)},
    "teams_exec": {"name": "Teams: exec webhook (fallback)", "group": "teams", "diag": diag_teams_exec,
                   "quick": lambda: diag_teams_exec(False)},
    "teams_outgoing": {"name": "Teams: @MI outgoing webhook", "group": "teams", "diag": diag_teams_outgoing,
                       "quick": lambda: diag_teams_outgoing(False)},
    "cluster": {"name": "Kubernetes cluster", "group": "general", "diag": diag_cluster, "quick": lambda: diag_cluster(False),
                "critical": False},
    "tls": {"name": "TLS certificate (HTTPS)", "group": "general", "diag": diag_tls, "quick": lambda: diag_tls(False),
            "critical": False},
    "entra": {"name": "Microsoft Entra ID", "group": "signin", "diag": diag_entra, "quick": lambda: diag_entra(False)},
    "agents": {"name": "LOB agents (A2A)", "group": "agents", "diag": diag_agents, "quick": diag_agents, "critical": True},
    "platform": {"name": "Platform (Postgres, Redis, NATS, Temporal)", "group": "platform", "diag": diag_platform,
                 "quick": diag_platform, "critical": True},
    "lab": {"name": "Demo lab (SAP, Salesforce/CPI)", "group": "demo", "diag": diag_lab, "quick": diag_lab},
}


def _summary(res: dict) -> str:
    bad = [s for s in res["steps"] if s["status"] in (FAIL, WARN)]
    if not bad:
        steps = [x for x in res["steps"] if x["status"] == OK]
        if len(steps) > 2:
            return f"all {len(steps)} checks passed"
        last = res["steps"][-1] if res["steps"] else {}
        return last.get("detail", "ok")
    return "; ".join(f"{s['name']}: {s['detail']}" for s in bad[:2])


def run(cid: str, deep: bool = True, overrides: dict | None = None, **kw) -> dict:
    c = CONNECTORS[cid]
    t = time.time()
    with overridden(overrides or {}):
        try:
            fn: Callable = c["diag"] if deep else c["quick"]
            res = fn(**kw) if kw else fn()
        except Exception as exc:
            res = {"status": FAIL, "steps": [{"name": "Request failed", "status": FAIL,
                                              "detail": f"{type(exc).__name__}: {exc}", "ms": None, "hint": net_hint(exc)}]}
    res.update(connector=cid, name=c["name"], ms=_ms(t), message=_summary(res), checked_at=dt.datetime.now(dt.timezone.utc))
    return res


def run_all() -> list[dict]:
    return [run(cid, deep=False) for cid in CONNECTORS]


def record(results: list[dict]) -> list[dict]:
    """Store results; raise events when a connector goes down (after N failures) or recovers."""
    changes = []
    threshold = max(1, int(getattr(settings, "health_fail_threshold", 2)))
    for r in results:
        db.q("INSERT INTO mi_health_check (connector, status, latency_ms, message) VALUES (%s,%s,%s,%s)",
             (r["connector"], r["status"], r["ms"], r["message"][:500]))
        prev = db.q1("SELECT * FROM mi_health_state WHERE connector=%s", (r["connector"],))
        failures = (prev["failures"] + 1 if prev else 1) if r["status"] == FAIL else 0
        prev_status = prev["status"] if prev else None
        alerting_status = r["status"] if r["status"] != FAIL or failures >= threshold else (prev_status or OK)
        db.q("INSERT INTO mi_health_state (connector, status, since, last_ts, latency_ms, message, failures) "
             "VALUES (%s,%s,now(),now(),%s,%s,%s) ON CONFLICT (connector) DO UPDATE SET "
             "since = CASE WHEN mi_health_state.status = EXCLUDED.status THEN mi_health_state.since ELSE now() END, "
             "status=EXCLUDED.status, last_ts=now(), latency_ms=EXCLUDED.latency_ms, message=EXCLUDED.message, "
             "failures=EXCLUDED.failures", (r["connector"], alerting_status, r["ms"], r["message"][:500], failures))
        if prev_status and prev_status != alerting_status and FAIL in (prev_status, alerting_status):
            down = alerting_status == FAIL
            events.emit(None, "health-check", "integration_down" if down else "integration_recovered",
                        f"{r['name']} {'is DOWN' if down else 'recovered'}: {r['message'][:200]}",
                        payload={"connector": r["connector"], "critical": CONNECTORS[r["connector"]].get("critical", False)},
                        actor_type="system")
            changes.append({"connector": r["connector"], "down": down})
            if settings.health_notify_teams and r["connector"] not in ("teams_warroom", "platform"):
                try:
                    from mi.clients import teams
                    teams.post(teams.card(f"{'🔴' if down else '🟢'} Integration {'down' if down else 'recovered'}: "
                                          f"{r['name']}", text=r["message"][:300],
                                          actions=[("Open Admin → Health", f"{settings.public_base_url}/#/admin/health")]))
                except Exception:
                    pass
    return changes


def state() -> list[dict]:
    rows = {r["connector"]: r for r in db.q("SELECT * FROM mi_health_state")}
    hist = db.q("SELECT connector, status, ts, latency_ms FROM (SELECT *, row_number() OVER (PARTITION BY connector "
                "ORDER BY id DESC) AS rn FROM mi_health_check) x WHERE rn <= 30 ORDER BY connector, id")
    out = []
    for cid, c in CONNECTORS.items():
        s = rows.get(cid, {})
        out.append({"connector": cid, "name": c["name"], "group": c["group"], "critical": c.get("critical", False),
                    "status": s.get("status", "unknown"), "since": s.get("since"), "last_ts": s.get("last_ts"),
                    "latency_ms": s.get("latency_ms"), "message": s.get("message"), "failures": s.get("failures", 0),
                    "history": [{"status": h["status"], "ts": h["ts"], "ms": h["latency_ms"]} for h in hist
                                if h["connector"] == cid]})
    return out
