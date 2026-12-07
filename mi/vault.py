"""Secrets for remediation: SSH keys, WinRM passwords, the AWX token.

Providers (Admin → Remediation → Vault):
    local      in the platform's database, encrypted (Fernet, the same key as other Admin secrets). For demos and
               small installations without a vault.
    hashicorp  HashiCorp Vault or OpenBao, KV version 2; token or AppRole sign-in; optional namespace.
    azure      Azure Key Vault; the platform signs in with an app registration (client credentials).

A secret is a small JSON object addressed by name, e.g. "lab-linux-ssh" →
    {"username": "mi-automation", "ssh_key": "-----BEGIN OPENSSH PRIVATE KEY-----…", "passphrase": ""}
    {"username": "NORTHWIND\\svc-mi", "password": "…"}                       (WinRM)
    {"token": "…"}                                                              (AWX)
In HashiCorp Vault it is the KV path <prefix><name>; in Azure Key Vault the secret <name> holds the JSON.

Secret values never go back to the browser: listing returns names, kinds, the fields present, the user name and,
for SSH keys, the public key and its fingerprint.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from typing import Any

import httpx

from mi import db

SQL = """
CREATE TABLE IF NOT EXISTS mi_vault_secret (
  name TEXT PRIMARY KEY,
  kind TEXT NOT NULL,                     -- ssh_key | password | token | other
  data_enc TEXT NOT NULL,
  meta JSONB NOT NULL DEFAULT '{}',
  updated_by TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""
NAME_RE = r"^[a-z0-9][a-z0-9-]{0,62}$"
KINDS = ("ssh_key", "password", "token", "other")


class VaultError(Exception):
    pass


def init() -> None:
    db.q(SQL)


def _get(key: str, default: Any = None) -> Any:
    from mi import runtime
    v = runtime.get(key)
    return default if v in (None, "") else v


def provider() -> str:
    return str(_get("vault_provider", "local"))


# ------------------------------------------------------------------ helpers
def _kind(data: dict) -> str:
    if data.get("ssh_key"):
        return "ssh_key"
    if data.get("password"):
        return "password"
    if data.get("token"):
        return "token"
    return "other"


def ssh_public(private_pem: str, passphrase: str = "") -> tuple[str, str]:
    """(public key in OpenSSH format, SHA256 fingerprint) of a private key; ("", "") if it can't be read."""
    from cryptography.hazmat.primitives import serialization
    try:
        k = serialization.load_ssh_private_key(private_pem.encode(), passphrase.encode() or None)
    except Exception:
        try:
            k = serialization.load_pem_private_key(private_pem.encode(), passphrase.encode() or None)
        except Exception:
            return "", ""
    pub = k.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
    blob = base64.b64decode(pub.split()[1])
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    return pub.decode(), fp


def generate_ssh_key(comment: str = "mi-platform") -> tuple[str, str]:
    """A new ed25519 key pair: (private key in OpenSSH PEM, public key line)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    k = Ed25519PrivateKey.generate()
    priv = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                           serialization.NoEncryption()).decode()
    pub = k.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
    return priv, f"{pub} {comment}"


def describe(name: str, data: dict) -> dict:
    """What the Admin page may see about a secret (never the value)."""
    out = {"name": name, "kind": _kind(data), "fields": sorted(k for k, v in data.items() if v),
           "username": data.get("username", "")}
    if data.get("ssh_key"):
        out["public_key"], out["fingerprint"] = ssh_public(data["ssh_key"], data.get("passphrase", ""))
        out["key_ok"] = bool(out["fingerprint"])
    return out


# ------------------------------------------------------------------ HashiCorp Vault / OpenBao (KV v2)
_tok: dict = {"token": None, "exp": 0.0, "key": ""}


def _hv_headers() -> dict:
    h = {}
    if _get("vault_namespace"):
        h["X-Vault-Namespace"] = _get("vault_namespace")
    auth = _get("vault_auth", "token")
    addr = str(_get("vault_addr", "")).rstrip("/")
    if not addr:
        raise VaultError("Vault address is not set")
    if auth == "approle":
        key = f"{addr}|{_get('vault_role_id')}"
        if _tok["token"] and _tok["key"] == key and time.time() < _tok["exp"] - 30:
            h["X-Vault-Token"] = _tok["token"]
            return h
        r = httpx.post(f"{addr}/v1/auth/{_get('vault_approle_mount', 'approle')}/login", headers=h, timeout=10,
                       json={"role_id": _get("vault_role_id", ""), "secret_id": _get("vault_secret_id", "")})
        if r.status_code >= 400:
            raise VaultError(f"AppRole sign-in failed: HTTP {r.status_code} {r.text[:160]}")
        a = r.json()["auth"]
        _tok.update(token=a["client_token"], exp=time.time() + int(a.get("lease_duration") or 600), key=key)
        h["X-Vault-Token"] = _tok["token"]
    else:
        if not _get("vault_token"):
            raise VaultError("Vault token is not set")
        h["X-Vault-Token"] = _get("vault_token")
    return h


def _hv_path(name: str, kind: str = "data") -> str:
    addr = str(_get("vault_addr", "")).rstrip("/")
    mount = str(_get("vault_kv_mount", "secret")).strip("/")
    prefix = str(_get("vault_prefix", "mi-platform/")).strip("/")
    return f"{addr}/v1/{mount}/{kind}/{prefix + '/' if prefix else ''}{name}"


def _hv_read(name: str) -> dict:
    r = httpx.get(_hv_path(name), headers=_hv_headers(), timeout=10)
    if r.status_code == 404:
        raise VaultError(f"secret '{name}' not found in Vault ({_hv_path(name)})")
    if r.status_code >= 400:
        raise VaultError(f"Vault read failed: HTTP {r.status_code} {r.text[:160]}")
    return r.json()["data"]["data"]


def _hv_write(name: str, data: dict) -> None:
    r = httpx.post(_hv_path(name), headers=_hv_headers(), json={"data": data}, timeout=10)
    if r.status_code >= 400:
        raise VaultError(f"Vault write failed: HTTP {r.status_code} {r.text[:160]}")


def _hv_list() -> list[str]:
    r = httpx.request("LIST", _hv_path("", "metadata").rstrip("/"), headers=_hv_headers(), timeout=10)
    if r.status_code == 404:
        return []
    if r.status_code >= 400:
        raise VaultError(f"Vault list failed: HTTP {r.status_code} {r.text[:160]}")
    return [k for k in r.json()["data"]["keys"] if not k.endswith("/")]


def _hv_delete(name: str) -> None:
    httpx.delete(_hv_path(name, "metadata"), headers=_hv_headers(), timeout=10)


# ------------------------------------------------------------------ Azure Key Vault
_az: dict = {"token": None, "exp": 0.0}


def _az_headers() -> dict:
    if _az["token"] and time.time() < _az["exp"] - 60:
        return {"Authorization": f"Bearer {_az['token']}"}
    tenant = _get("azure_kv_tenant")
    if not (tenant and _get("azure_kv_client_id") and _get("azure_kv_client_secret")):
        raise VaultError("Azure Key Vault: tenant, client ID and client secret are required")
    r = httpx.post(f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token", timeout=15, data={
        "grant_type": "client_credentials", "client_id": _get("azure_kv_client_id"),
        "client_secret": _get("azure_kv_client_secret"), "scope": "https://vault.azure.net/.default"})
    if r.status_code >= 400:
        raise VaultError(f"Azure sign-in failed: HTTP {r.status_code} {r.text[:200]}")
    j = r.json()
    _az.update(token=j["access_token"], exp=time.time() + int(j.get("expires_in", 3600)))
    return {"Authorization": f"Bearer {_az['token']}"}


def _az_url(path: str) -> str:
    url = str(_get("azure_kv_url", "")).rstrip("/")
    if not url:
        raise VaultError("Azure Key Vault URL is not set (https://<name>.vault.azure.net)")
    return f"{url}/{path}?api-version=7.4"


def _az_read(name: str) -> dict:
    r = httpx.get(_az_url(f"secrets/{name}"), headers=_az_headers(), timeout=10)
    if r.status_code == 404:
        raise VaultError(f"secret '{name}' not found in Azure Key Vault")
    if r.status_code >= 400:
        raise VaultError(f"Azure Key Vault read failed: HTTP {r.status_code} {r.text[:160]}")
    v = r.json().get("value", "")
    try:
        d = json.loads(v)
        return d if isinstance(d, dict) else {"password": v}
    except ValueError:
        return {"ssh_key": v} if "PRIVATE KEY" in v else {"password": v}


def _az_write(name: str, data: dict) -> None:
    r = httpx.put(_az_url(f"secrets/{name}"), headers=_az_headers(), timeout=10,
                  json={"value": json.dumps(data), "contentType": "application/json", "tags": {"owner": "mi-platform"}})
    if r.status_code >= 400:
        raise VaultError(f"Azure Key Vault write failed: HTTP {r.status_code} {r.text[:160]}")


def _az_list() -> list[str]:
    r = httpx.get(_az_url("secrets"), headers=_az_headers(), timeout=10)
    if r.status_code >= 400:
        raise VaultError(f"Azure Key Vault list failed: HTTP {r.status_code} {r.text[:160]}")
    return [x["id"].rsplit("/", 1)[-1] for x in r.json().get("value", [])
            if (x.get("tags") or {}).get("owner") == "mi-platform"]


# ------------------------------------------------------------------ public API
def read(name: str) -> dict:
    """The secret's fields (server side only: never return this to a browser)."""
    p = provider()
    if p == "hashicorp":
        return _hv_read(name)
    if p == "azure":
        return _az_read(name)
    row = db.q1("SELECT data_enc FROM mi_vault_secret WHERE name=%s", (name,))
    if not row:
        raise VaultError(f"secret '{name}' not found in the platform's encrypted store")
    from mi import runtime
    return json.loads(runtime.decrypt(row["data_enc"]))


def write(name: str, data: dict, by: str) -> dict:
    if not re.match(NAME_RE, name):
        raise VaultError("name: lower-case letters, digits and dashes (Azure Key Vault's rule), up to 63 characters")
    data = {k: v for k, v in data.items() if v not in (None, "")}
    if data.get("ssh_key") and not ssh_public(data["ssh_key"], data.get("passphrase", ""))[1]:
        raise VaultError("the SSH private key can't be read (OpenSSH or PEM format; check the passphrase)")
    p = provider()
    if p == "hashicorp":
        _hv_write(name, data)
    elif p == "azure":
        _az_write(name, data)
    else:
        from mi import runtime
        db.q("INSERT INTO mi_vault_secret (name, kind, data_enc, meta, updated_by) VALUES (%s,%s,%s,%s,%s) "
             "ON CONFLICT (name) DO UPDATE SET kind=EXCLUDED.kind, data_enc=EXCLUDED.data_enc, meta=EXCLUDED.meta, "
             "updated_by=EXCLUDED.updated_by, updated_at=now() RETURNING 1",
             (name, _kind(data), runtime.encrypt(json.dumps(data)), json.dumps(describe(name, data)), by))
    from mi import runtime
    runtime.audit(by, "vault", name, f"secret saved ({_kind(data)}, {p})")
    return describe(name, data)


def update_fields(name: str, fields: dict, by: str) -> dict:
    """Change some fields; blank values keep what is stored."""
    try:
        cur = read(name)
    except VaultError:
        cur = {}
    cur.update({k: v for k, v in fields.items() if v not in (None, "")})
    return write(name, cur, by)


def delete(name: str, by: str) -> None:
    p = provider()
    if p == "hashicorp":
        _hv_delete(name)
    elif p == "azure":
        httpx.delete(_az_url(f"secrets/{name}"), headers=_az_headers(), timeout=10)
    else:
        db.q("DELETE FROM mi_vault_secret WHERE name=%s RETURNING 1", (name,))
    from mi import runtime
    runtime.audit(by, "vault", name, f"secret deleted ({p})")


def listing() -> list[dict]:
    p = provider()
    if p == "local":
        return [dict(r["meta"], name=r["name"], updated_by=r["updated_by"], updated_at=r["updated_at"].isoformat())
                for r in db.q("SELECT name, meta, updated_by, updated_at FROM mi_vault_secret ORDER BY name")]
    names = _hv_list() if p == "hashicorp" else _az_list()
    out = []
    for n in names[:200]:
        try:
            out.append(describe(n, read(n)))
        except VaultError as exc:
            out.append({"name": n, "kind": "?", "error": str(exc)})
    return out


def test() -> dict:
    """Can the platform reach and use the vault?"""
    p = provider()
    t0 = time.time()
    try:
        if p == "hashicorp":
            addr = str(_get("vault_addr", "")).rstrip("/")
            h = httpx.get(f"{addr}/v1/sys/health", timeout=8, params={"standbyok": "true"})
            if h.status_code not in (200, 429, 472, 473):
                return {"ok": False, "provider": p, "message": f"Vault health: HTTP {h.status_code} "
                        f"({'sealed' if h.status_code == 503 else 'not initialised' if h.status_code == 501 else h.text[:80]})"}
            n = len(_hv_list())
            msg = f"Vault {h.json().get('version', '')} reachable, unsealed; {n} secret(s) under the prefix"
        elif p == "azure":
            n = len(_az_list())
            msg = f"Azure Key Vault reachable; {n} secret(s) tagged owner=mi-platform"
        else:
            n = db.q1("SELECT count(*) AS n FROM mi_vault_secret")["n"]
            msg = f"Platform encrypted store: {n} secret(s)"
        return {"ok": True, "provider": p, "message": msg, "latency_ms": int((time.time() - t0) * 1000)}
    except (VaultError, httpx.HTTPError, KeyError, ValueError) as exc:
        return {"ok": False, "provider": p, "message": str(exc)[:300]}
