"""Knowledge (RAG agent), runbooks in Git, linked changes and AWX results in the RCA."""
import base64
import hashlib
import hmac

from fastapi.testclient import TestClient

from mi.mocks import rag_app

BASIC = {"Authorization": "Basic " + base64.b64encode(b"ops@northwind.example:tok").decode()}


# ------------------------------------------------------------------ RAG agent emulator
def test_rag_retrieve_ranks_and_answers():
    r = rag_app.retrieve("how do we restart nginx during an incident", 3)
    assert r["passages"] and len(r["passages"]) <= 3
    assert all({"doc_id", "title", "source", "url", "text", "score"} <= set(p) for p in r["passages"])
    assert "restart" in r["answer"].lower()
    scores = [p["score"] for p in r["passages"]]
    assert scores == sorted(scores, reverse=True)


def test_rag_index_covers_confluence_and_sharepoint_documents():
    r = rag_app.retrieve("change management emergency approval", 5, ["sharepoint"])
    assert r["passages"] and {p["source"] for p in r["passages"]} == {"sharepoint"}
    assert all(p["url"].startswith("https://northwind.") for p in rag_app.retrieve("restart nginx", 5, ["confluence"])["passages"])


def test_rag_a2a_message_send():
    c = TestClient(rag_app.app)
    body = {"jsonrpc": "2.0", "id": "1", "method": "message/send",
            "params": {"message": {"role": "user", "parts": [{"kind": "data", "data": {"skill": "retrieve", "query": "restart nginx", "top_k": 2}}]}}}
    res = c.post("/", json=body).json()
    parts = res["result"]["parts"]
    data = next(p["data"] for p in parts if p["kind"] == "data")
    assert data["passages"] and parts[0]["kind"] == "text"
    assert c.post("/", json={"jsonrpc": "2.0", "id": "2", "method": "tasks/get"}).json()["error"]["code"] == -32601
    assert c.post("/v1/retrieve", json={"query": "restart nginx", "top_k": 1}).json()["passages"]


# ------------------------------------------------------------------ the RAG agent is the only source
def test_knowledge_search_rag_only(monkeypatch):
    from mi import knowledge_sources as ks
    hit = lambda n, origin: {"title": f"t{n}", "url": f"u/{n}", "source": "rag", "origin": origin, "excerpt": "e"}  # noqa: E731
    monkeypatch.setattr(ks, "mode", lambda s: "emulator")
    monkeypatch.setattr(ks, "rag", lambda q, k: {"answer": "A", "hits": [hit(1, "confluence"), hit(1, "confluence"), hit(2, "sharepoint")]})
    out = ks.search("q", 5)
    assert ks.SOURCES == ("rag",) and out["answer"] == "A"
    assert [h["url"] for h in out["results"]] == ["u/1", "u/2"]                 # passages of one document: once
    assert out["sources"]["rag"]["ok"] and out["sources"]["rag"]["count"] == 3

    def boom(q, k):
        raise RuntimeError("down")
    monkeypatch.setattr(ks, "rag", boom)
    out = ks.search("q", 5)
    assert out["results"] == [] and out["sources"]["rag"]["ok"] is False and "down" in out["sources"]["rag"]["error"]
    monkeypatch.setattr(ks, "mode", lambda s: "off")
    assert ks.search("q", 5)["sources"] == {}


def test_no_direct_confluence_or_sharepoint():
    import importlib.util

    from mi import runtime
    assert importlib.util.find_spec("mi.mocks.confluence_app") is None
    assert not [d for d in runtime.DEFS if d.key.startswith(("confluence_", "sharepoint_"))]


# ------------------------------------------------------------------ runbooks that can't be read don't hide the others
def test_bad_and_short_form_runbooks(tmp_path, monkeypatch):
    from mi import knowledge
    (tmp_path / "runbooks").mkdir()
    (tmp_path / "runbooks" / "bad.md").write_text("---\nid: RB-BAD-1\ntype: runbook\ntitle: a: b: c\n---\nx\n")
    (tmp_path / "runbooks" / "short.md").write_text("---\nid: RB-SHORT-1\ntype: runbook\ntitle: s\nsymptoms: nginx down\n"
                                                   "diagnostics: [host.service.status]\nremediation: linux.service.restart\n---\nx\n")
    monkeypatch.setattr(knowledge, "KNOWLEDGE_DIR", tmp_path)
    monkeypatch.setattr(knowledge, "_version", lambda: "t")
    monkeypatch.setitem(knowledge._CACHE, "docs", None)
    import mi.rbgit as rbgit
    monkeypatch.setattr(rbgit, "mode", lambda: "off")
    ids = [d["id"] for d in knowledge.docs()]
    assert ids == ["RB-SHORT-1"]
    d = knowledge.docs()[0]
    assert d["symptoms"] == ["nginx down"] and d["diagnostics"] == [{"action": "host.service.status"}]
    assert d["remediation"] == [{"action": "linux.service.restart", "id": "R1", "tier": 2}]
    (bad,) = knowledge.problems()
    assert bad["path"] == "runbooks/bad.md" and bad["line"] == 4          # the file's own line, not the YAML block's
    assert bad["error"].startswith("line 4, column") and "the line reads: title: a: b: c" in bad["error"]
    monkeypatch.setitem(knowledge._CACHE, "docs", None)


