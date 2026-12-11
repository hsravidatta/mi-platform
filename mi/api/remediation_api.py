"""Admin → Remediation: AWX, Vault, Hosts & target groups, Action mapping, Credentials; MI-side AWX runs.

Vault secret values are write-only here: the browser can save or replace them, never read them back.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Body, HTTPException, Request

from mi import db, remediation, vault
from mi.api.admin import actor, admin

router = APIRouter()


def _guard(u: dict) -> None:
    """Vault and remediation configuration: never while impersonating (secrets and targets are the admin's own act)."""
    if u.get("impersonator"):
        raise HTTPException(403, "Not while impersonating: vault and remediation settings need your own identity")


async def _t(fn, *a):
    try:
        return await asyncio.to_thread(fn, *a)
    except (ValueError, vault.VaultError) as exc:
        raise HTTPException(400, str(exc)) from exc


# ------------------------------------------------------------------ overview
@router.get("/api/admin/remediation")
async def overview(request: Request) -> dict:
    admin(request)
    from mi.clients.awx import mode
    hs, gs, acts, creds = await asyncio.gather(*(asyncio.to_thread(f) for f in (
        remediation.hosts, remediation.groups, remediation.actions_map, remediation.credentials)))
    return {"awx_mode": mode(), "vault_provider": vault.provider(), "hosts": hs, "groups": gs, "actions": acts,
            "credentials": creds}


@router.post("/api/admin/remediation/awx/test")
async def awx_test(request: Request) -> dict:
    admin(request)
    return await asyncio.to_thread(remediation.test_awx)


@router.get("/api/admin/remediation/awx/templates")
async def awx_templates(request: Request) -> list[dict]:
    admin(request)

    def go():
        from mi.clients.awx import Awx
        cli = Awx()
        return [{"id": t["id"], "name": t["name"], "playbook": t.get("playbook"), "description": t.get("description", ""),
                 "missing_prompts": Awx.template_check(t)} for t in cli.job_templates()]
    try:
        return await asyncio.to_thread(go)
    except Exception as exc:
        raise HTTPException(502, str(exc)[:300]) from exc


@router.post("/api/admin/remediation/awx/sync-hosts")
async def awx_sync(request: Request) -> dict:
    u = admin(request)
    _guard(u)
    try:
        return await asyncio.to_thread(remediation.sync_hosts, actor(u))
    except Exception as exc:
        raise HTTPException(502, str(exc)[:300]) from exc


@router.post("/api/admin/remediation/defaults")
async def defaults(request: Request) -> dict:
    u = admin(request)
    _guard(u)
    return await asyncio.to_thread(remediation.ensure_defaults, actor(u))


# ------------------------------------------------------------------ vault
@router.get("/api/admin/vault")
async def vault_list(request: Request) -> dict:
    admin(request)
    try:
        items = await asyncio.to_thread(vault.listing)
        err = None
    except Exception as exc:
        items, err = [], str(exc)[:300]
    return {"provider": vault.provider(), "secrets": items, "error": err}


@router.post("/api/admin/vault/test")
async def vault_test(request: Request) -> dict:
    admin(request)
    return await asyncio.to_thread(vault.test)


@router.put("/api/admin/vault/{name}")
async def vault_put(name: str, request: Request, body: dict = Body(...)) -> dict:
    """Fields: username, ssh_key, passphrase, password, become_password, token. Blank fields keep the stored value."""
    u = admin(request)
    _guard(u)
    allowed = {"username", "ssh_key", "passphrase", "password", "become_password", "token"}
    fields = {k: v for k, v in body.items() if k in allowed}
    return await _t(vault.update_fields, name, fields, actor(u))


@router.post("/api/admin/vault/{name}/generate-ssh")
async def vault_gen(name: str, request: Request, body: dict = Body(default={})) -> dict:
    """New ed25519 key pair; the private key goes straight into the vault, the public key comes back to install."""
    u = admin(request)
    _guard(u)
    priv, pub = vault.generate_ssh_key(body.get("comment") or f"mi-platform-{name}")
    out = await _t(vault.update_fields, name, {"username": body.get("username", ""), "ssh_key": priv}, actor(u))
    return {**out, "public_key": pub}


@router.delete("/api/admin/vault/{name}")
async def vault_del(name: str, request: Request) -> dict:
    u = admin(request)
    _guard(u)
    await _t(vault.delete, name, actor(u))
    return {"ok": True}


# ------------------------------------------------------------------ hosts, groups, credentials, actions
def _crud(kind: str, save, delete):
    @router.put(f"/api/admin/remediation/{kind}")
    async def put(request: Request, body: dict = Body(...)) -> dict:
        u = admin(request)
        _guard(u)
        return await _t(save, body, actor(u))

    @router.delete(f"/api/admin/remediation/{kind}/{{key:path}}")
    async def delete_(key: str, request: Request) -> dict:
        u = admin(request)
        _guard(u)
        await _t(delete, key, actor(u))
        return {"ok": True}
    put.__name__, delete_.__name__ = f"put_{kind}", f"delete_{kind}"


_crud("hosts", remediation.save_host, remediation.delete_host)
_crud("groups", remediation.save_group, remediation.delete_group)
_crud("credentials", remediation.save_credential, remediation.delete_credential)
_crud("actions", remediation.save_action, remediation.delete_action)


@router.post("/api/admin/remediation/hosts/{name}/push-awx")
async def host_push(name: str, request: Request) -> dict:
    u = admin(request)
    _guard(u)
    try:
        return await asyncio.to_thread(remediation.push_host, name, actor(u))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, str(exc)[:300]) from exc


