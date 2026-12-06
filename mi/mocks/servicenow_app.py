"""ServiceNow emulator: Table API + Change Management emergency endpoint (subset).

Paths and payloads follow the real API so the same connector works against a PDI.
Run: uvicorn mi.mocks.servicenow_app:app --port 8100
"""
from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response

from mi import db
from mi.mocks import snow_query

app = FastAPI(title="ServiceNow emulator (Table API subset)")

PREFIX = {"incident": "INC", "change_request": "CHG", "problem": "PRB", "problem_task": "PTASK", "kb_knowledge": "KB"}


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _next_number(table: str) -> str:
    row = db.q1("INSERT INTO snow_counter (tbl, n) VALUES (%s, 10000) ON CONFLICT (tbl) "
                "DO UPDATE SET n = snow_counter.n + 1 RETURNING n", (table,))
    return f"{PREFIX[table]}{row['n']:07d}"


def _rows(table: str) -> list[dict]:
    if table == "em_alert":
        return _em_alerts()
    return [r["data"] for r in db.q("SELECT data FROM snow_record WHERE tbl=%s", (table,))]


SEV = {"CRITICAL": "1", "WARNING": "4", "OK": "5"}


def _em_alerts() -> list[dict]:
    """ITOM Health / Event Management alerts (em_alert) as Event Management would hold them after receiving the
    events OpsRamp forwards: derived from the OpsRamp emulator's alerts, so both sources agree."""
    rows = db.q("SELECT id, data, updated_at FROM opsramp_alert WHERE updated_at > now() - interval '12 hours' "
                "ORDER BY updated_at DESC")
    out = []
    for i, r in enumerate(rows):
        d = r["data"]
        node = (d.get("resource") or {}).get("name", "")
        closed = d.get("currentState") == "OK"
        out.append({"sys_id": f"em{r['id']}", "number": f"Alert{1000000 + abs(hash(r['id'])) % 8999999:07d}",
                    "source": "OpsRamp", "node": node, "cmdb_ci": node, "type": (d.get("tags") or {}).get("rule", ""),
                    "resource": d.get("component", ""), "severity": SEV.get(d.get("currentState"), "3"),
                    "state": "Closed" if closed else "Open", "description": f"{d.get('subject')}: {d.get('description', '')}",
                    "message_key": d.get("_key", r["id"]), "initial_remote_time": d.get("createdDate", ""),
                    "sys_updated_on": r["updated_at"].strftime("%Y-%m-%d %H:%M:%S"),
                    "group_source": "", "incident": ""})
    return out


def _save(table: str, rec: dict) -> None:
    db.q("INSERT INTO snow_record (tbl, sys_id, data) VALUES (%s,%s,%s) "
         "ON CONFLICT (tbl, sys_id) DO UPDATE SET data=EXCLUDED.data", (table, rec["sys_id"], db.j(rec)))


def _journal(table: str, sys_id: str, element: str, value: str, user: str) -> None:
    j = {"sys_id": uuid.uuid4().hex, "element_id": sys_id, "name": table, "element": element,
         "value": value, "sys_created_on": _now(), "sys_created_by": user}
    _save("sys_journal_field", j)


def _apply_fields(table: str, rec: dict, data: dict, user: str) -> dict:
    for k, v in data.items():
        if k in ("work_notes", "comments"):
            if v:
                _journal(table, rec["sys_id"], k, str(v), user)
            continue
        rec[k] = v
    if table == "incident" and ("impact" in data or "urgency" in data):
        rec["priority"] = snow_query.priority(rec.get("impact"), rec.get("urgency"))
    if table == "incident" and str(rec.get("state")) in ("6", "7"):
        rec["active"] = "false"
        rec.setdefault("resolved_at", _now())
    rec["sys_updated_on"] = _now()
    rec["sys_updated_by"] = user
    return rec


def _user(request: Request) -> str:
    import base64
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("basic "):
        try:
            return base64.b64decode(auth[6:]).decode().split(":")[0]
        except Exception:
            pass
    return "admin"


def _fields(rec: dict, fields: str | None) -> dict:
    if not fields:
        return rec
    keep = [f.strip() for f in fields.split(",")]
    return {k: rec.get(k, "") for k in keep}