# ------------------------------------------------------------------ Git webhook
def test_git_webhook_signatures(monkeypatch):
    from mi import rbgit
    vals = {"rbgit_webhook_secret": "s3cret", "rbgit_mode": "live"}
    monkeypatch.setattr(rbgit, "_get", lambda k, d=None: vals.get(k, d))
    body = b'{"ref":"refs/heads/main"}'
    sig = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert rbgit.verify_webhook({"x-hub-signature-256": sig}, body)
    assert not rbgit.verify_webhook({"x-hub-signature-256": "sha256=00"}, body)
    assert rbgit.verify_webhook({"x-gitlab-token": "s3cret"}, body)
    assert not rbgit.verify_webhook({}, body)
    vals["rbgit_webhook_secret"] = ""
    assert not rbgit.verify_webhook({}, body)          # live without a secret: refused
    vals["rbgit_mode"] = "emulator"
    assert rbgit.verify_webhook({}, body)              # emulator: accepted


# ------------------------------------------------------------------ change records linked to an MI (read only)
def test_change_numbers_found_in_text():
    from mi.change_links import find
    out = "TASK [restart] ok\nextra_vars: {'change_number': 'CHG0012345'} ... CHG0012345 again, CHG0000007 and CHG12 and XCHG0011111"
    assert find(out) == ["CHG0012345", "CHG0000007"]
    assert find("") == []


def test_no_change_raising_left_in_the_platform():
    import mi.clients.servicenow as sn
    import mi.remediation as rem
    import mi.workflows.activities as act
    assert not hasattr(sn.ServiceNow, "change") and not hasattr(sn.ServiceNow, "emergency_change")
    assert not any(hasattr(rem, f) for f in ("change_for", "_wait_change", "_close_change"))
    assert not hasattr(act, "create_emergency_change")


# ------------------------------------------------------------------ AWX results in the RCA report
def test_rca_jobs_section():
    from mi.api.report_html import _jobs_html
    assert _jobs_html([], []) == ""
    jobs = [{"started": "2026-12-08T12:16:30Z", "step": "R1", "phase": "batch", "template": "Linux - Restart service",
             "hosts": ["lab-linux-2"], "status": "successful", "elapsed": 7.4, "job_id": 71, "url": "http://awx/#/jobs/71"},
            {"started": "2026-12-08T12:16:37Z", "step": "R1", "phase": "verify", "template": "<x>", "hosts": [],
             "status": "failed", "explanation": "unreachable", "job_id": 72}]
    h = _jobs_html(jobs, [{"number": "CHG0010013", "short_description": "Restart orders-api", "type": "normal",
                           "state": "Closed", "close_code": "successful", "url": "http://sn/chg", "detail": "AWX job 71"},
                          {"number": "CHG0099999", "found": False, "source": "warroom"}])
    assert "Remediation executed (AWX)" in h and "12:16:30" in h and "lab-linux-2" in h
    assert 'href="http://awx/#/jobs/71"' in h and "unreachable" in h and "&lt;x&gt;" in h
    assert 'href="http://sn/chg"' in h and "Closed · successful" in h and "AWX job 71" in h
    assert "not found in ServiceNow" in h and "read only" in h


# ------------------------------------------------------------------ removing a runbook file from the repository
def test_remove_runbook_file_from_emulated_repo(tmp_path, monkeypatch):
    import subprocess

    import pytest

    from mi import knowledge, rbgit, runtime
    state = tmp_path / "state"
    vals = {"rbgit_mode": "emulator", "rbgit_branch": "main", "rbgit_path": "runbooks", "rbgit_push": "direct"}
    monkeypatch.setattr(rbgit, "_get", lambda k, d=None: vals.get(k, d))
    monkeypatch.setattr(rbgit, "state_dir", lambda: state.mkdir(exist_ok=True) or state)
    monkeypatch.setattr(rbgit, "_drop_merged_drafts", lambda: [])
    monkeypatch.setattr(rbgit, "_save_status", lambda **kw: None)
    monkeypatch.setattr(knowledge, "bump", lambda: None)
    monkeypatch.setattr(runtime, "audit", lambda *a, **k: None)
    monkeypatch.setattr("mi.access._person", lambda **k: {})
    rbgit.pull("test")
    victim = sorted(p.name for p in rbgit.runbook_dir().glob("*.md"))[0]
    with pytest.raises(ValueError):
        rbgit.remove("README.md", "test")                       # outside the runbook folder
    with pytest.raises(ValueError):
        rbgit.remove("runbooks/../../etc/passwd.md", "test")
    out = rbgit.remove(f"runbooks/{victim}", "test")
    assert out["how"] == "direct" and not (rbgit.runbook_dir() / victim).exists()
    log = subprocess.run(["git", "--git-dir", str(state / "remote.git"), "log", "-1", "--format=%s", "--name-status"],
                         capture_output=True, text=True).stdout
    assert f"Remove runbook file {victim}" in log and f"D\trunbooks/{victim}" in log