@router.post("/api/admin/remediation/hosts/{name}/test")
async def host_test(name: str, request: Request, body: dict = Body(...)) -> dict:
    """{action: 'ping' | mapped action, vars: {service: …}, job_type: check | run} on one Lab host, outside any MI."""
    u = admin(request)
    _guard(u)
    try:
        return await asyncio.to_thread(remediation.test_host, name, body.get("action", "ping"), body.get("vars") or {},
                                       body.get("job_type", "check"), actor(u))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, str(exc)[:300]) from exc


@router.post("/api/admin/remediation/hosts/{name}/trace")
async def host_trace(name: str, request: Request) -> dict:
    """Step-by-step connection trace (read-only): platform → AWX → network → SSH login → python → sudo → ansible."""
    u = admin(request)
    _guard(u)
    try:
        return await asyncio.to_thread(remediation.trace, name, actor(u))
    except Exception as exc:
        raise HTTPException(502, str(exc)[:300]) from exc


@router.post("/api/admin/remediation/credentials/{name}/sync")
async def cred_sync(name: str, request: Request) -> dict:
    u = admin(request)
    _guard(u)
    return await _t(remediation.sync_credential, name, actor(u))


@router.post("/api/admin/remediation/actions/{key}/preview")
async def action_preview(key: str, request: Request, body: dict = Body(default={})) -> dict:
    """The four checks for this action against an MI (no job runs): 'which hosts would this touch for INC…?'"""
    admin(request)
    number = body.get("incident", "")
    if not number:
        raise HTTPException(400, "incident is required")
    return await _t(remediation.evaluate, number, {"id": "preview", "action": key, "params": body.get("params") or {}})


# ------------------------------------------------------------------ knowledge sources
@router.post("/api/admin/knowledge/test/{src}")
async def kn_test(src: str, request: Request) -> dict:
    admin(request)
    from mi import knowledge_sources
    if src not in knowledge_sources.SOURCES:
        raise HTTPException(404, "the only knowledge source is the RAG agent (rag)")
    return await asyncio.to_thread(knowledge_sources.test, src)


@router.post("/api/admin/knowledge/search")
async def kn_search(request: Request, body: dict = Body(...)) -> dict:
    admin(request)
    from mi import knowledge_sources
    return await asyncio.to_thread(knowledge_sources.search, str(body.get("q") or "")[:300])


# ------------------------------------------------------------------ runbooks in Git
@router.get("/api/admin/rbgit")
async def rbgit_status(request: Request) -> dict:
    admin(request)
    from mi import rbgit
    return await asyncio.to_thread(rbgit.status)