@app.get("/api/now/table/{table}")
def list_records(table: str, response: Response, sysparm_query: str = "", sysparm_limit: int = 100,
                 sysparm_offset: int = 0, sysparm_fields: str | None = None,
                 sysparm_display_value: str = "false") -> dict[str, Any]:
    rows = snow_query.apply(_rows(table), sysparm_query)
    response.headers["X-Total-Count"] = str(len(rows))
    page = [_fields(r, sysparm_fields) for r in rows[sysparm_offset: sysparm_offset + sysparm_limit]]
    if sysparm_display_value == "all":      # like the real API: every field as {value, display_value}
        page = [{k: {"value": v, "display_value": v} for k, v in r.items()} for r in page]
    return {"result": page}


@app.get("/api/now/table/{table}/{sys_id}")
def get_record(table: str, sys_id: str) -> dict:
    row = db.q1("SELECT data FROM snow_record WHERE tbl=%s AND sys_id=%s", (table, sys_id))
    if not row:
        raise HTTPException(404, {"error": {"message": "No Record found"}})
    return {"result": row["data"]}


@app.post("/api/now/table/{table}", status_code=201)
async def create_record(table: str, request: Request) -> dict:
    data = await request.json()
    user = _user(request)
    rec: dict[str, Any] = {"sys_id": data.pop("sys_id", None) or uuid.uuid4().hex,
                           "sys_created_on": data.pop("sys_created_on", None) or _now(), "sys_created_by": user}
    if table in PREFIX:
        rec["number"] = data.pop("number", None) or _next_number(table)
    if table == "incident":
        rec.update({"state": "1", "active": "true", "impact": "3", "urgency": "3", "major_incident_state": ""})
    rec = _apply_fields(table, rec, data, user)
    _save(table, rec)
    return {"result": rec}


@app.patch("/api/now/table/{table}/{sys_id}")
@app.put("/api/now/table/{table}/{sys_id}")
async def update_record(table: str, sys_id: str, request: Request) -> dict:
    row = db.q1("SELECT data FROM snow_record WHERE tbl=%s AND sys_id=%s", (table, sys_id))
    if not row:
        raise HTTPException(404, {"error": {"message": "No Record found"}})
    data = await request.json()
    was = row["data"].get("major_incident_state")
    rec = _apply_fields(table, row["data"], data, _user(request))
    if table == "incident" and rec.get("major_incident_state") == "accepted" and was != "accepted":
        _teams_autocreate(rec)
    _save(table, rec)
    return {"result": rec}


def _teams_autocreate(rec: dict) -> None:
    """Like ServiceNow MIM's Microsoft Teams integration: create the MI's war-room channel with a scheduled meeting in
    it and write both links onto the incident (u_teams_warroom_url, u_teams_meeting_url)."""
    import os

    import httpx
    if os.environ.get("SN_TEAMS_AUTOCREATE", "true").lower() != "true":
        return
    try:
        r = httpx.post(os.environ.get("GRAPH_LAB_URL", "http://localhost:8600") + "/lab/provision",
                       json={"incident": rec.get("number"), "title": rec.get("short_description")}, timeout=5)
        links = r.json()
        rec["u_teams_warroom_url"], rec["u_teams_meeting_url"] = links["warroom"], links["meeting"]
        _journal("incident", rec["sys_id"], "work_notes", "Microsoft Teams war-room channel created for this major "
                 "incident, with its meeting scheduled in the channel.", "teams.integration")
    except Exception:
        pass


@app.post("/api/sn_chg_rest/change/emergency")
async def emergency_change(request: Request) -> dict:
    data = await request.json()
    user = _user(request)
    rec = {"sys_id": uuid.uuid4().hex, "number": _next_number("change_request"), "type": "emergency",
           "state": "-1", "sys_created_on": _now(), "sys_created_by": user}
    rec = _apply_fields("change_request", rec, data, user)
    _save("change_request", rec)
    # The real Change Management API returns {field: {value, display_value}}
    return {"result": {k: {"value": v, "display_value": v} for k, v in rec.items()}}


@app.get("/healthz")
def health() -> dict:
    return {"ok": True, "emulates": "ServiceNow Table API"}


@app.on_event("startup")
def _startup() -> None:
    db.init_schema()
