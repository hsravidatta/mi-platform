"""Local AWX job template catalog, indexed runbook search and the Runbook agent's choice."""
from fastapi.testclient import TestClient

from mi import awx_catalog
from mi.mocks import awx_app

H = {"Authorization": "Bearer x"}


def _t(name, labels=(), survey=None, desc=""):
    return {"id": 1, "name": name, "description": desc, "playbook": "x.yml", "project": 1,
            "summary_fields": {"labels": {"results": [{"id": i, "name": n} for i, n in enumerate(labels)]}},
            "_survey_spec": survey}


def test_derive_from_labels_mapping_and_name():
    d = awx_catalog.derive(_t("Web - Restart nginx", ["mi-remediation", "mi-action:linux.service.restart", "mi-os:linux",
                                                      "mi-service:NGINX", "mi-tier:3"]), {})
    assert (d["action"], d["os"], d["services"], d["tier"], d["derived_from"]) == ("linux.service.restart", "linux", ["nginx"], 3, "labels")
    d = awx_catalog.derive(_t("Ops - bounce the app"), {"Ops - bounce the app": "linux.service.restart"})
    assert d["action"] == "linux.service.restart" and d["derived_from"] == "action mapping"
    d = awx_catalog.derive(_t("Windows - Restart service"), {})
    assert (d["action"], d["os"], d["services"], d["derived_from"]) == ("windows.service.restart", "windows", [], "name")
    d = awx_catalog.derive(_t("Linux - Check service"), {})
    assert d["action"] == "host.service.status" and d["read_only"]
    # service-specific by name only when the survey default agrees (or there is none)
    assert awx_catalog.derive(_t("Cache - Restart redis", survey={"spec": [{"variable": "service", "default": "redis"}]}), {})["services"] == ["redis"]
    assert awx_catalog.derive(_t("Cache - Restart redis", survey={"spec": [{"variable": "service", "default": "memcached"}]}), {})["services"] == []
    assert awx_catalog.derive(_t("Unrelated thing"), {})["action"] is None


def test_emulator_offers_what_the_sync_needs():
    c = TestClient(awx_app.app)
    awx_app.S["activity"], awx_app.S["notify"] = [], {}
    r = c.get("/api/v2/job_templates/?labels__name=mi-remediation&page_size=50", headers=H).json()
    names = [t["name"] for t in r["results"]]
    assert "Web - Restart nginx" in names and "Linux - Stop service" not in names and "Linux - Ping" not in names
    assert c.get("/api/v2/job_templates/12/survey_spec/", headers=H).json()["spec"][0]["default"] == "nginx"
    assert c.get("/api/v2/job_templates/4/launch/", headers=H).json()["variables_needed_to_start"] == ["service"]
    t = c.post("/api/v2/job_templates/", headers=H, json={"name": "T - Restart redis", "playbook": "linux_restart_service.yml",
                                                           "labels": ["mi-remediation", "mi-service:redis"]}).json()
    rev = c.post("/api/v2/projects/2/update/", headers=H).json()["scm_revision"]
    acts = c.get("/api/v2/activity_stream/?id__gt=0&order_by=id", headers=H).json()["results"]
    assert [(a["operation"], a["object1"]) for a in acts][-2:] == [("create", "job_template"), ("update", "project")]
    assert c.get("/api/v2/projects/2/", headers=H).json()["scm_revision"] == rev
    c.delete(f"/api/v2/job_templates/{t['id']}/", headers=H)
    assert c.get(f"/api/v2/job_templates/{t['id']}/", headers=H).status_code == 404
    page = c.get("/api/v2/job_templates/?page_size=5", headers=H).json()
    assert len(page["results"]) == 5 and page["next"].startswith("/api/v2/job_templates/?page=2")
    awx_app.lab_catalog_reset()


def test_runbook_choice_skips_other_hosts_and_services(monkeypatch):
    from mi.agents import runbook as rb
    docs = {"RB-OTHER-HOST": {"id": "RB-OTHER-HOST", "cis": []}, "RB-SAP": {"id": "RB-SAP", "cis": []},
            "RB-OK": {"id": "RB-OK", "cis": []}}
    hits = [{"id": "RB-OTHER-HOST", "hosts": ["web-02"], "services": ["nginx"]},
            {"id": "RB-SAP", "hosts": [], "services": ["sap-order-to-cash"]},
            {"id": "RB-OK", "hosts": [], "services": []}]
    monkeypatch.setattr(rb, "slots", lambda n, t: {"scope": [], "service": "nginx", "hosts": ["web-01"]})
    monkeypatch.setattr(rb.knowledge, "get", lambda i: docs.get(i))
    calls = []

    def call(agent, tool, args, incident=None):
        calls.append(tool)
        return {"results": hits} if tool == "runbook.search" else {"runbook_id": None}
    monkeypatch.setattr(rb.registry, "call", call)
    assert rb.find({"number": "INC1", "symptoms": "nginx down on web-01"})["runbook_id"] == "RB-OK"
    hits.pop()                                                       # nothing written fits: ask the catalog
    assert rb.find({"number": "INC1", "symptoms": "nginx down on web-01"})["runbook_id"] is None
    assert calls[-1] == "awx.catalog.propose"


def test_runbook_fingerprint_changes_with_content():
    from mi import runbook_index
    a = [{"id": "RB-1", "title": "t", "symptoms": ["x down"], "body": "b"}]
    b = [{"id": "RB-1", "title": "t", "symptoms": ["x down", "x stopped"], "body": "b"}]
    assert runbook_index.fingerprint(a) == runbook_index.fingerprint(list(a))
    assert runbook_index.fingerprint(a) != runbook_index.fingerprint(b)
    f = runbook_index._fields({"cis": ["ci-1"], "remediation": [{"action": "linux.service.restart",
                                                                 "params": {"service": "Nginx", "hosts": ["web-01"]}}]})
    assert f == {"cis": ["ci-1"], "services": ["nginx"], "hosts": ["web-01"], "actions": ["linux.service.restart"]}