@router.post("/api/admin/rbgit/remove")
async def rbgit_remove(request: Request) -> dict:
    """Delete a runbook file from the repository (commit + push, direct or as a review branch)."""
    u = admin(request)
    from mi import rbgit
    b = await request.json()
    try:
        return await asyncio.to_thread(rbgit.remove, str(b.get("path") or ""), actor(u), b.get("how"))
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/api/admin/rbgit/file")
async def rbgit_file(path: str, request: Request) -> dict:
    """The raw text of a runbook file in the working copy (e.g. one that could not be read)."""
    admin(request)
    from mi import rbgit
    try:
        return {"path": path, "text": await asyncio.to_thread(rbgit.read_file, path)}
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/api/admin/rbgit/pull")
async def rbgit_pull(request: Request) -> dict:
    u = admin(request)
    _guard(u)
    from mi import rbgit
    try:
        return await asyncio.to_thread(rbgit.pull, actor(u))
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/admin/runbooks/{rid}/push")
async def rbgit_push(rid: str, request: Request, body: dict = Body(default={})) -> dict:
    u = admin(request)
    _guard(u)
    from mi import rbgit
    try:
        return await asyncio.to_thread(rbgit.push, rid, actor(u), body.get("how"))
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/hooks/git")
async def git_webhook(request: Request) -> dict:
    """GitHub / GitLab push webhook: pull the runbooks at once (event-driven; no polling)."""
    from mi import rbgit
    raw = await request.body()
    if not rbgit.verify_webhook({k.lower(): v for k, v in request.headers.items()}, raw):
        raise HTTPException(401, "bad webhook signature / token")
    try:
        ref = (await request.json()).get("ref", "")
    except Exception:
        ref = ""
    if ref and ref != f"refs/heads/{rbgit.branch()}":
        return {"ignored": f"push to {ref}"}
    try:
        return {"pulled": await asyncio.to_thread(rbgit.pull, "git webhook")}
    except Exception as exc:
        raise HTTPException(502, str(exc)[:300]) from exc


# ------------------------------------------------------------------ runbooks
@router.get("/api/admin/runbooks")
async def rb_list(request: Request) -> list[dict]:
    admin(request)
    from mi import runbooks
    return await asyncio.to_thread(runbooks.listing)


@router.get("/api/admin/runbook-problems")
async def rb_problems(request: Request) -> list[dict]:
    """Runbook / knowledge files that could not be read (bad YAML front matter): skipped, listed here."""
    admin(request)
    from mi import knowledge
    return await asyncio.to_thread(knowledge.problems)


@router.get("/api/admin/runbooks/{rid}")
async def rb_get(rid: str, request: Request) -> dict:
    admin(request)
    from mi import runbooks
    return await _t(runbooks.get_markdown, rid)


@router.post("/api/admin/runbooks/service")
async def rb_service(request: Request, body: dict = Body(...)) -> dict:
    """{service, hosts[], ci?, title?, symptoms[]?, tier?, add_to_group?} → a complete runbook, live at once."""
    u = admin(request)
    _guard(u)
    from mi import runbooks
    return await _t(runbooks.service_runbook, body, actor(u))


@router.put("/api/admin/runbooks/{rid}")
async def rb_put(rid: str, request: Request, body: dict = Body(...)) -> dict:
    u = admin(request)
    _guard(u)
    from mi import runbooks
    return await _t(runbooks.save, str(body.get("markdown") or ""), actor(u), rid)


@router.delete("/api/admin/runbooks/{rid}")
async def rb_del(rid: str, request: Request) -> dict:
    u = admin(request)
    _guard(u)
    from mi import runbooks
    await _t(runbooks.delete, rid, actor(u))
    return {"ok": True}


@router.post("/api/admin/runbooks/{rid}/test-incident")
async def rb_test(rid: str, request: Request, body: dict = Body(default={})) -> dict:
    u = admin(request)
    _guard(u)
    from mi import runbooks
    try:
        return await asyncio.to_thread(runbooks.test_incident, rid, actor(u), int(body.get("priority") or 1), str(body.get("ci") or ""))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, f"ServiceNow: {exc}"[:300]) from exc


# ------------------------------------------------------------------ MI side
@router.get("/api/mi/{number}/awx-runs")
async def mi_runs(number: str, request: Request) -> list[dict]:
    from mi.api.app import need_user
    need_user(request)
    return await asyncio.to_thread(remediation.runs, number)


