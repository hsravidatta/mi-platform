"""MI intake routing: which ServiceNow incidents start a major-incident workflow, and how."""
import asyncio

from mi.intake import router
from mi.mocks import snow_query


class FakeR:
    def __init__(self):
        self.keys = set()

    def set(self, k, v, nx=False, ex=None):
        if nx and k in self.keys:
            return False
        self.keys.add(k)
        return True


class FakeClient:
    def __init__(self):
        self.started = []

    async def start_workflow(self, name, inp, **kw):
        self.started.append((name, inp, kw["id"]))


def _run(monkeypatch, inc, row=None):
    monkeypatch.setattr(router, "R", FakeR())
    monkeypatch.setattr(router.db, "q1", lambda *a, **k: row)
    monkeypatch.setattr(router.db, "q", lambda *a, **k: [])
    monkeypatch.setattr(router, "_related_mi", lambda inc: None)
    monkeypatch.setattr(router.events, "emit", lambda *a, **k: None)
    c = FakeClient()
    asyncio.run(router.on_itsm(c, inc))
    return c.started


def test_p1_starts_mi_with_cockpit_declaration(monkeypatch):
    started = _run(monkeypatch, {"number": "INC1", "priority": "1 - Critical", "active": "true", "sys_updated_on": "x"})
    assert started == [("MajorIncidentWorkflow", {"number": "INC1", "speed": router.settings.demo_speed}, "mi-INC1")]


def test_p2_accepted_in_mim_workbench_starts_already_declared(monkeypatch):
    started = _run(monkeypatch, {"number": "INC2", "priority": "2 - High", "active": "true", "sys_updated_on": "x",
                                 "major_incident_state": "Accepted", "sys_updated_by": "ryan.mitchell"})
    assert started and started[0][1]["declared_by"] == "servicenow:ryan.mitchell"


def test_p2_proposed_starts_mi_and_p3_does_not(monkeypatch):
    assert _run(monkeypatch, {"number": "INC3", "priority": "2", "active": "true", "major_incident_state": "Proposed"})
    assert not _run(monkeypatch, {"number": "INC4", "priority": "3", "active": "true"})


def test_rejected_mi_only_reopens_when_servicenow_accepts(monkeypatch):
    row = {"mode": "watch", "stage": "REJECTED"}
    assert not _run(monkeypatch, {"number": "INC5", "priority": "1", "active": "true"}, row)
    assert _run(monkeypatch, {"number": "INC5", "priority": "1", "active": "true", "major_incident_state": "accepted"}, row)


def test_new_query_operator_in_emulator():
    rows = [{"n": 1, "active": "true", "priority": "1"}, {"n": 2, "active": "true", "priority": "3", "major_incident_state": "accepted"},
            {"n": 3, "active": "true", "priority": "3"}]
    q = "active=true^major_incident_state=proposed^ORmajor_incident_state=accepted^NQactive=true^priority=1"
    assert [r["n"] for r in snow_query.apply(rows, q)] == [1, 2]


def test_brand_aliases():
    from mi import runtime
    al = {"ServiceNow": "IRIS", "Microsoft Teams": "DS Chat"}
    assert runtime.brand("P1 raised in ServiceNow, posted to Teams", al) == "P1 raised in IRIS, posted to DS Chat"
    assert runtime.brand("servicenow.example (lowercase hostnames stay)", al) == "servicenow.example (lowercase hostnames stay)"


def test_brand_is_idempotent_when_alias_contains_product_name():
    from mi import runtime
    al = {"ServiceNow": "ServiceNow Prod", "Microsoft Teams": "MS Teams"}
    once = runtime.brand("Resolved in ServiceNow; posted to Teams", al)
    assert once == "Resolved in ServiceNow Prod; posted to MS Teams" and runtime.brand(once, al) == once
