"""AWX emulator: the subset of the AWX / Ansible Automation Platform controller API v2 the platform uses.

    GET  /api/v2/ping/  /me/  /organizations/  /inventories/  /inventories/{id}/hosts/
    GET  /api/v2/job_templates/  /job_templates/{id}/        POST /job_templates/{id}/launch/
    GET  /api/v2/jobs/{id}/  /jobs/{id}/job_events/  /jobs/{id}/job_host_summaries/  /jobs/{id}/stdout/
    POST /api/v2/jobs/{id}/cancel/
    GET/POST/PATCH /api/v2/credentials/   GET /credential_types/
(also under /api/controller/v2, the AAP 2.5 gateway path)

Hosts in the "MI Lab" inventory are either
  emulated  (host var mi_emulated: true) — the emulator plays the playbook: SAP actions call the SAP lab, service
            actions change an in-memory service state that /_lab/health/{host}/{service} reports; or
  real      (mi_emulated: false) — ansible-runner runs the real playbook from automation/playbooks over SSH or WinRM
            with the machine credential given at launch (the lab-linux containers in docker compose).

Lab controls (presenter / scenario): GET /_lab/services, POST /_lab/break {host, service}, POST /_lab/fail-next {host},
POST /_lab/template-vars {template, extra_vars}, POST /_lab/reset.
Catalog: job templates carry labels (mi-remediation, mi-action:…, mi-os:…, mi-service:…) and surveys; projects have an
scm_revision; POST /projects/{id}/update/ changes it, writes the activity stream and calls the notification webhook
(POST /_lab/notify {url, headers}); POST /_lab/catalog/generate {count} adds templates for a scale test. Run: uvicorn mi.mocks.awx_app:app --port 8900
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import shutil
import tempfile
import threading
import time
from typing import Any

import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Request

app = FastAPI(title="AWX emulator")
# ansible-runner calls ansible-playbook from PATH: make the one installed next to this Python visible
import sys as _sys  # noqa: E402
os.environ["PATH"] = os.path.dirname(_sys.executable) + os.pathsep + os.environ.get("PATH", "")
ROOT = pathlib.Path(__file__).resolve().parents[2]
PLAYBOOKS = pathlib.Path(os.environ.get("AWX_PLAYBOOK_DIR", ROOT / "automation" / "playbooks"))
STATE_FILE = pathlib.Path(os.environ.get("AWX_EMU_STATE", tempfile.gettempdir() + "/awx-emulator.json"))
TOKEN = os.environ.get("AWX_EMU_TOKEN", "")          # empty = any bearer token is accepted
try:
    from mi.config import settings as _settings
    SAP_URL, LAB_TOKEN = _settings.lab_sap_url.rstrip("/"), _settings.lab_token
except Exception:                                    # standalone use
    SAP_URL = os.environ.get("LAB_SAP_URL", "http://localhost:8300").rstrip("/")
    LAB_TOKEN = os.environ.get("LAB_TOKEN", "")
REAL_LINUX = os.environ.get("LAB_LINUX_REAL", "").lower() in ("1", "true", "yes")
SELF = os.environ.get("AWX_EMU_PUBLIC_URL", "http://localhost:8900").rstrip("/")
LOCK = threading.RLock()


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _host(i: int, name: str, v: dict) -> dict:
    return {"id": i, "name": name, "inventory": 1, "enabled": True, "variables": json.dumps(v),
            "summary_fields": {"inventory": {"id": 1, "name": "MI Lab"}}}


def _hosts() -> list[dict]:
    lab = lambda n: ({"ansible_host": n, "ansible_port": 22, "mi_emulated": False, "mi_env": "lab", "mi_ci": n,  # noqa: E731
                      "mi_lab_svc": True, "mi_health_url": f"http://{n}:8080/health"} if REAL_LINUX else
                     {"ansible_host": n, "mi_emulated": True, "mi_env": "lab", "mi_ci": n,
                      "mi_health_url": f"{SELF}/_lab/health/{n}/orders-api"})
    return [
        _host(1, "vm-sap-app-01", {"ansible_host": "10.20.1.11", "mi_emulated": True, "mi_env": "lab", "mi_ci": "vm-sap-app-01",
                                   "sap_sid": "S4P", "sap_instance": "00"}),
        _host(2, "vm-sap-db-01", {"ansible_host": "10.20.1.21", "mi_emulated": True, "mi_env": "lab", "mi_ci": "vm-sap-db-01"}),
        _host(3, "lab-linux-1", lab("lab-linux-1")),
        _host(4, "lab-linux-2", lab("lab-linux-2")),
        _host(5, "win-app-01", {"ansible_host": "10.20.3.31", "ansible_connection": "winrm", "ansible_port": 5986,
                                "ansible_winrm_transport": "ntlm", "mi_emulated": True, "mi_env": "lab", "mi_ci": "win-app-01",
                                "mi_health_url": f"{SELF}/_lab/health/win-app-01/W3SVC"}),
        _host(6, "mail-gw-01", {"ansible_host": "10.20.4.5", "mi_emulated": True, "mi_env": "real", "mi_ci": "mail-gw-01"}),
    ] + [_host(h["id"], h["name"], h["variables"]) for h in S["extra_hosts"]]   # added through the API (your own hosts)


LABEL_IDS: dict[str, int] = {}


def _labels(names: list[str]) -> dict:
    out = []
    for n in names:
        LABEL_IDS.setdefault(n, len(LABEL_IDS) + 1)
        out.append({"id": LABEL_IDS[n], "name": n})
    return {"count": len(out), "results": out}


def _survey(service: str = "", extra: list | None = None) -> dict:
    spec = [{"variable": "service", "question_name": "Service", "type": "text", "required": not service,
             "default": service}] if service is not None else []
    return {"name": "", "description": "", "spec": spec + (extra or [])}


T0 = "2026-11-02T09:00:00Z"


def _tpl(i: int, name: str, playbook: str, desc: str, labels: list[str] | None = None, survey: dict | None = None,
         project: tuple[int, str] = (1, "mi-runbooks")) -> dict:
    return {"id": i, "type": "job_template", "name": name, "description": desc, "playbook": playbook, "inventory": 1,
            "project": project[0], "job_type": "run", "ask_limit_on_launch": True, "ask_variables_on_launch": True,
            "ask_job_type_on_launch": True, "ask_credential_on_launch": True, "become_enabled": True,
            "survey_enabled": survey is not None, "_survey": survey, "created": T0, "modified": T0,
            "summary_fields": {"inventory": {"id": 1, "name": "MI Lab"}, "project": {"id": project[0], "name": project[1]},
                               "labels": _labels(labels or [])}}


R, L, W = "mi-remediation", "mi-os:linux", "mi-os:windows"


TEMPLATES = [
    _tpl(1, "SAP - Cancel background job", "sap_cancel_job.yml", "SM37 cancel via sapcontrol/RFC",
         [R, "mi-action:sap.job.cancel", "mi-os:sap", "mi-tier:3"]),
    _tpl(2, "SAP - Restart dialog work processes", "sap_restart_dialog_wps.yml", "SM50 restart dialog WPs",
         [R, "mi-action:sap.wp.restart_dialog", "mi-os:sap"]),
    _tpl(3, "SAP - Reschedule background job", "sap_reschedule_job.yml", "Reschedule off-peak, lower parallelism",
         [R, "mi-action:sap.job.reschedule", "mi-os:sap"]),
    _tpl(4, "Linux - Restart service", "linux_restart_service.yml", "systemd restart (or lab service manager)",
         [R, "mi-action:linux.service.restart", L], _survey()),
    _tpl(5, "Linux - Check service", "linux_check_service.yml", "Fails unless the service is active and healthy",
         [R, "mi-action:host.service.status", L, "mi-read-only"], _survey()),
    _tpl(6, "Linux - Start service", "linux_start_service.yml", "Rollback: make sure the service is started",
         [R, "mi-action:linux.service.start", L], _survey()),
    _tpl(7, "Linux - Stop service", "linux_stop_service.yml", "Lab fault injection: stop a service", ["mi-lab-fault", L]),
    _tpl(8, "Windows - Restart service", "win_restart_service.yml", "win_service restart over WinRM",
         [R, "mi-action:windows.service.restart", W], _survey()),
    _tpl(9, "Windows - Check service", "win_check_service.yml", "Fails unless the Windows service is running",
         [R, "mi-action:host.service.status", W, "mi-read-only"], _survey()),
    _tpl(10, "Linux - Ping", "linux_ping.yml", "Connection test: SSH, Python, sudo", ["mi-connection-test", L]),
    _tpl(11, "Windows - Ping", "win_ping.yml", "Connection test: WinRM", ["mi-connection-test", W]),
    _tpl(12, "Web - Restart nginx", "linux_restart_service.yml",
         "nginx only: restart, then the platform's check. Owned by Web Platform team",
         [R, "mi-action:linux.service.restart", L, "mi-service:nginx"], _survey("nginx"), (2, "web-platform")),
]
PROJECTS = {1: {"id": 1, "type": "project", "name": "mi-runbooks", "scm_type": "git",
                "scm_url": "https://git.northwind.example/ops/mi-runbooks.git", "scm_branch": "main",
                "scm_revision": "4f1c2ab9e07d3c55a1b2c3d4e5f60718293a4b5c", "status": "successful", "modified": T0,
                "last_updated": T0},
            2: {"id": 2, "type": "project", "name": "web-platform", "scm_type": "git",
                "scm_url": "https://git.northwind.example/web/playbooks.git", "scm_branch": "main",
                "scm_revision": "9a8b7c6d5e4f30211234567890abcdef12345678", "status": "successful", "modified": T0,
                "last_updated": T0}}
CRED_TYPES = [{"id": 1, "name": "Machine", "kind": "ssh", "managed": True},
              {"id": 2, "name": "Source Control", "kind": "scm", "managed": True}]
S: dict[str, Any] = {"credentials": {}, "jobs": {}, "events": {}, "services": {}, "fail_next": [], "next_job": 1, "next_cred": 1,
                    "extra_hosts": [], "extra_templates": [], "removed_templates": [], "activity": [], "next_activity": 1,
                    "notify": {}, "projects": {}}


def _load() -> None:
    try:
        d = json.loads(STATE_FILE.read_text())
        S["credentials"] = {int(k): v for k, v in d.get("credentials", {}).items()}
        S["services"] = d.get("services", {})
        S["next_cred"] = d.get("next_cred", 1)
        S["next_job"] = d.get("next_job", 1)
        S["extra_hosts"] = d.get("extra_hosts", [])
        for k in ("extra_templates", "removed_templates", "activity", "notify", "projects"):
            S[k] = d.get(k, S[k])
        S["next_activity"] = d.get("next_activity", 1)
        for t in S["extra_templates"]:
            for lb in t["summary_fields"]["labels"]["results"]:
                LABEL_IDS.setdefault(lb["name"], lb["id"])
    except Exception:
        pass


def _save() -> None:
    try:
        STATE_FILE.write_text(json.dumps({"credentials": S["credentials"], "services": S["services"],
                                          "next_cred": S["next_cred"], "next_job": S["next_job"],
                                          "extra_hosts": S["extra_hosts"], "extra_templates": S["extra_templates"],
                                          "removed_templates": S["removed_templates"], "activity": S["activity"][-3000:],
                                          "next_activity": S["next_activity"], "notify": S["notify"],
                                          "projects": S["projects"]}))
    except Exception:
        pass


_load()


def _templates() -> list[dict]:
    gone = set(S["removed_templates"])
    return [t for t in TEMPLATES if t["id"] not in gone] + S["extra_templates"]


def _projects() -> dict[int, dict]:
    return {**PROJECTS, **{int(k): v for k, v in S["projects"].items()}}


def _public(t: dict) -> dict:
    return {k: v for k, v in t.items() if not k.startswith("_")}


def _activity(operation: str, obj: str, ref: dict, changes: dict | None = None) -> None:
    """The controller's activity stream: every create / update / delete of a template, project or label."""
    with LOCK:
        aid = S["next_activity"]
        S["next_activity"] += 1
        S["activity"].append({"id": aid, "type": "activity_stream", "timestamp": _now(), "operation": operation,
                              "object1": obj, "object2": "", "changes": changes or {},
                              "summary_fields": {obj: [{"id": ref["id"], "name": ref.get("name", "")}],
                                                 "actor": {"id": 7, "username": "ops-admin"}}})
        S["activity"] = S["activity"][-3000:]


