"""Salesforce org + SAP Integration Suite (Cloud Integration) lab emulator.

Salesforce paths: POST /services/oauth2/token, GET /services/data/v64.0/query?q=..., GET/PATCH /services/data/v64.0/sobjects/Order/{Id},
                  GET /services/data/v64.0/limits
CPI paths:        GET /api/v1/MessageProcessingLogs?$filter=Status eq 'FAILED'&$top=N
                  GET /api/v1/MessageProcessingLogs('{guid}')/ErrorInformation/$value
                  POST /api/v1/IntegrationRuntimeArtifacts('SFDC_Order_to_S4')/restart   (prototype convenience)
iFlow SFDC_Order_to_S4: every second, activated Salesforce orders without an SAP number are posted to
SAP OData API_SALES_ORDER_SRV; on success the SAP number is written back, on failure an MPL entry is FAILED.
Run: uvicorn mi.lab.sfdc_app:app --port 8400
"""
from __future__ import annotations

import asyncio
import datetime as dt
import secrets
import time
import uuid
from collections import deque

import httpx
from fastapi import FastAPI, Form, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest
from starlette.responses import Response

from mi.config import settings

app = FastAPI(title="Salesforce + SAP Integration Suite lab emulator")
API = "/services/data/v64.0"
IFLOW = "SFDC_Order_to_S4"
MPL_FAILED = Counter("cpi_messages_failed_total", "Failed CPI messages", ["iflow"])
BACKLOG = Gauge("sfdc_unsynced_orders", "Activated Salesforce orders without SAP number")


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


class State:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.orders: dict[str, dict] = {}
        self.mpl: deque[dict] = deque(maxlen=2000)
        self.seq = 100
        self.synced = 0

    def backlog(self) -> list[dict]:
        return [o for o in self.orders.values() if o["Status"] == "Activated" and not o["SAP_Order_Number__c"]]

    def failed_recent(self, window: float = 60) -> int:
        now = time.time()
        return sum(1 for m in self.mpl if m["Status"] == "FAILED" and now - m["_t"] <= window)


S = State()


def _auth(authorization: str | None) -> None:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "INVALID_SESSION_ID")


# ------------------------------------------------------------------ Salesforce
@app.post("/services/oauth2/token")
def sf_token(grant_type: str = Form("client_credentials")) -> dict:
    return {"access_token": secrets.token_urlsafe(24), "instance_url": settings.lab_sfdc_url,
            "token_type": "Bearer", "issued_at": str(int(time.time() * 1000))}


@app.get(f"{API}/query")
def sf_query(q: str, authorization: str | None = Header(None)) -> dict:
    _auth(authorization)
    rows = S.backlog() if "SAP_Order_Number__c=null" in q.replace(" ", "") else list(S.orders.values())
    if "COUNT()" in q.upper():
        return {"totalSize": len(rows), "done": True, "records": []}
    return {"totalSize": len(rows), "done": True,
            "records": [{"attributes": {"type": "Order"}, **o} for o in rows[:200]]}


@app.get(f"{API}/sobjects/Order/{{oid}}")
def sf_get(oid: str, authorization: str | None = Header(None)) -> dict:
    _auth(authorization)
    if oid not in S.orders:
        raise HTTPException(404, [{"errorCode": "NOT_FOUND"}])
    return S.orders[oid]


@app.get(f"{API}/limits")
def sf_limits(authorization: str | None = Header(None)) -> dict:
    _auth(authorization)
    return {"DailyApiRequests": {"Max": 1000000, "Remaining": 987654}}


# ------------------------------------------------------------------ CPI monitoring API (OData v2 style)
@app.get("/api/v1/MessageProcessingLogs")
def mpl(request: Request, authorization: str | None = Header(None)) -> dict:
    _auth(authorization)
    flt = request.query_params.get("$filter", "")
    top = int(request.query_params.get("$top", "50"))
    rows = [m for m in reversed(S.mpl) if "FAILED" not in flt or m["Status"] == "FAILED"]
    return {"d": {"results": [{k: v for k, v in m.items() if not k.startswith("_")} for m in rows[:top]],
                  "__count": str(len(rows))}}


