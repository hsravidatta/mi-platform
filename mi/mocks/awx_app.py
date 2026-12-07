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
POST /_lab/reset. Run: uvicorn mi.mocks.awx_app:app --port 8900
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


def _tpl(i: int, name: str, playbook: str, desc: str) -> dict:
    return {"id": i, "type": "job_template", "name": name, "description": desc, "playbook": playbook, "inventory": 1,
            "project": 1, "job_type": "run", "ask_limit_on_launch": True, "ask_variables_on_launch": True,
            "ask_job_type_on_launch": True, "ask_credential_on_launch": True, "become_enabled": True,
            "summary_fields": {"inventory": {"id": 1, "name": "MI Lab"}, "project": {"id": 1, "name": "mi-runbooks"}}}


TEMPLATES = [
    _tpl(1, "SAP - Cancel background job", "sap_cancel_job.yml", "SM37 cancel via sapcontrol/RFC"),
    _tpl(2, "SAP - Restart dialog work processes", "sap_restart_dialog_wps.yml", "SM50 restart dialog WPs"),
    _tpl(3, "SAP - Reschedule background job", "sap_reschedule_job.yml", "Reschedule off-peak, lower parallelism"),
    _tpl(4, "Linux - Restart service", "linux_restart_service.yml", "systemd restart (or lab service manager)"),
    _tpl(5, "Linux - Check service", "linux_check_service.yml", "Fails unless the service is active and healthy"),
    _tpl(6, "Linux - Start service", "linux_start_service.yml", "Rollback: make sure the service is started"),
    _tpl(7, "Linux - Stop service", "linux_stop_service.yml", "Lab fault injection: stop a service"),
    _tpl(8, "Windows - Restart service", "win_restart_service.yml", "win_service restart over WinRM"),
    _tpl(9, "Windows - Check service", "win_check_service.yml", "Fails unless the Windows service is running"),
    _tpl(10, "Linux - Ping", "linux_ping.yml", "Connection test: SSH, Python, sudo"),
    _tpl(11, "Windows - Ping", "win_ping.yml", "Connection test: WinRM"),
]
CRED_TYPES = [{"id": 1, "name": "Machine", "kind": "ssh", "managed": True},
              {"id": 2, "name": "Source Control", "kind": "scm", "managed": True}]
S: dict[str, Any] = {"credentials": {}, "jobs": {}, "events": {}, "services": {}, "fail_next": [], "next_job": 1, "next_cred": 1,
                    "extra_hosts": []}


def _load() -> None:
    try:
        d = json.loads(STATE_FILE.read_text())
        S["credentials"] = {int(k): v for k, v in d.get("credentials", {}).items()}
        S["services"] = d.get("services", {})
        S["next_cred"] = d.get("next_cred", 1)
        S["next_job"] = d.get("next_job", 1)
        S["extra_hosts"] = d.get("extra_hosts", [])
    except Exception:
        pass


def _save() -> None:
    try:
        STATE_FILE.write_text(json.dumps({"credentials": S["credentials"], "services": S["services"],
                                          "next_cred": S["next_cred"], "next_job": S["next_job"],
                                          "extra_hosts": S["extra_hosts"]}))
    except Exception:
        pass


_load()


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
    return _page(TEMPLATES, request)


@r.get("/job_templates/{tid}/")
def template(tid: int, request: Request) -> dict:
    _auth(request)
    t = next((t for t in TEMPLATES if t["id"] == tid), None)
    if not t:
        raise HTTPException(404, {"detail": "Not found."})
    return t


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
    t = next((t for t in TEMPLATES if t["id"] == tid), None)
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
            hv = {k: v[k] for k in v if k.startswith("ansible_") or k in ("mi_lab_svc",)}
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
                                 cancel_callback=cancel_cb, timeout=900)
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