def _notify(kind: str, payload: dict) -> None:
    """A notification template of type webhook on 'success' (here: one URL for every project update), as AWX sends it."""
    n = S.get("notify") or {}
    if not n.get("url"):
        return
    def go():
        try:
            httpx.post(n["url"], json=payload, headers={"Content-Type": "application/json", **(n.get("headers") or {})},
                       timeout=10)
        except Exception:
            pass
    threading.Thread(target=go, daemon=True).start()


def _svc(host: str, service: str) -> str:
    return S["services"].setdefault(host, {}).setdefault(service, "running")


def _set_svc(host: str, service: str, state: str) -> None:
    S["services"].setdefault(host, {})[service] = state
    _save()


# ------------------------------------------------------------------ auth + paging
def _auth(request: Request) -> None:
    h = request.headers.get("authorization", "")
    if not h.startswith("Bearer ") or (TOKEN and h[7:] != TOKEN):
        raise HTTPException(401, {"detail": "Authentication credentials were not provided."})


def _page(rows: list[dict], request: Request) -> dict:
    q = dict(request.query_params)
    for k, v in q.items():
        if k in ("page_size", "page", "order_by") or k.endswith("__gt"):
            continue
        rows = [r for r in rows if str(r.get(k, "")).lower() == str(v).lower()]
    for k, v in q.items():
        if k.endswith("__gt"):
            f = k[:-4]
            rows = [r for r in rows if r.get(f, 0) > int(v)]
    if q.get("order_by"):
        rows = sorted(rows, key=lambda r: r.get(q["order_by"].lstrip("-"), 0), reverse=q["order_by"].startswith("-"))
    return {"count": len(rows), "next": None, "previous": None, "results": rows}


r = APIRouter()


