"""Runbooks from a separate Git repository (lab / dev / test).

When on (Admin → Connections → Runbooks in Git), the agents read runbooks from <repo>/<path>/*.md instead of
knowledge/runbooks in the platform's own repository. Other knowledge (service guides, known errors, PIRs) is not
affected.

    emulator  a local bare repository in the platform's state folder, seeded with the platform's sample runbooks:
              real git, no server
    live      your repository: https with a token (GitHub, GitLab, Azure DevOps, Bitbucket) or ssh with a key from
              the vault

Pull: Pull now, at start-up, and on a push webhook (POST /api/hooks/git, GitHub or GitLab, shared secret).
Upload: a runbook drafted in the Cockpit is committed to the branch (direct) or to a new branch for review.
The working copy lives in the state folder shared by the API and worker containers.
"""
from __future__ import annotations

import base64
import contextlib
import datetime as dt
import fcntl
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
from typing import Any

from mi import db, knowledge


def _get(key: str, default: Any = None) -> Any:
    from mi import runtime
    v = runtime.get(key)
    return default if v in (None, "") else v


def mode() -> str:
    return str(_get("rbgit_mode", "emulator"))


def state_dir() -> pathlib.Path:
    base = pathlib.Path("/app/state") if pathlib.Path("/app/state").is_dir() else pathlib.Path(".native/state")
    p = (base / "runbooks-git").resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


def work_dir() -> pathlib.Path:
    return state_dir() / "work"


def runbook_dir() -> pathlib.Path:
    return work_dir() / str(_get("rbgit_path", "runbooks")).strip("/")


def branch() -> str:
    return str(_get("rbgit_branch", "main"))


def remote_url() -> str:
    if mode() == "emulator":
        return (state_dir() / "remote.git").resolve().as_uri()
    return str(_get("rbgit_url", ""))


def _masked(url: str) -> str:
    return re.sub(r"//[^@/]+@", "//***@", url)


