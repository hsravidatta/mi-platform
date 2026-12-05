"""SAP S/4HANA lab emulator (runs on the same Linux host).

Real-API-shaped surfaces:
  OData:  GET/POST /sap/opu/odata/sap/API_SALES_ORDER_SRV/A_SalesOrder   (x-csrf-token: Fetch handshake)
  Basis:  /basis/sm50/workprocesses, /basis/sm12/locks, /basis/sm37/jobs, /basis/st22/dumps, /basis/db/blocking
  Actions:/basis/sm37/jobs/{job}/{count}/cancel, /basis/sm37/jobs/{job}/reschedule, /basis/sm50/restart-dialog
Lab control (presenter only): POST /lab/fault, POST /lab/reset, GET /lab/status, GET /metrics

The fault 'billing-job-lock' starts ZBILL_MONTHEND with 32 parallel tasks: it holds VBAK enqueue locks,
all 20 dialog work processes end up waiting, and order creation returns HTTP 503 until the job is cancelled.
Run: uvicorn mi.lab.sap_app:app --port 8300
"""
from __future__ import annotations

import asyncio
import datetime as dt
import random
import secrets
import time
from collections import deque

from fastapi import FastAPI, Header, HTTPException, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest

from mi.config import settings

app = FastAPI(title="SAP S/4HANA lab emulator")

WP_TOTAL = 20
ODATA = Counter("sap_odata_requests_total", "OData requests to API_SALES_ORDER_SRV", ["status"])
WP_BUSY = Gauge("sap_dialog_wp_busy_ratio", "Busy dialog work processes / total")
LOCK_WAITS = Gauge("sap_enqueue_lock_waits", "Dialog steps waiting on enqueue locks")


class State:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.mode = "normal"
        self.job = {"jobname": "ZBILL_MONTHEND", "jobcount": "09020001", "status": "scheduled",
                    "parallel_tasks": 4, "planned_start": "20:00", "started_at": None, "user": "BATCH_FI"}
        self.recover_from = 0.0      # when cancelled: dialog WPs drain over RECOVERY seconds
        self.results: deque[tuple[float, bool]] = deque(maxlen=5000)
        self.dumps: deque[dict] = deque(maxlen=200)
        self.orders = 0
        self.csrf = secrets.token_hex(8)

    @property
    def runaway(self) -> bool:
        return self.mode == "runaway" and self.job["status"] == "active"

    def wp_busy(self) -> int:
        if self.runaway:
            return WP_TOTAL
        if self.recover_from:
            frac = (time.time() - self.recover_from) / 15.0
            if frac < 1:
                return int(WP_TOTAL - (WP_TOTAL - 4) * frac)
            self.recover_from = 0.0
        return random.randint(2, 6)

    def locks(self) -> int:
        return 1840 if self.runaway else random.randint(0, 12)

    def success_ratio(self, window: float = 60.0) -> float:
        now = time.time()
        recent = [ok for ts, ok in self.results if now - ts <= window]
        return round(sum(recent) / len(recent), 3) if recent else 1.0


S = State()
RECOVERY_NOTE = "dialog work processes drain over ~15 s after the blocking job ends"


def _ops_auth(authorization: str | None) -> None:
    if authorization != f"Bearer {settings.lab_token}":
        raise HTTPException(401, "invalid ops token")


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


async def _create_order(payload: dict) -> tuple[int, dict]:
    if S.wp_busy() >= WP_TOTAL:
        await asyncio.sleep(0.4)  # request queues, then times out
        S.results.append((time.time(), False))
        ODATA.labels("503").inc()
        if random.random() < 0.05:
            S.dumps.append({"runtime_error": "TIME_OUT", "program": "SAPMV45A", "user": "SALES_UI",
                            "ts": _now(), "text": "Time limit exceeded waiting for enqueue on VBAK"})
        return 503, {"error": {"code": "/IWBEP/CM_MGW_RT/004",
                               "message": {"lang": "en", "value": "No free dialog work process (SM50); request timed out"}}}
    S.orders += 1
    S.results.append((time.time(), True))
    ODATA.labels("201").inc()
    so = str(1000000 + S.orders)
    return 201, {"d": {"SalesOrder": so, "SalesOrderType": "OR", "SoldToParty": payload.get("SoldToParty", "10100001"),
                       "PurchaseOrderByCustomer": payload.get("PurchaseOrderByCustomer", ""), "CreationDate": _now()}}