@r.get("/ping/")
def ping() -> dict:
    return {"version": "24.6.1-emulator", "active_node": "awx-emulator", "install_uuid": "mi-lab", "ha": False}


@r.get("/me/")
def me(request: Request) -> dict:
    _auth(request)
    return {"count": 1, "results": [{"id": 7, "username": "svc-mi-platform", "is_superuser": False}]}


@r.get("/organizations/")
def orgs(request: Request) -> dict:
    _auth(request)
    return _page([{"id": 1, "name": "Northwind"}], request)


@r.get("/inventories/")
def inventories(request: Request) -> dict:
    _auth(request)
    return _page([{"id": 1, "name": "MI Lab", "organization": 1, "total_hosts": len(_hosts())}], request)


@r.get("/inventories/{iid}/hosts/")
def inv_hosts(iid: int, request: Request) -> dict:
    _auth(request)
    return _page(_hosts() if iid == 1 else [], request)


@r.post("/inventories/{iid}/hosts/")
async def inv_add_host(iid: int, request: Request) -> dict:
    """Add a host, as in AWX. A host without mi_emulated is real: ansible-runner connects to it over SSH / WinRM."""
    _auth(request)
    if iid != 1:
        raise HTTPException(404, {"detail": "Not found."})
    b = await request.json()
    name = str(b.get("name", "")).strip()
    if not name:
        raise HTTPException(400, {"name": ["This field is required."]})
    if any(h["name"] == name for h in _hosts()):
        raise HTTPException(400, {"__all__": ["Host with this Name and Inventory already exists."]})
    v = b.get("variables") or {}
    if isinstance(v, str):
        v = json.loads(v or "{}")
    v.setdefault("mi_emulated", False)
    with LOCK:
        hid = max([h["id"] for h in _hosts()] + [100]) + 1
        S["extra_hosts"].append({"id": hid, "name": name, "variables": v})
        _save()
    return _host(hid, name, v)


@r.patch("/hosts/{hid}/")
async def host_update(hid: int, request: Request) -> dict:
    """Change an added host's variables (as in AWX). Built-in lab hosts are fixed."""
    _auth(request)
    h = next((x for x in S["extra_hosts"] if x["id"] == hid), None)
    if not h:
        raise HTTPException(403 if any(x["id"] == hid for x in _hosts()) else 404,
                            {"detail": "The built-in lab hosts can't be changed." if hid < 100 else "Not found."})
    b = await request.json()
    v = b.get("variables")
    if v is not None:
        h["variables"] = json.loads(v) if isinstance(v, str) else v
        h["variables"].setdefault("mi_emulated", False)
    _save()
    return _host(h["id"], h["name"], h["variables"])


@r.delete("/hosts/{hid}/")
def host_delete(hid: int, request: Request):
    _auth(request)
    if not any(h["id"] == hid for h in S["extra_hosts"]):
        raise HTTPException(403 if any(h["id"] == hid for h in _hosts()) else 404,
                            {"detail": "The built-in lab hosts can't be deleted." if hid < 100 else "Not found."})
    with LOCK:
        S["extra_hosts"] = [h for h in S["extra_hosts"] if h["id"] != hid]
        _save()
    from fastapi.responses import Response
    return Response(status_code=204)


@r.get("/job_templates/")
def templates(request: Request) -> dict:
    _auth(request)
    rows = [_public(t) for t in _templates()]
    lab = request.query_params.get("labels__name")
    if lab:                                           # as AWX: ?labels__name=mi-remediation
        rows = [t for t in rows if any(x["name"] == lab for x in t["summary_fields"]["labels"]["results"])]
    q = request.query_params.get("search")
    if q:
        rows = [t for t in rows if q.lower() in (t["name"] + " " + t["description"]).lower()]
    keep = {k: v for k, v in request.query_params.items() if k not in ("labels__name", "search")}
    from starlette.datastructures import QueryParams
    request._query_params = QueryParams(keep)
    out = _page(rows, request)
    size = int(request.query_params.get("page_size") or 25)
    page = int(dict(request.query_params).get("page") or 1)
    res = out["results"]
    out["results"] = res[(page - 1) * size: page * size]
    out["next"] = (f"{request.url.path}?page={page + 1}&page_size={size}" + (f"&labels__name={lab}" if lab else "")) \
        if page * size < len(res) else None
    return out


@r.get("/job_templates/{tid}/")
def template(tid: int, request: Request) -> dict:
    _auth(request)
    t = next((t for t in _templates() if t["id"] == tid), None)
    if not t:
        raise HTTPException(404, {"detail": "Not found."})
    return _public(t)


@r.get("/job_templates/{tid}/survey_spec/")
def template_survey(tid: int, request: Request) -> dict:
    _auth(request)
    t = next((t for t in _templates() if t["id"] == tid), None)
    if not t:
        raise HTTPException(404, {"detail": "Not found."})
    return t.get("_survey") or {}


@r.get("/job_templates/{tid}/launch/")
def template_launch_info(tid: int, request: Request) -> dict:
    """What a launch needs (as AWX): which prompts are allowed, which survey variables are required."""
    _auth(request)
    t = next((t for t in _templates() if t["id"] == tid), None)
    if not t:
        raise HTTPException(404, {"detail": "Not found."})
    req = [q["variable"] for q in (t.get("_survey") or {}).get("spec", []) if q.get("required")]
    return {"can_start_without_user_input": not req, "ask_limit_on_launch": t["ask_limit_on_launch"],
            "ask_variables_on_launch": t["ask_variables_on_launch"], "ask_job_type_on_launch": t["ask_job_type_on_launch"],
            "ask_credential_on_launch": t["ask_credential_on_launch"], "survey_enabled": t["survey_enabled"],
            "variables_needed_to_start": req, "job_template_data": {"id": t["id"], "name": t["name"]}}


@r.post("/job_templates/")
async def template_create(request: Request) -> dict:
    """Create a job template (as AWX). Labels: {"labels": ["mi-remediation", "mi-service:redis"]} (AWX attaches them
    with POST /job_templates/{id}/labels/; one call here). Survey: {"survey_spec": {...}}."""
    _auth(request)
    b = await request.json()
    if not b.get("name") or not b.get("playbook"):
        raise HTTPException(400, {"name": ["This field is required."]})
    if any(t["name"] == b["name"] for t in _templates()):
        raise HTTPException(400, {"__all__": ["Job Template with this Name and Organization already exists."]})
    pid = int(b.get("project") or 1)
    proj = _projects().get(pid) or PROJECTS[1]
    with LOCK:
        tid = max([t["id"] for t in TEMPLATES + S["extra_templates"]] + [1000]) + 1
        t = _tpl(tid, b["name"], b["playbook"], b.get("description", ""), b.get("labels") or [], b.get("survey_spec"),
                 (proj["id"], proj["name"]))
        t["created"] = t["modified"] = _now()
        S["extra_templates"].append(t)
        _activity("create", "job_template", t)
        _save()
    return _public(t)


