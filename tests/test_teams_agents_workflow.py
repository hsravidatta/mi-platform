"""Pure tests for the Teams link/transcript parsers, agent selection, workflow definition helpers and the SolarWinds emulator."""
import copy

from fastapi.testclient import TestClient

from mi import m365, workflowdef
from mi.agents import registry
from mi.mocks import observability_app


def test_parse_channel_link():
    link = ("https://teams.microsoft.com/l/channel/19%3Aabc123%40thread.tacv2/MI%20INC0010046%20war%20room"
            "?groupId=11111111-2222-3333-4444-555555555555&tenantId=t")
    b = m365.parse_channel_link(link)
    assert b["channel_id"] == "19:abc123@thread.tacv2"
    assert b["team_id"] == "11111111-2222-3333-4444-555555555555"
    assert b["channel_name"] == "MI INC0010046 war room"
    assert m365.parse_channel_link("https://example.com/nothing") is None
    assert m365.is_meeting_link("https://teams.microsoft.com/l/meetup-join/19%3ameeting_x/0")


def test_parse_vtt_and_plain_text():
    vtt = "WEBVTT\n\n1\n00:01:02.000 --> 00:01:05.000\n<v Priya Nair>Roll back the transport now.</v>\n"
    assert m365.parse_vtt(vtt) == [("00:01:02", "Priya Nair", "Roll back the transport now.")]
    assert m365.parse_vtt("Ravi Kumar: enqueue locks are clearing") == [("", "Ravi Kumar", "enqueue locks are clearing")]


def test_registry_select_respects_triggers_and_workflow(monkeypatch):
    seeded = [dict(id=k, name=v["name"], triggers=v["triggers"], enabled=True) for k, v in registry.SEED.items()]
    monkeypatch.setattr(registry, "agents", lambda include_disabled=True: seeded)
    picked = {a["id"]: a for a in registry.select("SAP S/4HANA order posting stuck", [], p1=True)}
    assert "erp" in picked and picked["erp"]["matched"]
    assert "network" in picked and not picked["network"]["matched"]      # rule-out on every P1
    only = registry.select("SAP S/4HANA order posting stuck", [], p1=True, allowed=["erp"])
    assert [a["id"] for a in only] == ["erp"]


def test_workflow_helpers_on_default():
    d = copy.deepcopy(workflowdef.DEFAULT)
    assert workflowdef.cfg(d, "declare", "tier") == 2
    assert workflowdef.enabled(d, "rca")
    d["steps"][[s["id"] for s in d["steps"]].index("investigate")]["config"]["agents"] = {"cloud": False}
    assert not workflowdef.agent_enabled(d, "cloud")
    assert workflowdef.agent_enabled(d, "brand-new-agent")              # default_new_agents


def test_observability_emulator_auth(monkeypatch):
    alerts = [{"id": "A1", "subject": "HostCpuHigh on vm-sap-db-01", "currentState": "CRITICAL", "app": "SAP S/4HANA Order-to-Cash",
               "resource": {"name": "vm-sap-db-01"}, "tags": {"rule": "HostCpuHigh", "lob": "Cloud"}, "description": "CPU 92%",
               "createdDate": "2026-12-06T10:00:00+00:00", "_updated": "2026-12-06T10:00:00+00:00"}]
    monkeypatch.setattr(observability_app, "_alerts", lambda *a, **k: alerts)
    c = TestClient(observability_app.app)
    assert c.get("/dynatrace/api/v2/problems").status_code == 401
    p = c.get("/dynatrace/api/v2/problems", headers={"Authorization": "Api-Token dt0c01.abcdef"}).json()["problems"]
    assert p and p[0]["rootCauseEntity"]["name"] == "vm-sap-db-01"
    tok = c.post("/appd/controller/api/oauth/access_token", data={"grant_type": "client_credentials",
                 "client_id": "mi@customer1", "client_secret": "x"}).json()["access_token"]
    v = c.get("/appd/controller/rest/applications/SAP%20S%2F4HANA%20Order-to-Cash/problems/healthrule-violations",
              headers={"Authorization": f"Bearer {tok}"})
    assert v.status_code == 200 and v.json()[0]["severity"] == "CRITICAL"
    r = c.post("/splunk/services/search/jobs", headers={"Authorization": "Bearer t"},
               data={"search": 'search index=main host="vm-sap-db-01" error', "exec_mode": "oneshot", "output_mode": "json"})
    assert r.json()["results"] and r.json()["results"][0]["host"] == "vm-sap-db-01"

def test_avatar_png_and_photo_sniffing():
    import pytest
    from mi import avatar, profile
    data = avatar.png("Priya Nair", 64)
    assert data.startswith(b"\x89PNG\r\n\x1a\n") and avatar.initials("priya.nair@x.example") == "PN"
    assert profile.sniff(data) == "image/png"
    assert profile.sniff(b"\xff\xd8\xff\xe0rest") == "image/jpeg"
    with pytest.raises(profile.PhotoError):
        profile.sniff(b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>")


def test_channel_link_checks_before_saving(monkeypatch):
    import pytest
    from mi import m365
    real = ("https://teams.microsoft.com/l/channel/19%3A3f9a2b%40thread.tacv2/MI%20War%20Room"
            "?groupId=2b7c1d0e-1111-2222-3333-444455556666&tenantId=9d1f0c3a-aaaa-bbbb-cccc-ddddeeeeffff")
    p = m365.parse_channel_link(real)
    assert p["channel_id"] == "19:3f9a2b@thread.tacv2" and p["tenant_id"].startswith("9d1f0c3a")
    monkeypatch.setattr(m365, "mode", lambda: "emulator")
    with pytest.raises(ValueError, match="emulator mode"):
        m365.bind("INC1", "warroom", real, "manual", "Priya")
    with pytest.raises(ValueError, match="link to the team, not to a channel"):
        m365.bind("INC1", "warroom", "https://teams.microsoft.com/l/team/19%3Aa%40thread.tacv2/conversations?groupId=x",
                  "manual", "Priya")
    assert "EMULATOR" in m365.explain("Graph POST /teams/x/channels/y/messages: HTTP 404 Not Found")