# ------------------------------------------------------------------ OData
@app.get("/sap/opu/odata/sap/API_SALES_ORDER_SRV/")
def odata_root(response: Response, x_csrf_token: str | None = Header(None)) -> dict:
    if (x_csrf_token or "").lower() == "fetch":
        response.headers["x-csrf-token"] = S.csrf
    return {"d": {"EntitySets": ["A_SalesOrder", "A_SalesOrderItem"]}}


@app.post("/sap/opu/odata/sap/API_SALES_ORDER_SRV/A_SalesOrder")
async def create_sales_order(request: Request, x_csrf_token: str | None = Header(None)) -> Response:
    if not x_csrf_token:
        return Response('{"error":{"message":{"value":"CSRF token validation failed"}}}', 403,
                        media_type="application/json")
    code, body = await _create_order(await request.json())
    import json
    return Response(json.dumps(body), code, media_type="application/json")


@app.get("/sap/opu/odata/sap/API_SALES_ORDER_SRV/A_SalesOrder")
def list_sales_orders(top: int = 5) -> dict:
    return {"d": {"results": [{"SalesOrder": str(1000000 + S.orders - i)} for i in range(min(top, S.orders))]}}


@app.get("/sap/public/ping")
def ping() -> dict:
    return {"ok": True}


# ------------------------------------------------------------------ Basis (diagnostics: read only)
@app.get("/basis/sm50/workprocesses")
def sm50(authorization: str | None = Header(None)) -> dict:
    _ops_auth(authorization)
    busy = S.wp_busy()
    waiting_enqueue = busy if S.runaway else 0
    return {"dialog": {"total": WP_TOTAL, "busy": busy, "busy_ratio": round(busy / WP_TOTAL, 2),
                       "waiting_on_enqueue": waiting_enqueue},
            "background": {"total": 8, "busy": 8 if S.runaway else 1,
                           "running_job": S.job["jobname"] if S.job["status"] == "active" else None},
            "source": "SM50 (real-world: RFC TH_WPINFO)"}


@app.get("/basis/sm12/locks")
def sm12(table: str = "VBAK", authorization: str | None = Header(None)) -> dict:
    _ops_auth(authorization)
    n = S.locks()
    owner = "ZBILL_MONTHEND (BATCH_FI)" if S.runaway else "various dialog users"
    return {"table": table, "entries": n, "top_owner": owner if n else None,
            "owner_share": 0.99 if S.runaway else 0.1, "source": "SM12 (real-world: RFC ENQUEUE_READ)"}


@app.get("/basis/sm37/jobs")
def sm37(name: str = "ZBILL_MONTHEND", status: str | None = None, authorization: str | None = Header(None)) -> dict:
    _ops_auth(authorization)
    jobs = [S.job] if S.job["jobname"] == name and (not status or S.job["status"] == status) else []
    return {"jobs": jobs, "source": "SM37 (real-world: XBP BAPI_XBP_JOB_SELECT)"}


@app.get("/basis/st22/dumps")
def st22(authorization: str | None = Header(None)) -> dict:
    _ops_auth(authorization)
    return {"count": len(S.dumps), "dumps": list(S.dumps)[-10:], "source": "ST22"}