@app.get("/api/v1/MessageProcessingLogs('{guid}')/ErrorInformation/$value")
def mpl_error(guid: str, authorization: str | None = Header(None)) -> PlainTextResponse:
    _auth(authorization)
    for m in S.mpl:
        if m["MessageGuid"] == guid:
            return PlainTextResponse(m.get("_error", ""))
    raise HTTPException(404, "not found")


@app.post("/api/v1/IntegrationRuntimeArtifacts('{artifact}')/restart")
def restart_iflow(artifact: str, authorization: str | None = Header(None)) -> dict:
    _auth(authorization)
    retried = len(S.backlog())
    return {"artifact": artifact, "restarted": True, "messages_to_reprocess": retried}


# ------------------------------------------------------------------ lab control
@app.post("/lab/reset")
def reset(authorization: str | None = Header(None)) -> dict:
    _auth(authorization)
    S.reset()
    return {"reset": True}


@app.get("/lab/status")
def status() -> dict:
    return {"service": "salesforce + cpi", "unsynced_orders": len(S.backlog()), "failed_messages_60s": S.failed_recent(),
            "synced_total": S.synced, "orders_total": len(S.orders)}


@app.get("/metrics")
def metrics() -> Response:
    BACKLOG.set(len(S.backlog()))
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ------------------------------------------------------------------ background: reps + iFlow
async def _reps() -> None:
    """Sales reps activate ~1 order per second in Salesforce."""
    while True:
        S.seq += 1
        oid = "801" + uuid.uuid4().hex[:15]
        S.orders[oid] = {"Id": oid, "OrderNumber": f"{S.seq:08d}", "Status": "Activated",
                         "SAP_Order_Number__c": None, "CreatedDate": _now()}
        await asyncio.sleep(1.0)


async def _iflow() -> None:
    async with httpx.AsyncClient(base_url=settings.lab_sap_url, timeout=3) as sap:
        while True:
            pending = S.backlog()[:10]
            if pending:
                try:
                    r = await sap.get("/sap/opu/odata/sap/API_SALES_ORDER_SRV/", headers={"x-csrf-token": "Fetch"})
                    token = r.headers.get("x-csrf-token", "x")
                except httpx.HTTPError:
                    token = None
                for o in pending:
                    guid = uuid.uuid4().hex.upper()
                    start = _now()
                    err = None
                    if token:
                        try:
                            resp = await sap.post("/sap/opu/odata/sap/API_SALES_ORDER_SRV/A_SalesOrder",
                                                  headers={"x-csrf-token": token},
                                                  json={"PurchaseOrderByCustomer": o["OrderNumber"]})
                            if resp.status_code == 201:
                                o["SAP_Order_Number__c"] = resp.json()["d"]["SalesOrder"]
                                S.synced += 1
                            else:
                                err = f"HTTP {resp.status_code} from API_SALES_ORDER_SRV: {resp.text[:120]}"
                        except httpx.HTTPError as exc:
                            err = f"Connection error to API_SALES_ORDER_SRV: {exc!s}"[:160]
                    else:
                        err = "Could not fetch CSRF token from API_SALES_ORDER_SRV"
                    S.mpl.append({"MessageGuid": guid, "IntegrationFlowName": IFLOW, "Status": "FAILED" if err else "COMPLETED",
                                  "LogStart": start, "LogEnd": _now(), "CustomStatus": "SAP_ERROR" if err else "OK",
                                  "SalesforceOrder": o["OrderNumber"], "_error": err or "", "_t": time.time()})
                    if err:
                        MPL_FAILED.labels(IFLOW).inc()
            await asyncio.sleep(1.0)


@app.on_event("startup")
async def _startup() -> None:
    asyncio.create_task(_reps())
    asyncio.create_task(_iflow())