@r.patch("/job_templates/{tid}/")
async def template_update(tid: int, request: Request) -> dict:
    _auth(request)
    b = await request.json()
    t = next((t for t in S["extra_templates"] if t["id"] == tid), None)
    if not t:
        raise HTTPException(403 if tid < 1000 else 404, {"detail": "The built-in templates can't be changed." if tid < 1000 else "Not found."})
    with LOCK:
        changes = {}
        for k in ("name", "description", "playbook"):
            if k in b and b[k] != t[k]:
                changes[k] = [t[k], b[k]]
                t[k] = b[k]
        if "labels" in b:
            changes["labels"] = [[x["name"] for x in t["summary_fields"]["labels"]["results"]], b["labels"]]
            t["summary_fields"]["labels"] = _labels(b["labels"])
        if "survey_spec" in b:
            t["_survey"], t["survey_enabled"] = b["survey_spec"], bool(b["survey_spec"])
        t["modified"] = _now()
        _activity("update", "job_template", t, changes)
        _save()
    return _public(t)


@r.delete("/job_templates/{tid}/")
def template_delete(tid: int, request: Request):
    _auth(request)
    from fastapi.responses import Response
    with LOCK:
        t = next((t for t in _templates() if t["id"] == tid), None)
        if not t:
            raise HTTPException(404, {"detail": "Not found."})
        if tid < 1000:
            S["removed_templates"].append(tid)
        else:
            S["extra_templates"] = [x for x in S["extra_templates"] if x["id"] != tid]
        _activity("delete", "job_template", t)
        _save()
    return Response(status_code=204)


@r.get("/projects/")
def projects(request: Request) -> dict:
    _auth(request)
    return _page(list(_projects().values()), request)


@r.get("/projects/{pid}/")
def project(pid: int, request: Request) -> dict:
    _auth(request)
    p = _projects().get(pid)
    if not p:
        raise HTTPException(404, {"detail": "Not found."})
    return p


@r.post("/projects/{pid}/update/")
def project_update(pid: int, request: Request) -> dict:
    """A project update (SCM sync), as after a push to the playbook repository: new revision, activity stream entry
    and the success notification (webhook) to whoever subscribed."""
    _auth(request)
    p = dict(_projects().get(pid) or {})
    if not p:
        raise HTTPException(404, {"detail": "Not found."})
    import hashlib
    with LOCK:
        old = p["scm_revision"]
        p["scm_revision"] = hashlib.sha1(f"{old}{time.time()}".encode()).hexdigest()
        p["modified"] = p["last_updated"] = _now()
        S["projects"][str(pid)] = p
        uid = 9000 + S["next_activity"]
        _activity("update", "project", p, {"scm_revision": [old, p["scm_revision"]]})
        _save()
    _notify("project_update", {"id": uid, "name": p["name"], "url": f"{SELF}/#/jobs/project/{uid}", "status": "successful",
                               "project": p["name"], "project_id": pid, "scm_revision": p["scm_revision"],
                               "friendly_name": "Project Update", "started": _now(), "finished": _now()})
    return {"project_update": uid, "id": uid, "scm_revision": p["scm_revision"]}


@r.get("/activity_stream/")
def activity_stream(request: Request) -> dict:
    """?id__gt=<last seen>&order_by=id (the platform's watermark), or order_by=-id&page_size=1 for the latest."""
    _auth(request)
    q = dict(request.query_params)
    rows = list(S["activity"])
    if q.get("id__gt"):
        rows = [a for a in rows if a["id"] > int(q["id__gt"])]
    if q.get("object1"):
        rows = [a for a in rows if a["object1"] == q["object1"]]
    rows.sort(key=lambda a: a["id"], reverse=q.get("order_by", "id").startswith("-"))
    size = int(q.get("page_size") or 200)
    return {"count": len(rows), "next": None, "previous": None, "results": rows[:size]}


@r.get("/credential_types/")
def cred_types(request: Request) -> dict:
    _auth(request)
    return _page(CRED_TYPES, request)


def _cred_pub(c: dict) -> dict:
    return {k: v for k, v in c.items() if k != "inputs"} | {
        "inputs": {k: ("$encrypted$" if k in ("ssh_key_data", "password", "ssh_key_unlock", "become_password") else v)
                   for k, v in c["inputs"].items()}}


@r.get("/credentials/")
def creds(request: Request) -> dict:
    _auth(request)
    return _page([_cred_pub(c) for c in S["credentials"].values()], request)


@r.get("/credentials/{cid}/")
def cred(cid: int, request: Request) -> dict:
    _auth(request)
    if cid not in S["credentials"]:
        raise HTTPException(404, {"detail": "Not found."})
    return _cred_pub(S["credentials"][cid])


@r.post("/credentials/")
async def cred_create(request: Request) -> dict:
    _auth(request)
    b = await request.json()
    with LOCK:
        cid = S["next_cred"]
        S["next_cred"] += 1
        S["credentials"][cid] = {"id": cid, "name": b["name"], "description": b.get("description", ""),
                                 "credential_type": b.get("credential_type", 1), "organization": b.get("organization", 1),
                                 "inputs": b.get("inputs", {}), "created": _now(), "modified": _now()}
        _save()
    return _cred_pub(S["credentials"][cid])


@r.patch("/credentials/{cid}/")
async def cred_update(cid: int, request: Request) -> dict:
    _auth(request)
    b = await request.json()
    if cid not in S["credentials"]:
        raise HTTPException(404, {"detail": "Not found."})
    with LOCK:
        c = S["credentials"][cid]
        if "inputs" in b:
            c["inputs"] = b["inputs"]
        c["description"] = b.get("description", c["description"])
        c["modified"] = _now()
        _save()
    return _cred_pub(c)


@r.post("/job_templates/{tid}/launch/")
async def launch(tid: int, request: Request) -> dict:
    _auth(request)
    t = next((t for t in _templates() if t["id"] == tid), None)
    if not t:
        raise HTTPException(404, {"detail": "Not found."})
    b = await request.json()
    limit = [h.strip() for h in str(b.get("limit", "")).split(",") if h.strip()]
    known = {h["name"]: h for h in _hosts()}
    if not limit:
        raise HTTPException(400, {"limit": ["The platform always sends a limit; refusing to run on the whole inventory."]})
    bad = [h for h in limit if h not in known]
    if bad:
        raise HTTPException(400, {"limit": [f"Hosts not in inventory: {', '.join(bad)}"]})
    creds_ = [int(c) for c in b.get("credentials") or []]
    for c in creds_:
        if c not in S["credentials"]:
            raise HTTPException(400, {"credentials": [f"Credential {c} does not exist."]})
    xv = b.get("extra_vars") or {}
    if isinstance(xv, str):
        xv = json.loads(xv or "{}")
    xv = {**S.get("template_vars", {}).get(t["name"], {}), **xv}   # the template's own extra vars, as AWX merges them
    with LOCK:
        jid = S["next_job"]
        S["next_job"] += 1
        job = {"id": jid, "type": "job", "name": t["name"], "job_template": tid, "playbook": t["playbook"],
               "job_type": b.get("job_type", "run"), "limit": ",".join(limit), "extra_vars": json.dumps(xv),
               "status": "pending", "failed": False, "created": _now(), "started": None, "finished": None,
               "elapsed": 0.0, "job_explanation": "", "credentials": creds_, "host_summaries": {}}
        S["jobs"][jid] = job
        S["events"][jid] = []
        _save()
    threading.Thread(target=_run, args=(jid, [known[h] for h in limit], xv), daemon=True).start()
    return {"job": jid, "id": jid, "ignored_fields": {}, **{k: job[k] for k in ("status", "job_type", "limit")}}


