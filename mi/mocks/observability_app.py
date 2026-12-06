"""Observability emulator: Dynatrace, AppDynamics and Splunk on one port, with the real paths and auth of each API.

The data is derived from the alerts the lab and scenarios raise (the OpsRamp emulator's alert table), so every source
tells the same story about the same incident, the way they would in a real estate where SolarWinds, CloudWatch,
Azure Monitor and ServiceNow ITOM data flow into OpsRamp and Dynatrace.

Dynatrace (Environment API v2), base URL  {OBS}/dynatrace   real: https://<env-id>.live.dynatrace.com
    GET  /api/v2/problems?from=now-2h&problemSelector=status("open")      Authorization: Api-Token <token>
    GET  /api/v2/entities?entitySelector=type("HOST")
AppDynamics (Controller REST), base URL  {OBS}/appd                       real: https://<account>.saas.appdynamics.com
    POST /controller/api/oauth/access_token  grant_type=client_credentials&client_id=<client>@<account>&client_secret=
    GET  /controller/rest/applications?output=JSON                         Authorization: Bearer <token>
    GET  /controller/rest/applications/{app}/problems/healthrule-violations?time-range-type=BEFORE_NOW&duration-in-mins=60&output=JSON
Splunk (REST API), base URL  {OBS}/splunk                                 real: https://<splunk>:8089
    POST /services/search/jobs  exec_mode=oneshot&output_mode=json&search=search ...   Authorization: Bearer <token>
    GET  /services/server/info?output_mode=json
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import secrets
import time

from fastapi import FastAPI, Form, Header, HTTPException, Request

from mi import db

app = FastAPI(title="Observability emulator (Dynatrace, AppDynamics, Splunk)")
TOKENS: dict[str, float] = {}


def _alerts(minutes: int = 120, open_only: bool = True) -> list[dict]:
    try:
        rows = db.q("SELECT data, updated_at FROM opsramp_alert WHERE updated_at > now() - make_interval(mins => %s) "
                    "ORDER BY updated_at", (minutes,))
    except Exception:
        return []
    out = []
    for r in rows:
        d = r["data"]
        if open_only and d.get("currentState") == "OK":
            continue
        out.append({**d, "_updated": r["updated_at"]})
    return out


def _ms(v) -> int:
    if isinstance(v, dt.datetime):
        return int(v.timestamp() * 1000)
    try:
        return int(dt.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp() * 1000)
    except Exception:
        return int(time.time() * 1000)


def _id(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:12].upper()


# ------------------------------------------------------------------ Dynatrace
def _dt_auth(authorization: str | None) -> None:
    if not authorization or not authorization.startswith("Api-Token ") or len(authorization) < 16:
        raise HTTPException(401, detail={"error": {"code": 401, "message": "Missing authorization parameter."}})


SEVERITY = {"CRITICAL": "AVAILABILITY", "WARNING": "PERFORMANCE"}


@app.get("/dynatrace/api/v2/problems")
def dt_problems(authorization: str | None = Header(None), problemSelector: str = "", pageSize: int = 50) -> dict:
    _dt_auth(authorization)
    by_app: dict[str, list[dict]] = {}
    for a in _alerts(open_only='status("open")' in problemSelector or not problemSelector):
        by_app.setdefault(a.get("app") or (a.get("resource") or {}).get("name", "unknown"), []).append(a)
    probs = []
    for app_name, als in by_app.items():
        crit = [a for a in als if a.get("currentState") == "CRITICAL"]
        root = (crit or als)[0]
        res = (root.get("resource") or {}).get("name", "")
        pid = _id("dt", app_name, str(root.get("id")))
        probs.append({
            "problemId": f"{pid}_V2", "displayId": f"P-{int(pid[:6], 16) % 100000:05d}",
            "title": root.get("subject", "Problem"), "status": "OPEN",
            "impactLevel": "APPLICATION" if app_name and app_name[0].isupper() else "INFRASTRUCTURE",
            "severityLevel": SEVERITY.get(root.get("currentState"), "ERROR"),
            "startTime": _ms(root.get("createdDate") or root["_updated"]), "endTime": -1,
            "rootCauseEntity": {"entityId": {"id": f"HOST-{_id('h', res)}", "type": "HOST"}, "name": res},
            "affectedEntities": [{"entityId": {"id": f"HOST-{_id('h', (a.get('resource') or {}).get('name', ''))}",
                                               "type": "HOST"}, "name": (a.get("resource") or {}).get("name", "")}
                                 for a in als][:10],
            "impactedEntities": [{"entityId": {"id": f"SERVICE-{_id('s', app_name)}", "type": "SERVICE"}, "name": app_name}],
            "evidenceDetails": {"totalCount": len(als), "details": [
                {"evidenceType": "EVENT", "displayName": a.get("subject"), "entity": {"name": (a.get("resource") or {}).get("name")},
                 "startTime": _ms(a.get("createdDate") or a["_updated"]), "rootCauseRelevant": a is root}
                for a in als][:10]},
            "managementZones": [{"name": (root.get("tags") or {}).get("lob", "Default")}],
        })
    return {"totalCount": len(probs), "pageSize": pageSize, "problems": probs[:pageSize]}


@app.get("/dynatrace/api/v2/entities")
def dt_entities(authorization: str | None = Header(None), entitySelector: str = "") -> dict:
    _dt_auth(authorization)
    names = sorted({(a.get("resource") or {}).get("name", "") for a in _alerts(720, open_only=False)} - {""})
    return {"totalCount": len(names), "entities": [{"entityId": f"HOST-{_id('h', n)}", "type": "HOST", "displayName": n}
                                                   for n in names]}


# ------------------------------------------------------------------ AppDynamics
@app.post("/appd/controller/api/oauth/access_token")
def appd_token(grant_type: str = Form(...), client_id: str = Form(...), client_secret: str = Form(...)) -> dict:
    if grant_type != "client_credentials" or "@" not in client_id or not client_secret:
        raise HTTPException(401, "invalid client: client_id must be <api-client>@<account>")
    tok = secrets.token_urlsafe(24)
    TOKENS[tok] = time.time() + 300
    return {"access_token": tok, "expires_in": 300}


def _appd_auth(authorization: str | None) -> None:
    tok = (authorization or "").removeprefix("Bearer ").strip()
    if TOKENS.get(tok, 0) < time.time():
        raise HTTPException(401, "HTTP 401 Unauthorized")


def _apps() -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for a in _alerts(720, open_only=False):
        if a.get("app") and a["app"][0].isupper():
            out.setdefault(a["app"], []).append(a)
    return out


@app.get("/appd/controller/rest/applications")
def appd_apps(authorization: str | None = Header(None), output: str = "JSON") -> list[dict]:
    _appd_auth(authorization)
    return [{"id": int(_id("app", n)[:6], 16) % 10000, "name": n, "description": ""} for n in sorted(_apps())]


@app.get("/appd/controller/rest/applications/{app_name:path}/problems/healthrule-violations")
def appd_violations(app_name: str, authorization: str | None = Header(None), output: str = "JSON") -> list[dict]:
    _appd_auth(authorization)
    als = [a for a in _alerts(120) if a.get("app") == app_name]
    return [{"id": int(_id("v", str(a.get("id")))[:7], 16), "name": (a.get("tags") or {}).get("rule") or a.get("subject"),
             "severity": "CRITICAL" if a.get("currentState") == "CRITICAL" else "WARNING", "incidentStatus": "OPEN",
             "startTimeInMillis": _ms(a.get("createdDate") or a["_updated"]),
             "affectedEntityDefinition": {"entityType": "APPLICATION_COMPONENT_NODE",
                                          "name": (a.get("resource") or {}).get("name", "")},
             "description": a.get("description") or a.get("subject"),
             "deepLinkUrl": f"/controller/#/location=APP_INCIDENT_DETAIL&incident={a.get('id')}"} for a in als]


# ------------------------------------------------------------------ Splunk
def _splunk_auth(authorization: str | None) -> None:
    if not authorization or not (authorization.startswith("Bearer ") or authorization.startswith("Splunk ")
                                 or authorization.startswith("Basic ")):
        raise HTTPException(401, detail={"messages": [{"type": "WARN", "text": "call not properly authenticated"}]})


@app.get("/splunk/services/server/info")
def splunk_info(authorization: str | None = Header(None), output_mode: str = "json") -> dict:
    _splunk_auth(authorization)
    return {"entry": [{"name": "server-info", "content": {"version": "9.3.2", "serverName": "splunk-emulator"}}]}


LOG_TEMPLATES = ["ERROR {rule} {res}: {desc}", "WARN  {res} retrying after: {desc}", "ERROR request failed on {res} ({rule})"]


@app.post("/splunk/services/search/jobs")
async def splunk_search(request: Request, authorization: str | None = Header(None)) -> dict:
    """oneshot search: understands host=<name>, app=<service>, keywords and `| head N`."""
    _splunk_auth(authorization)
    form = await request.form()
    if form.get("exec_mode") != "oneshot":
        raise HTTPException(400, "the emulator supports exec_mode=oneshot only")
    q = str(form.get("search", ""))
    host = re.search(r'host="?([\w.\-]+)"?', q)
    app_m = re.search(r'app="([^"]+)"', q)
    head = re.search(r"\|\s*head\s+(\d+)", q)
    words = [w for w in re.findall(r"\b[A-Za-z]{4,}\b", re.sub(r'\w+="[^"]*"|\w+=\S+|\|.*', "", q))
             if w.lower() not in ("search", "index", "sourcetype", "earliest", "latest")]
    out = []
    for a in _alerts(120):
        res = (a.get("resource") or {}).get("name", "")
        if host and host.group(1) != res:
            continue
        if app_m and app_m.group(1) != a.get("app"):
            continue
        for i, t in enumerate(LOG_TEMPLATES):
            line = t.format(rule=(a.get("tags") or {}).get("rule", ""), res=res, desc=a.get("description") or a.get("subject"))
            if words and not any(w.lower() in line.lower() for w in words):
                continue
            ts = dt.datetime.fromtimestamp(_ms(a.get("createdDate") or a["_updated"]) / 1000 + i * 7, dt.timezone.utc)
            out.append({"_time": ts.isoformat(), "host": res, "source": f"/var/log/{res}/app.log",
                        "sourcetype": "app:log", "index": "main", "_raw": f"{ts.isoformat()} {line}"})
    out.sort(key=lambda r: r["_time"], reverse=True)
    return {"preview": False, "init_offset": 0, "messages": [], "results": out[: int(head.group(1)) if head else 50]}


@app.get("/healthz")
def health() -> dict:
    return {"ok": True, "emulates": ["Dynatrace API v2", "AppDynamics Controller REST", "Splunk REST"]}


# ------------------------------------------------------------------ OTLP collector emulator (/otlp)
# Accepts OTLP/HTTP protobuf (and JSON) on /otlp/v1/traces, /v1/metrics, /v1/logs like an OpenTelemetry Collector,
# keeps counters per service and the latest names, and shows them at GET /otlp — so the platform's own telemetry
# export can be seen working without a monitoring backend.
import threading as _th  # noqa: E402

from fastapi import Request as _Req  # noqa: E402
from fastapi.responses import HTMLResponse as _HTML, Response as _Resp  # noqa: E402

_OT: dict = {"traces": {}, "metrics": {}, "logs": {}, "recent": [], "requests": 0}
_OL = _th.Lock()


def _svc(resource) -> str:
    for a in resource.attributes:
        if a.key == "service.name":
            return a.value.string_value
    return "unknown"


@app.post("/otlp/v1/{signal}")
async def otlp(signal: str, request: _Req):
    if signal not in ("traces", "metrics", "logs"):
        return _Resp(status_code=404)
    raw = await request.body()
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    msg = {"traces": ExportTraceServiceRequest, "metrics": ExportMetricsServiceRequest, "logs": ExportLogsServiceRequest}[signal]()
    if "json" in (request.headers.get("content-type") or ""):
        from google.protobuf import json_format
        json_format.Parse(raw, msg)
    else:
        msg.ParseFromString(raw)
    names = []
    with _OL:
        _OT["requests"] += 1
        if signal == "traces":
            for rs in msg.resource_spans:
                s = _svc(rs.resource)
                for ss in rs.scope_spans:
                    _OT["traces"][s] = _OT["traces"].get(s, 0) + len(ss.spans)
                    names += [f"{s}: {sp.name}" for sp in ss.spans]
        elif signal == "metrics":
            for rm in msg.resource_metrics:
                s = _svc(rm.resource)
                for sm in rm.scope_metrics:
                    _OT["metrics"][s] = _OT["metrics"].get(s, 0) + len(sm.metrics)
                    names += [f"{s}: {m.name}" for m in sm.metrics]
        else:
            for rl in msg.resource_logs:
                s = _svc(rl.resource)
                for sl in rl.scope_logs:
                    _OT["logs"][s] = _OT["logs"].get(s, 0) + len(sl.log_records)
                    names += [f"{s}: {lr.body.string_value[:80]}" for lr in sl.log_records]
        _OT["recent"] = ([(signal, n) for n in names[:20]] + _OT["recent"])[:200]
    return _Resp(content=b"", media_type="application/x-protobuf")


@app.get("/otlp/stats")
def otlp_stats() -> dict:
    with _OL:
        return {k: (dict(v) if isinstance(v, dict) else v) for k, v in _OT.items() if k != "recent"} | {"recent": _OT["recent"][:50]}


@app.get("/otlp", response_class=_HTML)
def otlp_page() -> str:
    import html as _h
    st = otlp_stats()
    rows = "".join(f"<tr><td>{_h.escape(s)}</td><td>{st['traces'].get(s, 0)}</td><td>{st['metrics'].get(s, 0)}</td><td>{st['logs'].get(s, 0)}</td></tr>"
                   for s in sorted(set(st["traces"]) | set(st["metrics"]) | set(st["logs"])))
    rec = "".join(f"<li><b>{_h.escape(k)}</b> {_h.escape(n)}</li>" for k, n in st["recent"])
    return (f"<!DOCTYPE html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<meta http-equiv='refresh' content='10'><title>OTLP collector emulator</title><style>body{{font:14px system-ui;margin:20px}}"
            f"table{{border-collapse:collapse}}td,th{{padding:4px 10px;border-bottom:1px solid #ddd;text-align:left}}</style></head><body>"
            f"<h2>OTLP collector emulator</h2><p>{st['requests']} export request(s). Endpoint: <code>http://&lt;host&gt;:8700/otlp</code></p>"
            f"<table><tr><th>Service</th><th>Spans</th><th>Metric points</th><th>Log records</th></tr>{rows or '<tr><td colspan=4>Nothing received yet</td></tr>'}</table>"
            f"<h3>Latest</h3><ul>{rec}</ul></body></html>")