@app.get("/basis/db/blocking")
def db_blocking(authorization: str | None = Header(None)) -> dict:
    _ops_auth(authorization)
    if not S.runaway:
        return {"blocking": [], "source": "HANA M_BLOCKED_TRANSACTIONS (emulated)"}
    return {"blocking": [{"blocker": "ZBILL_MONTHEND", "blocker_sessions": S.job["parallel_tasks"],
                          "waiters": "dialog order inserts (SAPMV45A)", "waiting_sessions": WP_TOTAL,
                          "object": "VBAK"}], "source": "HANA M_BLOCKED_TRANSACTIONS (emulated)"}


# ------------------------------------------------------------------ Basis actions (Executor only)
@app.post("/basis/sm37/jobs/{jobname}/{jobcount}/cancel")
async def cancel_job(jobname: str, jobcount: str, request: Request, authorization: str | None = Header(None)) -> dict:
    _ops_auth(authorization)
    body = await request.json() if await request.body() else {}
    if S.job["jobname"] != jobname or S.job["jobcount"] != jobcount:
        raise HTTPException(404, "job not found")
    if S.job["status"] != "active":
        return {"cancelled": False, "reason": f"job status is {S.job['status']}", "locks_released": 0}
    locks = S.locks()
    S.job["status"] = "cancelled"
    S.mode = "normal"
    S.recover_from = time.time()
    return {"cancelled": True, "locks_released": locks, "approval_id": body.get("approval_id"), "note": RECOVERY_NOTE}


@app.post("/basis/sm50/restart-dialog")
def restart_dialog(authorization: str | None = Header(None)) -> dict:
    _ops_auth(authorization)
    if S.runaway:
        return {"restarted": True, "effective": False, "reason": "blocking job still active; WPs will fill again"}
    S.recover_from = 0.0
    return {"restarted": True, "effective": True}


@app.post("/basis/sm37/jobs/{jobname}/reschedule")
async def reschedule(jobname: str, request: Request, authorization: str | None = Header(None)) -> dict:
    _ops_auth(authorization)
    body = await request.json()
    if S.job["jobname"] != jobname:
        raise HTTPException(404, "job not found")
    S.job.update({"status": "scheduled", "planned_start": body.get("start", "22:00"),
                  "parallel_tasks": int(body.get("parallel_tasks", 4)), "package_size": int(body.get("package_size", 500))})
    return {"rescheduled": True, "job": S.job}


# ------------------------------------------------------------------ lab control
@app.post("/lab/fault")
def fault(body: dict, authorization: str | None = Header(None)) -> dict:
    _ops_auth(authorization)
    if body.get("mode") != "billing-job-lock":
        raise HTTPException(400, "supported mode: billing-job-lock")
    S.mode = "runaway"
    S.job.update({"status": "active", "parallel_tasks": 32, "started_at": _now(), "jobcount": "09020001"})
    return {"fault": "billing-job-lock", "job": S.job}


@app.post("/lab/reset")
def reset(authorization: str | None = Header(None)) -> dict:
    _ops_auth(authorization)
    S.reset()
    return {"reset": True}


@app.get("/lab/status")
def status() -> dict:
    busy = S.wp_busy()
    return {"service": "sap-s4-prd", "odata_success_ratio_60s": S.success_ratio(), "dialog_wp_busy": busy,
            "dialog_wp_busy_ratio": round(busy / WP_TOTAL, 2), "enqueue_lock_waits": busy if S.runaway else 0,
            "vbak_locks": S.locks(), "job": S.job, "orders_created": S.orders, "dumps": len(S.dumps)}


@app.get("/metrics")
def metrics() -> Response:
    busy = S.wp_busy()
    WP_BUSY.set(busy / WP_TOTAL)
    LOCK_WAITS.set(busy if S.runaway else 0)
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


async def _traffic() -> None:
    """Sales users creating orders (~5/s)."""
    while True:
        try:
            await _create_order({"SoldToParty": f"101{random.randint(10000, 99999)}"})
        except Exception:
            pass
        await asyncio.sleep(0.2)


@app.on_event("startup")
async def _startup() -> None:
    asyncio.create_task(_traffic())
