"""Governance screen API: record search across the audit log, sign-ins, incident decisions, agent tool calls and
outbound API calls; CSV export; log integrity (hash chain), SIEM forwarding status; unlocking locked accounts.
The audit log, sign-ins and integrity are for admins; the other records for every signed-in user."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import Response

from mi import access, governance, runtime

router = APIRouter()
FILTER_KEYS = ("q", "who", "incident", "from", "to", "area", "result", "method", "status", "tier", "agent", "connector")


def _user(request: Request) -> tuple[dict, bool]:
    from mi.api.app import need_user
    u = need_user(request)
    return u, access.is_admin(u)


def _kind(request: Request, kind: str) -> dict:
    u, is_admin = _user(request)
    if kind not in governance.KINDS:
        raise HTTPException(404, f"unknown record type {kind}")
    if kind not in governance.allowed_kinds(is_admin):
        raise HTTPException(403, f"{governance.KINDS[kind]['label']} is for admins")
    return u


def _filters(request: Request) -> dict:
    f = {k: request.query_params.get(k) for k in FILTER_KEYS if request.query_params.get(k)}
    for k in ("from", "to"):
        if k in f:
            try:
                datetime.fromisoformat(f[k])
            except ValueError:
                raise HTTPException(400, f"'{k}' must be a date (YYYY-MM-DD) or ISO date-time")
    return f


@router.get("/api/governance/kinds")
def kinds(request: Request) -> dict:
    u, is_admin = _user(request)
    return {"admin": is_admin, "kinds": [{"kind": k, "label": governance.KINDS[k]["label"], "admin": governance.KINDS[k]["admin"]}
                                         for k in governance.allowed_kinds(is_admin)]}


@router.get("/api/governance/records/{kind}")
def records(request: Request, kind: str, limit: int = 50, offset: int = 0) -> dict:
    _kind(request, kind)
    res = governance.records(kind, _filters(request), limit, offset)
    res["facets"] = governance.facets(kind)
    return res


@router.get("/api/governance/export/{kind}")
def export(request: Request, kind: str) -> Response:
    u = _kind(request, kind)
    f = _filters(request)
    body = governance.export_csv(kind, f)
    if governance.KINDS[kind]["admin"]:                        # exporting the trail is itself on the trail
        runtime.audit(f"{u.get('display', u['name'])} ({u['auth']})", "governance", kind,
                      "exported CSV" + (f" (filters: {', '.join(f'{k}={v}' for k, v in f.items())})" if f else ""))
    name = f"{kind}-{datetime.now().strftime('%Y%m%d-%H%M')}.csv"
    return Response(body, media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/api/governance/search")
def search(request: Request) -> dict:
    u, is_admin = _user(request)
    f = _filters(request)
    q = f.get("q", "")
    if not q:
        return {"q": "", "counts": {}}
    return {"q": q, "counts": governance.counts(q, governance.allowed_kinds(is_admin), f)}


def _admin(request: Request) -> dict:
    u, is_admin = _user(request)
    if not is_admin:
        raise HTTPException(403, "Admin only")
    return u


@router.get("/api/governance/integrity")
def integrity(request: Request) -> dict:
    _admin(request)
    after, minutes = governance._lock_policy()
    return {"chains": governance.verify_all(), "forward": governance.forward_status(), "locked": governance.locked_accounts(),
            "lock_policy": {"after": after, "minutes": minutes}}


@router.get("/api/governance/locked")
def locked(request: Request) -> list[dict]:
    _admin(request)
    return governance.locked_accounts()


@router.post("/api/governance/unlock")
def unlock(request: Request, body: dict = Body(...)) -> dict:
    u = _admin(request)
    login = str(body.get("login") or "").strip()
    if not login:
        raise HTTPException(400, "login required")
    governance.unlock(login, f"{u.get('display', u['name'])} ({u['auth']})")
    return {"ok": True, "state": governance.lock_state(login)}


@router.post("/api/governance/forward")
def forward(request: Request) -> dict:
    _admin(request)
    return governance.forward_once()