@contextlib.contextmanager
def _lock():
    f = open(state_dir() / ".lock", "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(f, fcntl.LOCK_UN)
        f.close()


@contextlib.contextmanager
def _auth_env():
    """Credentials for this command only: never written to the repository's config."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    args: list[str] = []
    tmp = None
    url = remote_url()
    try:
        if mode() == "live" and url.startswith("http"):
            tok = str(_get("rbgit_token", ""))
            if _get("rbgit_token_vault"):
                from mi import vault
                tok = str(vault.read(_get("rbgit_token_vault")).get("token", ""))
            if tok:
                basic = base64.b64encode(f"{_get('rbgit_username', 'x-access-token')}:{tok}".encode()).decode()
                args = ["-c", f"http.extraHeader=Authorization: Basic {basic}"]
        elif mode() == "live" and (url.startswith("git@") or url.startswith("ssh://")) and _get("rbgit_ssh_vault"):
            from mi import vault
            key = vault.read(_get("rbgit_ssh_vault")).get("ssh_key", "")
            tmp = tempfile.mkdtemp(prefix="mi-git-")
            kf = os.path.join(tmp, "key")
            with open(kf, "w") as f:
                f.write(key.rstrip() + "\n")
            os.chmod(kf, 0o600)
            env["GIT_SSH_COMMAND"] = f"ssh -i {kf} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
        yield env, args
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


def _git(*a: str, cwd: pathlib.Path | None = None, auth: bool = False, check: bool = True) -> str:
    cwd = cwd or work_dir()
    with _auth_env() as (env, extra):
        p = subprocess.run(["git", *(extra if auth else []), *a], cwd=str(cwd), env=env, capture_output=True, text=True, timeout=120)
    if check and p.returncode != 0:
        msg = (p.stderr or p.stdout).strip().splitlines()
        raise RuntimeError(f"git {a[0]}: " + _masked(" ".join(msg[-3:]))[:400])
    return p.stdout.strip()


def _seed_emulated_remote() -> None:
    remote = state_dir() / "remote.git"
    if remote.exists() and subprocess.run(["git", "--git-dir", str(remote), "rev-parse", "--verify", "-q", f"refs/heads/{branch()}"],
                                          capture_output=True).returncode == 0:
        return
    if not remote.exists():
        subprocess.run(["git", "init", "--bare", "-q", "-b", branch(), str(remote)], check=True, capture_output=True)
    seed = pathlib.Path(tempfile.mkdtemp(prefix="mi-rb-seed-"))
    try:
        _git("init", "-q", "-b", branch(), cwd=seed)
        d = seed / str(_get("rbgit_path", "runbooks")).strip("/")
        d.mkdir(parents=True, exist_ok=True)
        for f in sorted((knowledge.KNOWLEDGE_DIR / "runbooks").glob("*.md")):
            shutil.copy(f, d / f.name)
        (seed / "README.md").write_text("# Northwind runbooks (lab)\n\nRunbooks the MI platform's agents use: YAML front matter "
                                        "(symptoms, diagnostics, remediation, verify) + Markdown. One file per runbook under "
                                        f"`{d.name}/`.\n")
        _git("add", "-A", cwd=seed)
        _git("-c", "user.name=MI platform", "-c", "user.email=mi-platform@northwind.example", "commit", "-q", "-m",
             "Seed runbooks (emulated remote)", cwd=seed)
        _git("push", "-q", str(remote), f"HEAD:{branch()}", cwd=seed)
    finally:
        shutil.rmtree(seed, ignore_errors=True)


def _status_file() -> pathlib.Path:
    return state_dir() / "status.json"


def status() -> dict:
    try:
        st = json.loads(_status_file().read_text())
    except Exception:
        st = {}
    files = sorted(p.name for p in runbook_dir().glob("*.md")) if runbook_dir().is_dir() else []
    unreadable = [{**x, **_last_change(x["path"][4:])} for x in knowledge.problems() if x["path"].startswith("git:")]
    return {"unreadable": unreadable, "mode": mode(), "url": _masked(remote_url()), "branch": branch(), "path": str(_get("rbgit_path", "runbooks")),
            "push": str(_get("rbgit_push", "direct")), "files": files, **st}


def _last_change(rel: str) -> dict:
    """Who last changed a file in the working copy, and where it is on disk (to find a file that fails to read)."""
    out = {"file": str(work_dir() / rel)}
    with contextlib.suppress(Exception):
        log = _git("log", "-1", "--format=%h%x09%an%x09%ar%x09%s", "--", rel)
        if log:
            h, a, when, subj = (log.split("\t") + ["", "", "", ""])[:4]
            out["commit"] = {"sha": h, "author": a, "when": when, "subject": subj}
    return out


def read_file(rel: str) -> str:
    """A runbook file from the working copy, as text (only .md files under the runbook folder)."""
    p = (work_dir() / rel).resolve()
    if p.suffix != ".md" or not str(p).startswith(str(runbook_dir().resolve()) + os.sep) or not p.is_file():
        raise ValueError("not a runbook file in the repository's runbook folder")
    return p.read_text(encoding="utf-8", errors="replace")


def _save_status(**kw) -> None:
    st = {}
    with contextlib.suppress(Exception):
        st = json.loads(_status_file().read_text())
    st.update(kw)
    _status_file().write_text(json.dumps(st, default=str))


def pull(by: str = "system") -> dict:
    """Fetch the branch and make the working copy exactly the remote (lab: the repository is the source of truth)."""
    if mode() == "off":
        raise ValueError("Runbooks in Git is off")
    if mode() == "live" and not remote_url():
        raise ValueError("set the repository URL first")
    with _lock():
        if mode() == "emulator":
            _seed_emulated_remote()
        w = work_dir()
        before = ""
        if not (w / ".git").exists():
            shutil.rmtree(w, ignore_errors=True)
            w.mkdir(parents=True)
            _git("init", "-q", cwd=w)
            _git("remote", "add", "origin", remote_url(), cwd=w)
        else:
            _git("remote", "set-url", "origin", remote_url())
            before = _git("rev-parse", "HEAD", check=False)
        _git("fetch", "-q", "--depth", "50", "origin", branch(), auth=True)
        _git("checkout", "-q", "-B", branch(), f"origin/{branch()}")
        _git("reset", "-q", "--hard", f"origin/{branch()}")
        sha = _git("rev-parse", "HEAD")
        changed = _git("diff", "--name-only", before, sha, check=False).splitlines() if before and before != sha else []
        subject = _git("log", "-1", "--format=%s (%an, %cr)")
    knowledge.bump()
    merged = _drop_merged_drafts()
    _save_status(last_pull=dt.datetime.now(dt.timezone.utc).isoformat(), last_pull_by=by, sha=sha, last_commit=subject)
    from mi import runtime
    runtime.audit(by, "runbooks", "git", f"pulled {branch()} @ {sha[:8]}" + (f": {len(changed)} file(s) changed" if changed else ""))
    return {"sha": sha, "commit": subject, "changed": changed, "files": status()["files"], "drafts_merged": merged}


def _drop_merged_drafts() -> list[str]:
    """A Cockpit draft whose runbook is now in the repository with the same content is no longer a draft."""
    out = []
    for r in db.q("SELECT id, markdown FROM mi_runbook"):
        f = runbook_dir() / f"{r['id']}.md"
        if f.exists() and f.read_text(encoding="utf-8").strip() == r["markdown"].strip():
            db.q("DELETE FROM mi_runbook WHERE id=%s RETURNING id", (r["id"],))
            out.append(r["id"])
    if out:
        knowledge.bump()
    return out


def push(rid: str, by: str, how: str | None = None) -> dict:
    """Commit a Cockpit runbook to the repository: on the branch (direct) or on a new branch for review."""
    row = db.q1("SELECT markdown FROM mi_runbook WHERE id=%s", (rid,))
    if not row:
        raise ValueError(f"{rid} is not a Cockpit draft")
    how = how or str(_get("rbgit_push", "direct"))
    pull(by)
    with _lock():
        target = branch() if how == "direct" else f"mi/{rid.lower()}-{dt.datetime.now().strftime('%Y%m%d%H%M%S')}"
        if how != "direct":
            _git("checkout", "-q", "-B", target, f"origin/{branch()}")
        f = runbook_dir() / f"{rid}.md"
        existed = f.exists()
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(row["markdown"].rstrip() + "\n", encoding="utf-8")
        _git("add", str(f.relative_to(work_dir())))
        from mi import access
        p = access._person(login=by.split(" ")[0]) or {}
        name = p.get("name") or str(_get("rbgit_author_name", "MI platform"))
        email = p.get("email") or str(_get("rbgit_author_email", "mi-platform@northwind.example"))
        if not _git("status", "--porcelain"):
            if how != "direct":
                _git("checkout", "-q", branch())
            return {"branch": target, "sha": _git("rev-parse", "HEAD"), "unchanged": True}
        _git("-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "-q", "-m",
             f"{'Update' if existed else 'Add'} runbook {rid} (from the MI Cockpit)\n\nAuthored by {by} in Admin → Runbooks.")
        sha = _git("rev-parse", "HEAD")
        _git("push", "-q", "origin", f"HEAD:refs/heads/{target}", auth=True)
        if how != "direct":
            _git("checkout", "-q", branch())
    url = remote_url()
    compare = ""
    m = re.match(r"https://(github\.com|gitlab\.com)/(.+?)(\.git)?$", url)
    if m and how != "direct":
        compare = (f"https://github.com/{m.group(2)}/compare/{branch()}...{target}?expand=1" if m.group(1) == "github.com"
                   else f"https://gitlab.com/{m.group(2)}/-/merge_requests/new?merge_request[source_branch]={target}")
    from mi import runtime
    runtime.audit(by, "runbooks", rid, f"pushed to Git: {target} @ {sha[:8]}")
    if how == "direct":
        pull(by)                                       # the repository now has it: the draft is merged
    else:
        _save_status(**{f"review_{rid}": {"branch": target, "sha": sha, "compare": compare}})
    return {"branch": target, "sha": sha, "compare": compare, "how": how}


def remove(rel: str, by: str, how: str | None = None) -> dict:
    """Delete a runbook file from the repository (e.g. one that can't be read): a commit on the branch (direct) or on a
    new branch for review, like push(). Never touches files outside the runbook folder."""
    read_file(rel)                                     # validates the path: an existing .md under the runbook folder
    how = how or str(_get("rbgit_push", "direct"))
    pull(by)
    name_ = pathlib.Path(rel).name
    with _lock():
        target = branch() if how == "direct" else f"mi/remove-{pathlib.Path(rel).stem.lower()[:40]}-{dt.datetime.now().strftime('%Y%m%d%H%M%S')}"
        if how != "direct":
            _git("checkout", "-q", "-B", target, f"origin/{branch()}")
        if not (work_dir() / rel).exists():
            if how != "direct":
                _git("checkout", "-q", branch())
            raise ValueError(f"{rel} is no longer in the repository")
        _git("rm", "-q", "--", rel)
        from mi import access
        p = access._person(login=by.split(" ")[0]) or {}
        name = p.get("name") or str(_get("rbgit_author_name", "MI platform"))
        email = p.get("email") or str(_get("rbgit_author_email", "mi-platform@northwind.example"))
        _git("-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "-q", "-m",
             f"Remove runbook file {name_} (from the MI Cockpit)\n\nRemoved by {by} in Admin → Runbooks in Git.")
        sha = _git("rev-parse", "HEAD")
        _git("push", "-q", "origin", f"HEAD:refs/heads/{target}", auth=True)
        if how != "direct":
            _git("checkout", "-q", branch())
    from mi import runtime
    runtime.audit(by, "runbooks", name_, f"removed from Git: {target} @ {sha[:8]}")
    if how == "direct":
        pull(by)
    return {"branch": target, "sha": sha, "how": how, "path": rel}


def load_runbooks(bad: list | None = None) -> list[dict]:
    """Runbooks in the working copy, for knowledge.docs(); unreadable files go to `bad` instead of failing them all."""
    out = []
    bad = bad if bad is not None else []
    d = runbook_dir()
    if not d.is_dir():
        return out
    for p in sorted(d.rglob("*.md")):
        meta = knowledge._read(p.read_text(encoding="utf-8", errors="replace"), f"git:{p.relative_to(work_dir())}", bad)
        if meta and meta.get("type") == "runbook":
            meta.update(path=f"git:{p.relative_to(work_dir())}", source="git")
            out.append(meta)
    return out


def verify_webhook(headers: dict, body: bytes) -> bool:
    import hashlib
    import hmac
    secret = str(_get("rbgit_webhook_secret", ""))
    if not secret:
        return mode() == "emulator"
    sig = headers.get("x-hub-signature-256", "")
    if sig:
        mac = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(mac, sig)
    return hmac.compare_digest(headers.get("x-gitlab-token", ""), secret)
