"""AI usage metering, the LiteLLM emulator and the Incidents list sorting (no database needed)."""
from fastapi.testclient import TestClient

from mi import usage
from mi.api import app as api
from mi.mocks import litellm_app


def test_emulator_returns_usage_and_never_invents():
    c = TestClient(litellm_app.app)
    r = c.post("/v1/chat/completions", json={"model": "mi-fast", "messages": [
        {"role": "system", "content": "Rewrite as a 3-line executive update. Keep every number. Add nothing."},
        {"role": "user", "content": "Payroll down for 42 minutes. ETA 15:30."}]}).json()
    assert r["choices"][0]["message"]["content"] == "Payroll down for 42 minutes. ETA 15:30."
    u = r["usage"]
    assert u["prompt_tokens"] > 0 and u["completion_tokens"] > 0 and u["total_tokens"] == u["prompt_tokens"] + u["completion_tokens"]
    tags = c.post("/v1/chat/completions", json={"model": "mi-fast", "messages": [
        {"role": "system", "content": "Tag this message. Answer with a comma-separated subset of: decision, action, question. Nothing else."},
        {"role": "user", "content": "Decision: we roll back now"}]}).json()["choices"][0]["message"]["content"]
    assert "decision" in tags


def test_cost_uses_model_then_alias_then_star(monkeypatch):
    monkeypatch.setattr(usage, "_prices", lambda: {"mi-fast": [1, 2], "reasoning": [3, 15], "*": [10, 10]})
    assert usage.cost("mi-fast", "fast", 1_000_000, 500_000) == 2.0
    assert usage.cost("gpt-x", "reasoning", 1_000_000, 0) == 3.0
    assert usage.cost("other", "x", 100_000, 100_000) == 2.0
    monkeypatch.setattr(usage, "_prices", lambda: {})
    assert usage.cost("mi-fast", "fast", 10**6, 10**6) == 0.0


def test_scope_attributes_incident(monkeypatch):
    seen = []
    monkeypatch.setattr(usage.db, "q1", lambda sql, p: seen.append(p) or {"id": 1})
    monkeypatch.setattr(usage, "_prices", lambda: {})
    with usage.scope("INC1"):
        usage.record(agent="agent-scribe", incident=None, alias="fast", model="mi-fast", input_tokens=10, output_tokens=2)
    usage.record_remote("INC2", "agent-erp", [{"model": "mi-fast", "input_tokens": 5, "output_tokens": 1}])
    assert seen[0][0] == "INC1" and seen[1][0] == "INC2" and seen[1][1] == "agent-erp"


def test_rules_mode_makes_no_call_and_meters_nothing(monkeypatch):
    from mi.clients import llm
    monkeypatch.setattr(llm.settings, "llm_mode", "rules")
    monkeypatch.setattr(llm, "_meter", lambda *a, **k: (_ for _ in ()).throw(AssertionError("metered")))
    assert llm.complete("fast", "s", "u", agent="agent-x") is None


def test_incident_list_sorts_are_whitelisted():
    assert set(api.SORTS) >= {"opened", "priority", "owner", "stage", "number"}
    assert all(";" not in v for v in api.SORTS.values())
    assert "owner IS NULL AND EXISTS" in api.VIEWS_SQL["mine"]           # resolved-without-ownership shows in My MIs