@r.get("/jobs/{jid}/")
def job(jid: int, request: Request) -> dict:
    _auth(request)
    j = S["jobs"].get(jid)
    if not j:
        raise HTTPException(404, {"detail": "Not found."})
    return {k: v for k, v in j.items() if k != "host_summaries"}


@r.get("/jobs/{jid}/job_events/")
def job_events(jid: int, request: Request) -> dict:
    _auth(request)
    return _page(list(S["events"].get(jid, [])), request)


@r.get("/jobs/{jid}/job_host_summaries/")
def job_host_summaries(jid: int, request: Request) -> dict:
    _auth(request)
    j = S["jobs"].get(jid) or {}
    return _page([{"host_name": h, **v} for h, v in j.get("host_summaries", {}).items()], request)


@r.get("/jobs/{jid}/stdout/")
def job_stdout(jid: int, request: Request) -> dict:
    _auth(request)
    return {"content": "\n".join(e.get("stdout", "") for e in S["events"].get(jid, []) if e.get("stdout"))}


@r.post("/jobs/{jid}/cancel/")
def job_cancel(jid: int, request: Request) -> dict:
    _auth(request)
    j = S["jobs"].get(jid)
    if j and j["status"] in ("pending", "waiting", "running"):
        j["cancel"] = True
    return {}


app.include_router(r, prefix="/api/v2")
app.include_router(r, prefix="/api/controller/v2")


# ------------------------------------------------------------------ execution
def _ev(jid: int, event: str, host: str = "", task: str = "", res: dict | None = None, changed: bool = False,
        stdout: str = "") -> None:
    with LOCK:
        evs = S["events"][jid]
        evs.append({"id": jid * 100000 + len(evs) + 1, "counter": len(evs) + 1, "event": event, "host_name": host,
                    "changed": changed, "failed": event in ("runner_on_failed", "runner_on_unreachable"),
                    "task": task, "event_data": {"host": host, "task": task, "res": res or {}}, "stdout": stdout,
                    "created": _now()})


def _sap(method: str, path: str, body: dict | None = None) -> dict:
    h = {"Authorization": f"Bearer {LAB_TOKEN}"}
    resp = httpx.request(method, f"{SAP_URL}{path}", json=body if method == "POST" else None,
                         params=body if method == "GET" else None, headers=h, timeout=10)
    resp.raise_for_status()
    return resp.json()


def _emulate(jid: int, host: dict, playbook: str, xv: dict, check: bool, first: bool) -> tuple[str, bool, str]:
    """Play one host. Returns (state ok|failed|unreachable, changed, message)."""
    name = host["name"]
    v = json.loads(host["variables"])
    svc = str(xv.get("service") or ("W3SVC" if v.get("ansible_connection") == "winrm" else "orders-api"))
    if name in S["fail_next"]:
        S["fail_next"].remove(name)
        return "unreachable", False, f"Failed to connect to the host via {'winrm' if 'winrm' in str(v) else 'ssh'}: timed out"
    if playbook.startswith("sap_"):
        if not first:
            return "ok", False, "already done on the first host of the batch (application-level action)"
        job = xv.get("jobname", "ZBILL_MONTHEND")
        if playbook == "sap_cancel_job.yml":
            st = _sap("GET", "/basis/sm37/jobs", {"name": job})
            jobs = st.get("jobs") or []
            active = [j for j in jobs if str(j.get("status", "")).lower() == "active"]
            if not active:
                return "ok", False, f"{job}: no active job"
            if check:
                return "ok", True, f"would cancel {job} ({active[0].get('jobcount', '?')})"
            out = _sap("POST", f"/basis/sm37/jobs/{job}/{xv.get('jobcount') or active[0].get('jobcount', '09020001')}/cancel",
                       {"approval_id": xv.get("mi_step")})
            return "ok", True, f"{job} cancelled: {json.dumps(out)[:120]}"
        if playbook == "sap_restart_dialog_wps.yml":
            if check:
                return "ok", True, "would restart dialog work processes (SM50)"
            return "ok", True, f"dialog WPs restarted: {json.dumps(_sap('POST', '/basis/sm50/restart-dialog'))[:120]}"
        if playbook == "sap_reschedule_job.yml":
            if check:
                return "ok", True, f"would reschedule {job} at {xv.get('start', '22:00')} with {xv.get('parallel_tasks', 4)} tasks"
            body = {k: xv[k] for k in ("start", "parallel_tasks", "package_size") if k in xv}
            return "ok", True, f"rescheduled: {json.dumps(_sap('POST', f'/basis/sm37/jobs/{job}/reschedule', body))[:120]}"
    state = _svc(name, svc)
    if playbook in ("linux_restart_service.yml", "win_restart_service.yml"):
        if not check:
            _set_svc(name, svc, "running")
        return "ok", True, f"{svc} {'would be ' if check else ''}restarted (was {state})"
    if playbook == "linux_start_service.yml":
        if not check:
            _set_svc(name, svc, "running")
        return "ok", state != "running", f"{svc} started" if state != "running" else f"{svc} already running"
    if playbook == "linux_stop_service.yml":
        if not check:
            _set_svc(name, svc, "stopped")
        return "ok", state != "stopped", f"{svc} stopped"
    if playbook in ("linux_ping.yml", "win_ping.yml"):
        return "ok", False, "pong (emulated host)"
    if playbook in ("linux_check_service.yml", "win_check_service.yml"):
        return ("ok", False, f"{svc} is {state}") if state == "running" else ("failed", False, f"{svc} is {state}")
    return "failed", False, f"the emulator has no behaviour for {playbook}"


