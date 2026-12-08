"""ServiceNow emulator: Table API + Change Management emergency endpoint (subset).

Paths and payloads follow the real API so the same connector works against a PDI.
Run: uvicorn mi.mocks.servicenow_app:app --port 8100
"""
from __future__ import annotations

import datetime as dt
import os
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
        _problem_autocreate(rec, _user(request))
    _save(table, rec)
    return {"result": rec}


def _problem_autocreate(rec: dict, user: str) -> None:
    """Like a MIM process that opens a problem when a major incident is accepted: one problem per MI, linked from
    incident.problem_id (switch: SN_PROBLEM_AUTOCREATE)."""
    import os
    if os.environ.get("SN_PROBLEM_AUTOCREATE", "true").lower() != "true" or rec.get("problem_id"):
        return
    prb = {"sys_id": uuid.uuid4().hex, "sys_created_on": _now(), "sys_created_by": "mim.process",
           "number": _next_number("problem")}
    prb = _apply_fields("problem", prb, {"short_description": f"Problem for major incident {rec.get('number')}: "
                                                              f"{rec.get('short_description', '')}"[:160],
                                         "state": "101", "first_reported_by_task": rec.get("sys_id"),
                                         "cmdb_ci": rec.get("cmdb_ci", ""), "assignment_group": "Problem Management"},
                        "mim.process")
    _save("problem", prb)
    rec["problem_id"] = prb["number"]
    _journal("incident", rec["sys_id"], "work_notes", f"Problem {prb['number']} opened by the major incident process.",
             "mim.process")


# ------------------------------------------------------------------ Attachment API (subset)
@app.post("/api/now/attachment/file", status_code=201)
async def attach_file(request: Request, table_name: str, table_sys_id: str, file_name: str) -> dict:
    data = await request.body()
    if not db.q1("SELECT 1 AS x FROM snow_record WHERE tbl=%s AND sys_id=%s", (table_name, table_sys_id)):
        raise HTTPException(404, {"error": {"message": "Invalid table or sys_id"}})
    sid = uuid.uuid4().hex
    ctype = request.headers.get("content-type", "application/octet-stream")
    db.q1("INSERT INTO snow_attachment (sys_id, table_name, table_sys_id, file_name, content_type, size_bytes, data, "
          "sys_created_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING sys_id",
          (sid, table_name, table_sys_id, file_name, ctype, len(data), data, _user(request)))
    return {"result": _att_meta(db.q1("SELECT * FROM snow_attachment WHERE sys_id=%s", (sid,)), request)}


def _att_meta(r: dict, request: Request) -> dict:
    base = str(request.base_url).rstrip("/")
    return {"sys_id": r["sys_id"], "file_name": r["file_name"], "table_name": r["table_name"],
            "table_sys_id": r["table_sys_id"], "content_type": r["content_type"], "size_bytes": str(r["size_bytes"]),
            "sys_created_on": r["sys_created_on"].strftime("%Y-%m-%d %H:%M:%S"), "sys_created_by": r["sys_created_by"],
            "download_link": f"{base}/api/now/attachment/{r['sys_id']}/file"}


@app.get("/api/now/attachment")
def list_attachments(request: Request, sysparm_query: str = "", sysparm_limit: int = 100) -> dict:
    q = dict(p.split("=", 1) for p in sysparm_query.split("^") if "=" in p)
    rows = db.q("SELECT * FROM snow_attachment WHERE (%(t)s='' OR table_sys_id=%(t)s) AND (%(n)s='' OR table_name=%(n)s) "
                "AND (%(f)s='' OR file_name=%(f)s) ORDER BY sys_created_on DESC LIMIT %(l)s",
                {"t": q.get("table_sys_id", ""), "n": q.get("table_name", ""), "f": q.get("file_name", ""), "l": sysparm_limit})
    return {"result": [_att_meta(r, request) for r in rows]}


