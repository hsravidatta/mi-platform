"""The signed-in person's profile: theme and photo (upload or sync from Microsoft 365)."""
from __future__ import annotations

from fastapi import APIRouter, Body, File, HTTPException, Request, UploadFile
from fastapi.responses import Response

from mi import access, db, m365, profile

router = APIRouter()


def _user(request: Request) -> dict:
    from mi.api.app import need_user
    return need_user(request)


def _view(u: dict) -> dict:
    p = profile.get(u["name"])
    ver = int(p["photo_updated"].timestamp()) if p.get("photo_updated") else 0
    return {"login": u["name"], "display": u.get("display", u["name"]), "upn": u.get("upn"), "team": u.get("team", ""),
            "role": u["role"], "role_label": u.get("role_label", u["role"]), "admin": access.is_admin(u),
            "auth": u.get("auth", "local"), "theme": p["theme"], "has_photo": bool(p["has_photo"]),
            "photo_source": p["photo_source"],
            "photo_url": f"/api/profile/photo/{u['name']}?v={ver}" if p["has_photo"] else None,
            "m365": m365.status(u["name"]) if m365.mode() != "off" else {"connected": False, "mode": "off"},
            "allow_impersonation": bool((db.q1("SELECT allow_impersonation FROM mi_user WHERE login=%s", (u["name"],)) or {}).get("allow_impersonation"))}


@router.get("/api/profile")
def get_profile(request: Request) -> dict:
    return _view(_user(request))


@router.put("/api/profile")
def put_profile(request: Request, body: dict = Body(...)) -> dict:
    u = _user(request)
    if "theme" in body:
        try:
            profile.set_theme(u["name"], str(body["theme"]))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    return _view(u)


@router.get("/api/profile/photo/{login}")
def get_photo(request: Request, login: str) -> Response:
    _user(request)                                   # any signed-in person may see colleagues' photos
    p = profile.photo(login)
    if not p:
        raise HTTPException(404, "no photo")
    data, ctype, _ = p
    return Response(data, media_type=ctype, headers={"Cache-Control": "private, max-age=86400",
                                                     "X-Content-Type-Options": "nosniff",
                                                     "Content-Security-Policy": "default-src 'none'"})


@router.post("/api/profile/photo")
async def upload_photo(request: Request, file: UploadFile = File(...)) -> dict:
    u = _user(request)
    data = await file.read(profile.MAX_PHOTO + 1)
    try:
        profile.save_photo(u["name"], data, "upload")
    except profile.PhotoError as exc:
        raise HTTPException(400, str(exc)) from exc
    return _view(u)


@router.post("/api/profile/photo/sync")
def sync_photo(request: Request) -> dict:
    u = _user(request)
    try:
        profile.sync_from_m365(u["name"])
    except profile.PhotoError as exc:
        raise HTTPException(409, str(exc)) from exc
    except RuntimeError as exc:                      # token expired / Graph error
        raise HTTPException(502, str(exc)) from exc
    return _view(u)


@router.delete("/api/profile/photo")
def delete_photo(request: Request) -> dict:
    u = _user(request)
    profile.remove_photo(u["name"])
    return _view(u)