def _real(jid: int, hosts: list[dict], playbook: str, xv: dict, check: bool) -> dict[str, dict]:
    """Run the real playbook with ansible-runner (SSH / WinRM)."""
    import ansible_runner  # noqa: F401  (raises ImportError → the job errors with a clear message)
    j = S["jobs"][jid]
    cred = S["credentials"].get(j["credentials"][0]) if j["credentials"] else None
    if not cred:
        raise RuntimeError("no machine credential was given at launch")
    ci = cred["inputs"]
    pdd = pathlib.Path(tempfile.mkdtemp(prefix=f"awx-job-{jid}-"))
    try:
        (pdd / "project").mkdir()
        (pdd / "env").mkdir()
        (pdd / "inventory").mkdir()
        shutil.copy(PLAYBOOKS / playbook, pdd / "project" / playbook)
        inv = {"all": {"hosts": {}}}
        for h in hosts:
            v = json.loads(h["variables"])
            # what the playbooks read about a host: connection, lab service manager, health URL and its certificate
            # rule, and Lab/Real (mi_env: lab hosts accept a self-signed health URL certificate)
            hv = {k: v[k] for k in v if k.startswith("ansible_") or k in (
                "mi_lab_svc", "mi_health_url", "mi_health_validate_certs", "mi_env", "mi_ci")}
            hv["ansible_user"] = ci.get("username", "")
            if v.get("ansible_connection") in ("winrm", "psrp"):
                hv["ansible_password"] = ci.get("password", "")
                hv.setdefault("ansible_winrm_server_cert_validation", "ignore")
            inv["all"]["hosts"][h["name"]] = hv
        (pdd / "inventory" / "hosts.json").write_text(json.dumps(inv))
        if ci.get("ssh_key_data"):
            (pdd / "env" / "ssh_key").write_text(ci["ssh_key_data"].rstrip() + "\n")
        (pdd / "env" / "envvars").write_text(json.dumps({"ANSIBLE_HOST_KEY_CHECKING": "False",
                                                         "ANSIBLE_SSH_ARGS": "-o ControlMaster=no -o StrictHostKeyChecking=no"}))
        if ci.get("become_method"):
            xv = {**xv, "ansible_become_method": ci["become_method"]}
            if ci.get("become_password"):
                xv["ansible_become_password"] = ci["become_password"]
        summaries: dict[str, dict] = {}

        def handler(e: dict) -> bool:
            ev = e.get("event", "")
            d = e.get("event_data") or {}
            if ev in ("playbook_on_task_start", "runner_on_ok", "runner_on_failed", "runner_on_unreachable",
                      "runner_on_skipped", "playbook_on_stats", "playbook_on_play_start", "playbook_on_start"):
                _ev(jid, ev, d.get("host", ""), d.get("task", ""), d.get("res") or {}, bool((d.get("res") or {}).get("changed")),
                    e.get("stdout", ""))
            if ev == "playbook_on_stats":
                for h in hosts:
                    n = h["name"]
                    summaries[n] = {"ok": d.get("ok", {}).get(n, 0), "changed": d.get("changed", {}).get(n, 0),
                                    "failures": d.get("failures", {}).get(n, 0), "dark": d.get("dark", {}).get(n, 0),
                                    "skipped": d.get("skipped", {}).get(n, 0)}
                    summaries[n]["failed"] = bool(summaries[n]["failures"] or summaries[n]["dark"])
            return True

        def cancel_cb() -> bool:
            return bool(S["jobs"][jid].get("cancel"))

        res = ansible_runner.run(private_data_dir=str(pdd), playbook=playbook, extravars=xv, quiet=True,
                                 cmdline="--check --diff" if check else None, event_handler=handler,
                                 cancel_callback=cancel_cb, timeout=900, verbosity=int(j.get("verbosity") or 0) or None)
        if j.get("verbosity"):                    # traces keep the whole verbose output
            try:
                _ev(jid, "verbose", stdout=res.stdout.read())
            except Exception:
                pass
        if res.status == "canceled":
            raise InterruptedError("canceled")
        if not summaries:                         # ansible never got to the play: say why
            try:
                tail = (res.stdout.read() or "").strip().splitlines()[-6:]
            except Exception:
                tail = []
            raise RuntimeError(f"ansible-runner {res.status} (rc {res.rc}): " + " | ".join(tail)[-600:])
        return summaries
    finally:
        shutil.rmtree(pdd, ignore_errors=True)


def _run(jid: int, hosts: list[dict], xv: dict) -> None:
    j = S["jobs"][jid]
    j.update(status="running", started=_now())
    t0 = time.time()
    check = j["job_type"] == "check"
    play = j["playbook"]
    _ev(jid, "playbook_on_start", stdout=f"PLAY {'(check mode) ' if check else ''}[{j['name']}]")
    try:
        emu = [h for h in hosts if json.loads(h["variables"]).get("mi_emulated", True)]
        real = [h for h in hosts if h not in emu]
        if real:
            for n, s in _real(jid, real, play, xv, check).items():
                j["host_summaries"][n] = s
        task = {"sap_cancel_job.yml": "Cancel background job (SM37)", "sap_restart_dialog_wps.yml": "Restart dialog WPs (SM50)",
                "sap_reschedule_job.yml": "Reschedule background job (SM37)"}.get(play, play.replace(".yml", "").replace("_", " "))
        for i, h in enumerate(emu):
            if j.get("cancel"):
                raise InterruptedError("canceled")
            _ev(jid, "playbook_on_task_start", task="Gathering connection", stdout=f"TASK [{task}]")
            time.sleep(0.6)
            try:
                st, changed, msg = _emulate(jid, h, play, xv, check, i == 0)
            except Exception as exc:
                st, changed, msg = "failed", False, f"{type(exc).__name__}: {exc}"[:200]
            ev = {"ok": "runner_on_ok", "failed": "runner_on_failed", "unreachable": "runner_on_unreachable"}[st]
            _ev(jid, ev, h["name"], task, {"changed": changed, "msg": msg}, changed,
                f"{'changed' if changed and st == 'ok' else st}: [{h['name']}] {msg}")
            j["host_summaries"][h["name"]] = {"ok": 1 if st == "ok" else 0, "changed": int(changed and st == "ok"),
                                              "failures": int(st == "failed"), "dark": int(st == "unreachable"),
                                              "skipped": 0, "failed": st != "ok"}
        if emu:
            _ev(jid, "playbook_on_stats", stdout="PLAY RECAP")
        failed = any(s["failed"] for s in j["host_summaries"].values()) or len(j["host_summaries"]) < len(hosts)
        j.update(status="failed" if failed else "successful", failed=failed)
    except InterruptedError:
        j.update(status="canceled", failed=True, job_explanation="Job was canceled")
    except ImportError:
        j.update(status="error", failed=True,
                 job_explanation="ansible-runner is not installed in the AWX emulator: real hosts can't be reached")
    except Exception as exc:
        j.update(status="error", failed=True, job_explanation=f"{type(exc).__name__}: {exc}"[:400])
    j.update(finished=_now(), elapsed=round(time.time() - t0, 2))


# ------------------------------------------------------------------ lab controls
@app.get("/_lab/services")
def lab_services() -> dict:
    out = {}
    for h in _hosts():
        v = json.loads(h["variables"])
        if v.get("mi_emulated", True) and h["name"] not in ("vm-sap-app-01", "vm-sap-db-01"):
            svc = "W3SVC" if v.get("ansible_connection") == "winrm" else "orders-api"
            out[h["name"]] = {svc: _svc(h["name"], svc), **S["services"].get(h["name"], {})}
    return {"real_linux": REAL_LINUX, "services": out}


@app.get("/_lab/health/{host}/{service}")
def lab_health(host: str, service: str):
    from fastapi.responses import JSONResponse
    st = _svc(host, service)
    return JSONResponse({"host": host, "service": service, "state": st}, status_code=200 if st == "running" else 503)


@app.post("/_lab/break")
async def lab_break(request: Request) -> dict:
    b = await request.json()
    _set_svc(b["host"], b.get("service", "orders-api"), "stopped")
    return {"ok": True, "host": b["host"], "service": b.get("service", "orders-api"), "state": "stopped"}


