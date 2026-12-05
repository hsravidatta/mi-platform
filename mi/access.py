"""Identity and access for the MI Cockpit: roles, permissions, approval domains, and the mapping of local and
Microsoft Entra ID sign-ins to one person + one role (config/access.yaml)."""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from mi.config import settings

FILE = Path(os.environ.get("ACCESS_FILE", Path(__file__).resolve().parent.parent / "config" / "access.yaml"))
FALLBACK_ROLE = "elt_viewer"


@lru_cache(maxsize=1)
def config() -> dict:
    return yaml.safe_load(FILE.read_text())


def roles() -> dict[str, dict]:
    return config()["roles"]


def _person(**match: str) -> dict | None:
    for p in config().get("users", []):
        for key, val in match.items():
            if val and str(p.get(key, "")).lower() == str(val).lower():
                return p
    return None


def _identity(person: dict | None, login: str, role: str, auth: str, **extra: Any) -> dict:
    role = role if role in roles() else FALLBACK_ROLE
    return {"name": login, "display": (person or {}).get("name") or login, "team": (person or {}).get("team") or "",
            "upn": (person or {}).get("upn") or extra.get("upn"), "role": role, "auth": auth,
            "role_label": roles()[role]["label"], **{k: v for k, v in extra.items() if k != "upn"}}


# ------------------------------------------------------------------ local sign-in
def local_login(login: str, password: str) -> dict | None:
    import hmac
    creds = settings.users().get(login)
    if not creds or not hmac.compare_digest(creds[0], password):
        return None
    person = _person(login=login)
    return _identity(person, login, (person or {}).get("role") or creds[1], "local")


def by_login(login: str) -> dict:
    person = _person(login=login)
    creds = settings.users().get(login)
    return _identity(person, login, (person or {}).get("role") or (creds[1] if creds else FALLBACK_ROLE), "local")


# ------------------------------------------------------------------ Entra ID sign-in (claims → person + role)
def entra_identity(claims: dict) -> dict | None:
    """Map validated ID-token claims to an MI identity. Precedence: listed user (by UPN/email) → app roles → groups
    → default_role. Returns None if the user is unlisted and allow_unlisted is false."""
    e = config().get("entra", {})
    upn = claims.get("preferred_username") or claims.get("upn") or claims.get("email") or ""
    person = _person(upn=upn)
    role, source = None, ""
    if person:
        role, source = person["role"], "user list"
    if not role:
        for r in claims.get("roles") or []:
            if r in (e.get("app_roles") or {}):
                role, source = e["app_roles"][r], f"app role {r}"
                break
    if not role:
        for g in claims.get("groups") or []:
            if g in (e.get("groups") or {}):
                role, source = e["groups"][g], f"group {g}"
                break
    if not role:
        if not e.get("allow_unlisted", True):
            return None
        role, source = e.get("default_role", FALLBACK_ROLE), "default role"
    login = (person or {}).get("login") or upn.split("@")[0]
    ident = _identity(person, login, role, "entra", upn=upn, role_source=source)
    if not person:
        ident["display"] = claims.get("name") or login
    return ident


# ------------------------------------------------------------------ permissions
def can(role: str, action: str) -> bool:
    return action in roles().get(role, {}).get("can", [])


def domain_of(approval: dict) -> str:
    if str(approval.get("id", "")).endswith("-declare"):
        return "mi"
    action = str((approval.get("step") or {}).get("action") or "")
    for dom, prefixes in config().get("domains", {}).items():
        if any(action.startswith(p) for p in prefixes):
            return dom
    return "application"


def can_decide(role: str, approval: dict) -> tuple[bool, str]:
    a = roles().get(role, {}).get("approve", {})
    dom, tier = domain_of(approval), int(approval.get("tier", 3))
    if tier > a.get("max_tier", 0):
        return False, f"{roles()[role]['label'] if role in roles() else role} can approve up to Tier {a.get('max_tier', 0)}"
    if dom not in a.get("domains", []):
        return False, f"{roles()[role]['label'] if role in roles() else role} cannot approve {dom} actions"
    return True, ""


def who_can_decide(approval: dict) -> list[str]:
    return [r["label"] for k, r in roles().items() if can_decide(k, approval)[0]]


def permissions(role: str) -> dict:
    r = roles().get(role, roles()[FALLBACK_ROLE])
    return {"role": role, "label": r["label"], "description": r["description"],
            "approve_max_tier": r["approve"]["max_tier"], "approve_domains": r["approve"]["domains"], "can": r["can"]}
