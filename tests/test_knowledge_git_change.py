"""Knowledge sources (RAG agent, Confluence, SharePoint), runbooks in Git, change control and AWX results in the RCA."""
import base64
import hashlib
import hmac

from fastapi.testclient import TestClient

from mi.mocks import confluence_app, graph_app, rag_app

BASIC = {"Authorization": "Basic " + base64.b64encode(b"ops@northwind.example:tok").decode()}


# ------------------------------------------------------------------ RAG agent emulator
def test_rag_retrieve_ranks_and_answers():
    r = rag_app.retrieve("how do we restart nginx during an incident", 3)
    assert r["passages"] and len(r["passages"]) <= 3
    assert all({"doc_id", "title", "source", "url", "text", "score"} <= set(p) for p in r["passages"])
    assert "restart" in r["answer"].lower()
    scores = [p["score"] for p in r["passages"]]
    assert scores == sorted(scores, reverse=True)


def test_rag_source_filter():
    r = rag_app.retrieve("change management emergency approval", 5, ["sharepoint"])
    assert r["passages"] and {p["source"] for p in r["passages"]} == {"sharepoint"}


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


# ------------------------------------------------------------------ Confluence emulator
def test_confluence_cql_search_needs_basic_auth():
    c = TestClient(confluence_app.app)
    q = {"cql": 'type=page AND text ~ "restart service" AND space in ("ITOPS")'}
    assert c.get("/wiki/rest/api/search", params=q).status_code == 401
    r = c.get("/wiki/rest/api/search", params=q, headers=BASIC).json()
    assert r["size"] >= 1 and r["results"][0]["content"]["type"] == "page"
    other = c.get("/wiki/rest/api/search", params={"cql": 'text ~ "restart" AND space in ("HR")'}, headers=BASIC).json()
    assert other["size"] == 0
    pid = r["results"][0]["content"]["id"]
    assert "<p>" in c.get(f"/wiki/api/v2/pages/{pid}", headers=BASIC).json()["body"]["storage"]["value"]


# ------------------------------------------------------------------ SharePoint (Microsoft Search over Graph)
def test_graph_search_app_only_requires_region():
    c = TestClient(graph_app.app)
    tok = c.post("/oauth2/v2.0/token", data={"grant_type": "client_credentials"}).json()["access_token"]
    h = {"Authorization": f"Bearer {tok}"}
    req = {"entityTypes": ["driveItem"], "query": {"queryString": "change management emergency"}, "size": 5}
    assert c.post("/v1.0/search/query", json={"requests": [req]}, headers=h).status_code == 400
    r = c.post("/v1.0/search/query", json={"requests": [dict(req, region="IND")]}, headers=h).json()
    hits = r["value"][0]["hitsContainers"][0]["hits"]
    assert hits and hits[0]["rank"] == 1 and hits[0]["resource"]["webUrl"].startswith("http")


# ------------------------------------------------------------------ merging the three sources
def test_knowledge_search_merges_dedupes_and_reports(monkeypatch):
    from mi import knowledge_sources as ks
    hit = lambda src, n: {"title": f"{src}{n}", "url": f"u/{src}/{n}", "source": src, "text": "t"}  # noqa: E731
    monkeypatch.setattr(ks, "mode", lambda s: "emulator")
    monkeypatch.setitem(ks.FN, "rag", lambda q, k: {"answer": "A", "hits": [hit("rag", 1), hit("confluence", 1)]})
    monkeypatch.setitem(ks.FN, "confluence", lambda q, k: {"hits": [hit("confluence", 1), hit("confluence", 2)]})

    def boom(q, k):
        raise RuntimeError("down")
    monkeypatch.setitem(ks.FN, "sharepoint", boom)
    out = ks.search("q", 2)
    urls = [h["url"] for h in out["results"]]
    assert out["answer"] == "A"
    assert len(urls) == len(set(urls)) == 3
    assert urls[0] == "u/rag/1"
    assert out["sources"]["sharepoint"]["ok"] is False and "down" in out["sources"]["sharepoint"]["error"]
    assert out["sources"]["rag"]["ok"] and out["sources"]["rag"]["count"] == 2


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


# ------------------------------------------------------------------ change control
def test_change_approval_states():
    from mi.remediation import _approved_in_sn
    assert _approved_in_sn({"state": "-4", "approval": "requested"}) is None
    assert _approved_in_sn({"state": "-3", "approval": "requested"}) is None
    assert _approved_in_sn({"state": "-2", "approval": "approved"}) is True
    assert _approved_in_sn({"state": "-1"}) is True
    assert _approved_in_sn({"state": "-4", "approval": "rejected"}) is False
    assert _approved_in_sn({"state": "4"}) is False


# ------------------------------------------------------------------ AWX results in the RCA report
def test_rca_jobs_section():
    from mi.api.report_html import _jobs_html
    assert _jobs_html([], []) == ""
    jobs = [{"started": "2026-12-08T12:16:30Z", "step": "R1", "phase": "batch", "template": "Linux - Restart service",
             "hosts": ["lab-linux-2"], "status": "successful", "elapsed": 7.4, "job_id": 71, "url": "http://awx/#/jobs/71"},
            {"started": "2026-12-08T12:16:37Z", "step": "R1", "phase": "verify", "template": "<x>", "hosts": [],
             "status": "failed", "explanation": "unreachable", "job_id": 72}]
    h = _jobs_html(jobs, [{"text": "Change CHG0010013 closed in ServiceNow: successful"}])
    assert "Remediation executed (AWX)" in h and "12:16:30" in h and "lab-linux-2" in h
    assert 'href="http://awx/#/jobs/71"' in h and "unreachable" in h and "&lt;x&gt;" in h
    assert "CHG0010013" in h
