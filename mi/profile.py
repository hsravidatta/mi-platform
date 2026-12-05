"""Per-person profile preferences: theme and profile photo (uploaded, or synced from Microsoft 365 via Graph)."""
from __future__ import annotations

import datetime as dt

import httpx

from mi import db, m365, runtime

SQL = """
CREATE TABLE IF NOT EXISTS mi_profile (
  login TEXT PRIMARY KEY,
  theme TEXT NOT NULL DEFAULT 'dark',          -- dark | light | system
  photo BYTEA,
  photo_type TEXT,
  photo_source TEXT,                           -- upload | m365
  photo_updated TIMESTAMPTZ
);
"""
THEMES = ("dark", "light", "system")
MAX_PHOTO = 2 * 1024 * 1024
# magic bytes → media type; SVG and anything else is refused (an SVG can carry script)
MAGIC = [(b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF87a", "image/gif"),
         (b"GIF89a", "image/gif")]


class PhotoError(ValueError):
    pass


def init() -> None:
    db.q(SQL)


def sniff(data: bytes) -> str:
    for sig, t in MAGIC:
        if data.startswith(sig):
            return t
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise PhotoError("Use a PNG, JPEG, GIF or WebP image")


def get(login: str) -> dict:
    r = db.q1("SELECT theme, photo_type IS NOT NULL AS has_photo, photo_source, photo_updated FROM mi_profile WHERE login=%s",
              (login,))
    return r or {"theme": "dark", "has_photo": False, "photo_source": None, "photo_updated": None}


def set_theme(login: str, theme: str) -> None:
    if theme not in THEMES:
        raise ValueError(f"theme must be one of {', '.join(THEMES)}")
    db.q("INSERT INTO mi_profile (login, theme) VALUES (%s,%s) ON CONFLICT (login) DO UPDATE SET theme=EXCLUDED.theme",
         (login, theme))


def photo(login: str) -> tuple[bytes, str, dt.datetime] | None:
    r = db.q1("SELECT photo, photo_type, photo_updated FROM mi_profile WHERE login=%s AND photo IS NOT NULL", (login,))
    return (bytes(r["photo"]), r["photo_type"], r["photo_updated"]) if r else None


def save_photo(login: str, data: bytes, source: str) -> dict:
    if not data:
        raise PhotoError("The file is empty")
    if len(data) > MAX_PHOTO:
        raise PhotoError("The photo is larger than 2 MB")
    t = sniff(data)
    db.q("INSERT INTO mi_profile (login, photo, photo_type, photo_source, photo_updated) VALUES (%s,%s,%s,%s,now()) "
         "ON CONFLICT (login) DO UPDATE SET photo=EXCLUDED.photo, photo_type=EXCLUDED.photo_type, "
         "photo_source=EXCLUDED.photo_source, photo_updated=now()", (login, data, t, source))
    return get(login)


def remove_photo(login: str) -> None:
    db.q("UPDATE mi_profile SET photo=NULL, photo_type=NULL, photo_source=NULL, photo_updated=now() WHERE login=%s",
         (login,))


def sync_from_m365(login: str) -> dict:
    """GET /me/photo/$value with the person's delegated token (User.Read is enough)."""
    if not m365.status(login).get("connected"):
        raise PhotoError("Connect Microsoft 365 first")
    tok = m365.access_token(login)
    with httpx.Client(timeout=20, verify=runtime.verify(), trust_env=True) as c:
        r = c.get(f"{m365.graph_url()}/me/photo/$value", headers={"Authorization": f"Bearer {tok}"})
    if r.status_code == 404:
        raise PhotoError("Your Microsoft 365 account has no profile photo")
    if r.status_code >= 400:
        raise PhotoError(f"Microsoft Graph answered HTTP {r.status_code}")
    return save_photo(login, r.content, "m365")