@app.post("/_lab/template-vars")
async def lab_template_vars(request: Request) -> dict:
    """Set a template's own extra vars, e.g. {"template": "Linux - Restart service", "extra_vars": {"change_number":
    "CHG0012345"}} — as your AWX would carry the change your process raised. Empty extra_vars clears them."""
    b = await request.json()
    tv = S.setdefault("template_vars", {})
    if b.get("extra_vars"):
        tv[b["template"]] = b["extra_vars"]
    else:
        tv.pop(b["template"], None)
    return {"ok": True, "template_vars": tv}


@app.post("/_lab/notify")
async def lab_notify(request: Request) -> dict:
    """Where project-update notifications go: {"url": ".../api/hooks/awx", "headers": {"X-MI-Token": "…"}}. In a real
    AWX: Notifications → Add → type Webhook (target URL, HTTP headers), then on each project: Notifications → Success."""
    b = await request.json()
    S["notify"] = {"url": b.get("url", ""), "headers": b.get("headers") or {}}
    _save()
    return {"ok": True, "notify": {"url": S["notify"]["url"], "headers": list(S["notify"]["headers"])}}


@app.post("/_lab/catalog/generate")
async def lab_catalog_generate(request: Request) -> dict:
    """Scale test: add N job templates like a large estate has (per team and service), e.g. {"count": 3000}."""
    b = await request.json()
    n = max(1, min(int(b.get("count", 100)), 20000))
    teams = ["web", "payments", "orders", "identity", "search", "billing", "crm", "logistics", "hr", "data"]
    verbs = [("Restart", "linux.service.restart", "linux_restart_service.yml"),
             ("Start", "linux.service.start", "linux_start_service.yml"),
             ("Check", "host.service.status", "linux_check_service.yml")]
    with LOCK:
        base = max([t["id"] for t in TEMPLATES + S["extra_templates"]] + [1000])
        for i in range(n):
            team = teams[i % len(teams)]
            svc = f"{team}-svc{i // len(teams):04d}"
            verb, action, pb = verbs[i % len(verbs)]
            labels = [R, f"mi-action:{action}", L, f"mi-service:{svc}", f"mi-team:{team}"]
            t = _tpl(base + i + 1, f"{team.title()} - {verb} {svc}", pb, f"{verb} {svc} for the {team} team",
                     labels, _survey(svc), (2, "web-platform"))
            t["created"] = t["modified"] = _now()
            S["extra_templates"].append(t)
        _activity("create", "job_template", {"id": base + n, "name": f"{n} generated templates"})
        _save()
    return {"ok": True, "added": n, "total": len(_templates())}


@app.post("/_lab/catalog/reset")
def lab_catalog_reset() -> dict:
    with LOCK:
        S["extra_templates"], S["removed_templates"], S["projects"] = [], [], {}
        _activity("update", "job_template", {"id": 0, "name": "catalog reset"})
        _save()
    return {"ok": True, "total": len(_templates())}


@app.post("/_lab/fail-next")
async def lab_fail_next(request: Request) -> dict:
    b = await request.json()
    S["fail_next"].append(b["host"])
    return {"ok": True, "will_fail": S["fail_next"]}


@app.post("/_lab/reset")
def lab_reset() -> dict:
    S["services"] = {}
    S["fail_next"] = []
    _save()
    return {"ok": True}


# ------------------------------------------------------------------ connection trace (debug)
def _fp(key: str, passphrase: str = "") -> str:
    try:
        import base64
        import hashlib

        from cryptography.hazmat.primitives import serialization
        k = serialization.load_ssh_private_key(key.encode(), passphrase.encode() or None)
        pub = k.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
        return "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(pub.split()[1])).digest()).decode().rstrip("=")
    except Exception:
        return ""