@app.get("/api/now/attachment/{sys_id}/file")
def get_attachment(sys_id: str) -> Response:
    r = db.q1("SELECT content_type, data FROM snow_attachment WHERE sys_id=%s", (sys_id,))
    if not r:
        raise HTTPException(404, {"error": {"message": "Record doesn't exist"}})
    return Response(content=bytes(r["data"]), media_type=r["content_type"])


@app.delete("/api/now/attachment/{sys_id}", status_code=204)
def delete_attachment(sys_id: str) -> Response:
    db.q("DELETE FROM snow_attachment WHERE sys_id=%s RETURNING 1", (sys_id,))
    return Response(status_code=204)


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


# Change Management API. Emergency and normal changes wait for approval (state Authorize/Assess, approval
# requested); the emulator approves them after SN_CHANGE_AUTO_APPROVE_S seconds (0 = never: approve with
# POST /lab/change/{number}/approve|reject), as an ECAB/CAB would. Standard changes are pre-approved (Scheduled).
CHANGE_AUTO_APPROVE_S = int(os.environ.get("SN_CHANGE_AUTO_APPROVE_S", "20"))


def _new_change(kind: str, data: dict, user: str, template: str = "") -> dict:
    pre = kind == "standard"
    rec = {"sys_id": uuid.uuid4().hex, "number": _next_number("change_request"), "type": kind,
           "state": "-2" if pre else ("-3" if kind == "emergency" else "-4"), "approval": "approved" if pre else "requested",
           "sys_created_on": _now(), "sys_created_by": user}
    if template:
        rec["std_change_producer_version"] = template
    rec = _apply_fields("change_request", rec, data, user)
    _save("change_request", rec)
    # The real Change Management API returns {field: {value, display_value}}
    return {"result": {k: {"value": v, "display_value": v} for k, v in rec.items()}}


@app.post("/api/sn_chg_rest/change/emergency")
async def emergency_change(request: Request) -> dict:
    return _new_change("emergency", await request.json(), _user(request))


@app.post("/api/sn_chg_rest/change/normal")
async def normal_change(request: Request) -> dict:
    return _new_change("normal", await request.json(), _user(request))


@app.post("/api/sn_chg_rest/change/standard/{template}")
async def standard_change(template: str, request: Request) -> dict:
    return _new_change("standard", await request.json(), _user(request), template)


def _decide_change(number: str, approve: bool, by: str) -> dict:
    rows = db.q("SELECT data FROM snow_record WHERE tbl='change_request' AND data->>'number'=%s", (number,))
    if not rows:
        raise HTTPException(404, "no such change")
    rec = rows[0]["data"]
    rec.update(approval="approved" if approve else "rejected", state="-2" if approve else "4", sys_updated_on=_now(),
               sys_updated_by=by)
    rec["work_notes"] = f"{'Approved' if approve else 'Rejected'} by {by} (emulator)"
    _save("change_request", rec)
    return rec


@app.post("/lab/change/{number}/{decision}")
def lab_change(number: str, decision: str) -> dict:
    if decision not in ("approve", "reject"):
        raise HTTPException(400, "approve or reject")
    rec = _decide_change(number, decision == "approve", "lab")
    return {"number": number, "approval": rec["approval"], "state": rec["state"]}


async def _change_approver() -> None:
    import asyncio
    while CHANGE_AUTO_APPROVE_S > 0:
        await asyncio.sleep(5)
        try:
            for r in db.q("SELECT data FROM snow_record WHERE tbl='change_request' AND data->>'approval'='requested'"):
                d = r["data"]
                created = dt.datetime.strptime(d.get("sys_created_on", "")[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
                if (dt.datetime.now(dt.timezone.utc) - created).total_seconds() >= CHANGE_AUTO_APPROVE_S:
                    _decide_change(d["number"], True, "change.approver (emulated CAB)")
        except Exception:
            pass


@app.get("/healthz")
def health() -> dict:
    return {"ok": True, "emulates": "ServiceNow Table API"}


@app.on_event("startup")
def _startup() -> None:
    db.init_schema()
    import asyncio
    asyncio.get_event_loop().create_task(_change_approver())
