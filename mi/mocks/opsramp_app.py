"""OpsRamp emulator: the real v2 API paths used by the MI platform (subset).

POST /tenancy/auth/oauth/token                       client_credentials -> bearer token (7199 s)
POST /api/v2/tenants/{tenantId}/alert                create/update alert (dedup on subject+resource)
GET  /api/v2/tenants/{tenantId}/alerts/search        queryString: states:, startDate:, endDate:, resources:
GET  /api/v2/tenants/{tenantId}/alerts/{alertId}
Run: uvicorn mi.mocks.opsramp_app:app --port 8200
"""
from __future__ import annotations

import datetime as dt
import secrets
import uuid
from typing import Any

from fastapi import FastAPI, Form, Header, HTTPException

from mi import db
from mi.config import settings

app = FastAPI(title="OpsRamp emulator (v2 API subset)")
_TOKENS: dict[str, float] = {}


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _auth(authorization: str | None) -> None:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "missing bearer token")
    tok = authorization.split(" ", 1)[1]
    if _TOKENS.get(tok, 0) < _now().timestamp():
        raise HTTPException(401, "invalid or expired token")


@app.post("/tenancy/auth/oauth/token")
def token(grant_type: str = Form(...), client_id: str = Form(...), client_secret: str = Form(...)) -> dict:
    if grant_type != "client_credentials":
        raise HTTPException(400, "unsupported grant_type")
    if (client_id, client_secret) != (settings.opsramp_client_id, settings.opsramp_client_secret):
        raise HTTPException(401, "invalid client")
    tok = secrets.token_urlsafe(24)
    _TOKENS[tok] = _now().timestamp() + 7199
    return {"access_token": tok, "token_type": "bearer", "expires_in": 7199, "scope": "global:manage"}


def _parse_qs(query_string: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in filter(None, query_string.split("+")):
        k, _, v = part.partition(":")
        out[k.strip()] = v.strip()
    return out


@app.post("/api/v2/tenants/{tenant_id}/alert")
def create_alert(tenant_id: str, body: dict, authorization: str | None = Header(None)) -> dict:
    _auth(authorization)
    resource = (body.get("resource") or {}).get("name", "")
    subject = body.get("subject", "")
    rule = (body.get("tags") or {}).get("rule", subject)
    existing = db.q1("SELECT id, data FROM opsramp_alert WHERE tenant=%s AND data->>'_key'=%s "
                     "AND data->>'currentState' <> 'OK'", (tenant_id, f"{rule}|{resource}"))
    now = _now().isoformat()
    if existing:
        data = existing["data"]
        data.update({k: v for k, v in body.items() if k != "id"})
        data["repeatCount"] = int(data.get("repeatCount", 1)) + (0 if body.get("currentState") == "OK" else 1)
        data["updatedTime"] = now
        if body.get("currentState") == "OK":
            data["clearedTime"] = now
        alert_id = existing["id"]
    else:
        if body.get("currentState") == "OK":
            return {"status": "ignored", "reason": "no open alert to clear"}
        alert_id = f"ALR-{uuid.uuid4().hex[:8]}"
        data = {**body, "id": alert_id, "_key": f"{rule}|{resource}", "createdDate": body.get("alertTime") or now,
                "updatedTime": now, "repeatCount": 1, "status": "OPEN"}
    db.q("INSERT INTO opsramp_alert (id, tenant, data, updated_at) VALUES (%s,%s,%s,now()) "
         "ON CONFLICT (id) DO UPDATE SET data=EXCLUDED.data, updated_at=now()", (alert_id, tenant_id, db.j(data)))
    return {"id": alert_id, "status": "created" if not existing else "updated"}


@app.get("/api/v2/tenants/{tenant_id}/alerts/search")
def search(tenant_id: str, queryString: str = "", pageNo: int = 1, pageSize: int = 100,
           sortName: str = "id", isDescendingOrder: bool = False,
           authorization: str | None = Header(None)) -> dict[str, Any]:
    _auth(authorization)
    f = _parse_qs(queryString)
    sql = "SELECT data, updated_at FROM opsramp_alert WHERE tenant=%s"
    params: list[Any] = [tenant_id]
    if "startDate" in f:
        sql += " AND updated_at > %s::timestamptz"
        params.append(f["startDate"].replace(" 0000", "+00:00"))
    if "endDate" in f:
        sql += " AND updated_at <= %s::timestamptz"
        params.append(f["endDate"].replace(" 0000", "+00:00"))
    if "states" in f:
        sql += " AND data->>'currentState' = ANY(%s)"
        params.append(f["states"].split(","))
    if "resources" in f:
        sql += " AND data->'resource'->>'name' = ANY(%s)"
        params.append(f["resources"].split(","))
    sql += " ORDER BY updated_at " + ("DESC" if isDescendingOrder else "ASC")
    rows = db.q(sql, tuple(params))
    total = len(rows)
    start = (pageNo - 1) * pageSize
    results = []
    for r in rows[start:start + pageSize]:
        d = {k: v for k, v in r["data"].items() if not k.startswith("_")}
        d["updatedTime"] = r["updated_at"].isoformat()
        results.append(d)
    return {"results": results, "totalResults": total, "pageNo": pageNo, "pageSize": pageSize,
            "nextPage": start + pageSize < total}


@app.get("/api/v2/tenants/{tenant_id}/alerts/{alert_id}")
def get_alert(tenant_id: str, alert_id: str, authorization: str | None = Header(None)) -> dict:
    _auth(authorization)
    row = db.q1("SELECT data FROM opsramp_alert WHERE tenant=%s AND id=%s", (tenant_id, alert_id))
    if not row:
        raise HTTPException(404, "alert not found")
    return {k: v for k, v in row["data"].items() if not k.startswith("_")}


@app.get("/healthz")
def health() -> dict:
    return {"ok": True, "emulates": "OpsRamp v2 API"}


@app.on_event("startup")
def _startup() -> None:
    db.init_schema()
