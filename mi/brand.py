"""White-labelling: the product name and a logo for the dark and the light theme (Admin ▸ General & branding).

Logos are served at /brand/logo/<dark|light> without sign-in (the login page shows them). SVG is accepted because most
logos are SVG; it is only ever shown through <img>, and served with a Content-Security-Policy that blocks scripts, so
opening it directly can't run anything either.
"""
from __future__ import annotations

from mi import db

SQL = """
CREATE TABLE IF NOT EXISTS mi_brand_asset (
  key TEXT PRIMARY KEY,           -- logo_dark | logo_light
  data BYTEA NOT NULL,
  ctype TEXT NOT NULL,
  updated_by TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""
MAX = 1024 * 1024
MODES = ("dark", "light")


class BrandError(ValueError):
    pass


def init() -> None:
    db.q(SQL)


def sniff(data: bytes) -> str:
    head = data[:512].lstrip()
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in data[:2048]):
        return "image/svg+xml"
    raise BrandError("Use a PNG, JPEG, WebP or SVG image")


def save(mode: str, data: bytes, by: str) -> None:
    if mode not in MODES:
        raise BrandError("mode must be dark or light")
    if not data:
        raise BrandError("The file is empty")
    if len(data) > MAX:
        raise BrandError("The logo is larger than 1 MB")
    ctype = sniff(data)
    db.q("INSERT INTO mi_brand_asset (key, data, ctype, updated_by) VALUES (%s,%s,%s,%s) ON CONFLICT (key) DO UPDATE "
         "SET data=EXCLUDED.data, ctype=EXCLUDED.ctype, updated_by=EXCLUDED.updated_by, updated_at=now()",
         (f"logo_{mode}", data, ctype, by))


def remove(mode: str) -> None:
    db.q("DELETE FROM mi_brand_asset WHERE key=%s", (f"logo_{mode}",))


def get(mode: str) -> tuple[bytes, str] | None:
    r = db.q1("SELECT data, ctype FROM mi_brand_asset WHERE key=%s", (f"logo_{mode}",))
    return (bytes(r["data"]), r["ctype"]) if r else None


def info() -> dict:
    from mi.config import settings
    rows = {r["key"]: r for r in db.q("SELECT key, ctype, updated_at FROM mi_brand_asset")}
    out = {"name": settings.brand_name or "MI Cockpit", "show_name": settings.brand_show_name}
    for m in MODES:
        r = rows.get(f"logo_{m}")
        out[m] = f"/brand/logo/{m}?v={int(r['updated_at'].timestamp())}" if r else None
    return out