# ------------------------------------------------------------------ change records linked to an MI (read only)
def _may_link(request: Request, number: str) -> dict:
    from mi import access
    from mi.api.app import need_user
    u = need_user(request)
    inc = db.q1("SELECT owner FROM mi_incident WHERE number=%s", (number,)) or {}
    if not (access.can(u["role"], "warroom_post") or inc.get("owner") == u["name"]):
        raise HTTPException(403, "only war-room members or the MI owner can link a change")
    return u


@router.get("/api/mi/{number}/changes")
async def mi_changes(number: str, request: Request) -> list[dict]:
    from mi import change_links
    from mi.api.app import need_user
    need_user(request)
    return await asyncio.to_thread(change_links.linked, number, True)


@router.post("/api/mi/{number}/changes")
async def mi_change_link(number: str, request: Request) -> dict:
    from mi import change_links
    u = _may_link(request, number)
    body = await request.json()
    try:
        new = await asyncio.to_thread(change_links.link, number, str(body.get("number") or ""), "manual",
                                      f"linked by {actor(u)}", actor(u))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"linked": new, "changes": await asyncio.to_thread(change_links.linked, number)}


@router.delete("/api/mi/{number}/changes/{chg}")
async def mi_change_unlink(number: str, chg: str, request: Request) -> dict:
    from mi import change_links
    u = _may_link(request, number)
    return {"unlinked": await asyncio.to_thread(change_links.unlink, number, chg, actor(u))}


# ------------------------------------------------------------------ AWX job template catalog (local, for the Runbook agent)
@router.get("/api/admin/awx-catalog")
async def awx_catalog_status(request: Request, q: str = "", limit: int = 200) -> dict:
    admin(request)
    from mi import awx_catalog
    st = await asyncio.to_thread(awx_catalog.status)
    rows = await asyncio.to_thread(awx_catalog.entries, q, max(1, min(limit, 1000)))
    return {**st, "entries": [{**r, "synced_at": r["synced_at"].isoformat() if hasattr(r.get("synced_at"), "isoformat") else r.get("synced_at")}
                              for r in rows]}


@router.post("/api/admin/awx-catalog/sync")
async def awx_catalog_sync(request: Request, full: int = 1) -> dict:
    u = admin(request)
    from mi import awx_catalog
    try:
        return await asyncio.to_thread(awx_catalog.full_sync if full else awx_catalog.delta_sync, actor(u))
    except Exception as exc:
        raise HTTPException(400, str(exc)[:300]) from exc


@router.post("/api/admin/awx-catalog/search")
async def awx_catalog_search(request: Request) -> dict:
    """What the Runbook agent would find: {text, action?, os?, service?} → ranked templates + the one it would launch."""
    admin(request)
    from mi import awx_catalog
    b = await request.json()
    import time as _t
    t0 = _t.time()
    hits = await asyncio.to_thread(awx_catalog.search, b.get("text", ""), b.get("action") or None, b.get("os") or None,
                                   b.get("service") or None, int(b.get("limit") or 10))
    pick = await asyncio.to_thread(awx_catalog.resolve, b["action"], b.get("os") or None, b.get("service") or None) \
        if b.get("action") else None
    return {"results": hits, "chosen": ({k: pick[k] for k in ("template_id", "name", "services", "derived_from")} if pick else None),
            "ms": round((_t.time() - t0) * 1000, 1)}


@router.post("/api/hooks/awx")
async def awx_webhook(request: Request) -> dict:
    """AWX notification (type Webhook) on project-update success, or any job: the catalog syncs the changes now.
    Header X-MI-Token must match Admin → Remediation → AWX catalog → Webhook token (required unless AWX is emulated)."""
    import hmac as _h

    from mi import awx_catalog
    from mi.clients.awx import mode
    secret = str(awx_catalog._setting("awx_catalog_webhook_secret", "") or "")
    got = request.headers.get("x-mi-token", "")
    if secret and not _h.compare_digest(got, secret):
        raise HTTPException(401, "bad X-MI-Token")
    if not secret and mode() != "emulator":
        raise HTTPException(401, "set a webhook token first (Admin → Remediation → AWX catalog)")
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    asyncio.get_running_loop().run_in_executor(None, awx_catalog.on_webhook, payload if isinstance(payload, dict) else {})
    return {"ok": True, "accepted": True}