@app.post("/_lab/trace")
async def lab_trace(request: Request) -> dict:
    """Every step between this emulator and a host, as ansible-runner would do it, read-only:
    inventory → tools → DNS → TCP → SSH banner → key login (ssh -vvv) → python3 → sudo → ansible ping (-vvv)."""
    _auth(request)
    import asyncio as _aio
    import socket
    import subprocess
    b = await request.json()
    steps: list[dict] = []

    def step(name, ok, detail="", hint="", raw="", ms=None):
        steps.append({"name": name, "ok": ok, "detail": detail, "hint": hint, "raw": raw[-12000:], "ms": ms, "where": "AWX emulator"})
        return ok

    h = next((x for x in _hosts() if x["name"] == b.get("host")), None)
    if not step("Host in the emulator's inventory", bool(h), (f"{h['name']}: {h['variables']}" if h else f"'{b.get('host')}' not found"),
                "" if h else "Admin → Hosts → Add to AWX inventory (or Sync hosts). The emulator keeps added hosts in "
                f"{STATE_FILE}: if that file was lost, add the host again."):
        return {"steps": steps}
    v = json.loads(h["variables"])
    if v.get("mi_emulated", True):
        step("Real or emulated", False, "this host is EMULATED: the emulator plays the playbook in memory and never connects to it",
             "for a real host, add it from Admin → Hosts (Add to AWX inventory makes it real); the lab-linux hosts are real only "
             "with LAB_LINUX_REAL=1")
        return {"steps": steps}
    step("Real or emulated", True, "real host: ansible-runner connects over " + ("WinRM" if v.get("ansible_connection") in ("winrm", "psrp") else "SSH"))
    # tools
    tools, missing = [], []
    try:
        import ansible_runner
        try:
            from importlib.metadata import version as _ver
            tools.append(f"ansible-runner {_ver('ansible-runner')}")
        except Exception:
            tools.append(f"ansible-runner {getattr(ansible_runner, '__version__', 'installed')}")
    except ImportError:
        missing.append("ansible-runner (pip install ansible-runner)")
    ap = shutil.which("ansible-playbook")
    if ap:
        out = subprocess.run([ap, "--version"], capture_output=True, text=True, timeout=30).stdout.splitlines()[:1]
        tools.append(f"{ap}: {out[0] if out else '?'}")
    else:
        missing.append("ansible-playbook (pip install ansible-core)")
    for t in ("ssh", "ssh-agent", "ssh-add"):
        (tools.append(f"{t}: {shutil.which(t)}") if shutil.which(t) else missing.append(f"{t} (install openssh-client)"))
    step("Tools in the emulator", not missing, "; ".join(tools) + (f" — MISSING: {', '.join(missing)}" if missing else ""),
         "install what is missing where the emulator runs (the docker image mi-awx-emulator has them all)" if missing else "")
    host, win = str(v.get("ansible_host") or h["name"]), v.get("ansible_connection") in ("winrm", "psrp")
    port = int(v.get("ansible_port") or (5986 if win else 22))
    # DNS
    t0 = time.time()
    try:
        ips = sorted({a[4][0] for a in await _aio.to_thread(socket.getaddrinfo, host, port, 0, socket.SOCK_STREAM)})
        step("Name resolution", True, f"{host} → {', '.join(ips)}", ms=int((time.time() - t0) * 1000))
    except OSError as exc:
        step("Name resolution", False, f"{host}: {exc}", "the emulator can't resolve this name: use the IP address in Admin → Hosts, "
             "or fix DNS / /etc/hosts where the emulator runs (in docker: inside the mock-awx container)", ms=int((time.time() - t0) * 1000))
        return {"steps": steps}
    # TCP + banner
    t0 = time.time()
    try:
        sock = await _aio.to_thread(socket.create_connection, (host, port), 6)
        ms = int((time.time() - t0) * 1000)
        step(f"TCP connection to port {port}", True, f"connected to {host}:{port}", ms=ms)
        if not win:
            sock.settimeout(6)
            try:
                banner = sock.recv(256).decode(errors="replace").strip()
            except OSError as exc:
                banner = f"(no banner: {exc})"
            step("SSH server answers", banner.startswith("SSH-"), banner,
                 "" if banner.startswith("SSH-") else "something else listens on this port, or a proxy/firewall cuts the session")
        sock.close()
    except OSError as exc:
        txt = str(exc)
        hint = ("nothing listens on that port: is sshd running (systemctl status ssh)? right port?" if "refused" in txt.lower()
                else "no answer: a firewall / security group / routing blocks the emulator from the host (in docker, can the "
                     "mock-awx container reach that network?)" if "timed out" in txt.lower()
                else "no route from the emulator to that address")
        step(f"TCP connection to port {port}", False, f"{host}:{port}: {txt}", hint, ms=int((time.time() - t0) * 1000))
        return {"steps": steps}
    if win:
        step("WinRM", None, "TCP is open; the login itself is tested by the Ansible step below")
    # credential
    cred = S["credentials"].get(int(b.get("credential") or 0))
    if not step("Machine credential given", bool(cred), (f"{cred['name']} (id {cred['id']}): user '{cred['inputs'].get('username', '')}'"
                + (f", key {_fp(cred['inputs']['ssh_key_data'], cred['inputs'].get('ssh_key_unlock', ''))}" if cred and cred['inputs'].get('ssh_key_data') else "")
                + (", password" if cred and cred['inputs'].get('password') else "")) if cred else f"credential {b.get('credential')} does not exist here",
                "" if cred else "Admin → Vault & credentials → Push to AWX (the emulator may have lost it)"):
        return {"steps": steps}
    ci = cred["inputs"]
    user = ci.get("username", "")
    if not win:
        if not ci.get("ssh_key_data"):
            step("SSH key login", None, "the credential has no SSH key (password login is tested by the Ansible step)")
        else:
            d = tempfile.mkdtemp(prefix="mi-trace-")
            try:
                kf = os.path.join(d, "key")
                with open(kf, "w") as f:
                    f.write(ci["ssh_key_data"].rstrip() + "\n")
                os.chmod(kf, 0o600)
                remote = ("echo MI_LOGIN_OK; id -un; (command -v python3 && python3 -V) 2>&1 || echo MI_NO_PYTHON; "
                          "sudo -n true 2>&1 && echo MI_SUDO_OK || echo MI_SUDO_NO")
                cmd = ["ssh", "-vvv", "-i", kf, "-p", str(port), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                       "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null", "-o", "ConnectTimeout=8",
                       f"{user}@{host}", remote]
                t0 = time.time()
                p = await _aio.to_thread(subprocess.run, cmd, capture_output=True, text=True, timeout=40)
                ms = int((time.time() - t0) * 1000)
                err, out = p.stderr, p.stdout
                log = "\n".join(line for line in err.splitlines() if not line.startswith("debug3:"))
                offered = [line.split("Offering public key:", 1)[1].strip() for line in err.splitlines() if "Offering public key:" in line]
                methods = next((line.split("can continue:", 1)[1].strip() for line in err.splitlines() if "can continue:" in line), "")
                ok = "MI_LOGIN_OK" in out
                if ok:
                    step("SSH key login", True, f"logged in as {user} with key {_fp(ci['ssh_key_data'], ci.get('ssh_key_unlock', ''))}", raw=log, ms=ms)
                else:
                    why = ("the host refused the key" if "Permission denied" in err else
                           "host key / protocol problem" if "Host key" in err else err.strip().splitlines()[-1] if err.strip() else f"exit {p.returncode}")
                    step("SSH key login", False, f"{why}. Offered: {', '.join(offered) or 'no key'}; server allows: {methods or '?'}",
                         f"put the public key of this credential's vault secret in /home/{user}/.ssh/authorized_keys on {host} "
                         f"(Admin → Vault → Copy public key), owned by {user}, .ssh 700 and authorized_keys 600; check the user "
                         f"name '{user}' exists; if you replaced the key in the vault, press Push to AWX. The host's "
                         "/var/log/auth.log (or journalctl -u ssh) says why it refused.", raw=log, ms=ms)
                    return {"steps": steps}
                lines = out.splitlines()
                py = next((x for x in lines if x.startswith("Python 3")), "")
                step("Python 3 on the host", bool(py) and "MI_NO_PYTHON" not in out, py or "python3 not found",
                     "" if py else "Ansible needs Python 3 on the host: install python3")
                sudo_ok = "MI_SUDO_OK" in out
                step("sudo without a password", sudo_ok, "sudo -n true works" if sudo_ok else
                     next((x for x in lines if "sudo" in x.lower() and "MI_" not in x), "sudo asks for a password"),
                     "" if sudo_ok else f"add /etc/sudoers.d/{user} with '{user} ALL=(ALL) NOPASSWD: ALL', or put a "
                     "become_password in the vault secret and push the credential again")
            finally:
                shutil.rmtree(d, ignore_errors=True)
    # ansible ping
    play = "win_ping.yml" if win else "linux_ping.yml"
    if not (PLAYBOOKS / play).exists() or missing:
        step("Ansible ping", None, "skipped: " + ("tools missing" if missing else f"{play} not found in {PLAYBOOKS}"))
        return {"steps": steps}
    jid = None
    with LOCK:
        jid = S["next_job"]
        S["next_job"] += 1
        S["jobs"][jid] = {"id": jid, "type": "job", "name": "MI connection trace", "job_template": 0, "playbook": play,
                          "job_type": "run", "limit": h["name"], "extra_vars": "{}", "status": "running", "failed": False,
                          "created": _now(), "started": _now(), "finished": None, "elapsed": 0, "job_explanation": "",
                          "credentials": [cred["id"]], "host_summaries": {}, "verbosity": 3}
        S["events"][jid] = []
    t0 = time.time()
    try:
        summ = await _aio.to_thread(_real, jid, [h], play, {}, False)
        ok = bool(summ) and not any(x["failed"] for x in summ.values())
        S["jobs"][jid].update(status="successful" if ok else "failed")
        raw = "\n".join(e.get("stdout", "") for e in S["events"][jid] if e.get("stdout"))
        step("Ansible ping (as a job would run it)", ok, f"job {jid}: {'ok' if ok else 'failed'}", "" if ok else
             "see the output: UNREACHABLE = connection/login, FAILED on 'sudo works' = privilege escalation", raw=raw,
             ms=int((time.time() - t0) * 1000))
    except Exception as exc:
        S["jobs"][jid].update(status="error")
        raw = "\n".join(e.get("stdout", "") for e in S["events"].get(jid, []) if e.get("stdout"))
        step("Ansible ping (as a job would run it)", False, f"{type(exc).__name__}: {exc}"[:600],
             "ansible-runner could not run the playbook: the message says why", raw=raw, ms=int((time.time() - t0) * 1000))
    return {"steps": steps}