def test_closing_evidence_from_awx_jobs():
    from mi.remediation import closing_evidence
    assert closing_evidence("X", []) == ""
    jobs = [{"phase": "check", "status": "successful", "job_id": 1, "template": "Linux - Restart service", "ended": "", "hosts": ["web-01"], "per_host": {}},
            {"phase": "batch", "status": "successful", "job_id": 2, "template": "Linux - Restart service",
             "ended": "2026-12-11T14:50:02.1", "hosts": ["web-01"], "per_host": {"web-01": {"ok": 3}}},
            {"phase": "verify", "status": "successful", "job_id": 3, "template": "Linux - Check service",
             "ended": "2026-12-11T14:50:09.9", "hosts": ["web-01"], "per_host": {"web-01": {"ok": 2}},
             "log": ["PLAY [Check nginx] ****", "TASK [Service is active (systemd)] ****", "ok: [web-01]",
                     "PLAY RECAP ****", "web-01 : ok=2 changed=0 unreachable=0 failed=0"]}]
    e = closing_evidence("X", jobs)
    assert e.startswith("Fix: AWX job 2 'Linux - Restart service' successful at 2026-12-11T14:50:02Z — web-01: ok")
    assert "Service check: AWX job 3 'Linux - Check service' successful" in e
    assert "ok: [web-01]" in e and "web-01 : ok=2 changed=0 unreachable=0 failed=0" in e


def test_delete_host_leaves_the_emulator_or_defers_to_real_awx(monkeypatch):
    import pytest

    from mi import remediation as rem
    from mi.clients import awx as awx_mod
    deleted, sql = [], []

    class Cli:
        def __init__(self, protected=False):
            self.protected = protected

        def _all(self, path):
            return [{"id": 1, "name": "MI Lab"}]

        def hosts(self, inv):
            return [{"id": 7 if not self.protected else 4, "name": "web-01"}]

        def delete_host(self, hid):
            if self.protected:
                raise RuntimeError("AWX HTTP 403: The built-in lab hosts can't be deleted.")
            deleted.append(hid)

    row = {"name": "web-01", "in_awx": True, "source": "manual"}
    monkeypatch.setattr(rem.db, "q1", lambda q, a=(): row if q.startswith("SELECT") else None)
    monkeypatch.setattr(rem.db, "q", lambda q, a=(): sql.append(q) or [])
    monkeypatch.setattr("mi.runtime.audit", lambda *a, **k: None)
    monkeypatch.setattr(awx_mod, "mode", lambda: "emulator")
    monkeypatch.setattr(rem, "_awx", lambda: Cli())
    rem.delete_host("web-01", "t")
    assert deleted == [7] and any(q.startswith("DELETE FROM mi_rem_host") for q in sql)
    sql.clear()
    monkeypatch.setattr(rem, "_awx", lambda: Cli(protected=True))
    with pytest.raises(ValueError, match="built-in"):
        rem.delete_host("web-01", "t")
    assert not sql                                                   # nothing deleted in the platform either
    monkeypatch.setattr(awx_mod, "mode", lambda: "live")
    row["source"] = "awx"
    with pytest.raises(ValueError, match="remove it in AWX"):
        rem.delete_host("web-01", "t")


def test_failure_reason_from_job_output():
    from mi.remediation import failure_reason
    assert failure_reason(["TASK [Service is active (systemd)]",
                           "FAILED: [web-01] redis is inactive on web-01 (systemctl is-active exit 3)"]) == \
        "redis is inactive on web-01 (systemctl is-active exit 3)"
    assert failure_reason(["UNREACHABLE: [web-02] Failed to connect to the host via ssh: Permission denied (publickey)"]) == \
        "web-02: Failed to connect to the host via ssh: Permission denied (publickey)"
    assert failure_reason(['fatal: [web-01]: FAILED! => {"changed": false, "msg": "no service name given"}']) == \
        "web-01: no service name given"
    assert failure_reason(["ok: [web-01]", "PLAY RECAP"]) == ""
