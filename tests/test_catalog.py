"""Tool catalog (HTTP + MCP, read-only), skill packs (SKILL.md, arguments from the incident) and workflow agent steps."""
import pytest
from fastapi.testclient import TestClient

from mi import skills, tool_catalog, workflowdef
from mi.agents import agent_steps
from mi.mocks import tools_app


# ------------------------------------------------------------------ skills: parsing and arguments
def test_skill_md_round_trip_and_errors():
    md = """---
id: demo-skill
name: Demo
description: d
tools: [sn.change.window]
when: {keywords: [down]}
steps:
  - tool: sn.change.window
    args: {cis: "{{impacted_cis}}", hours: 72}
---
# Body
Do this."""
    sk = skills.parse(md)
    assert sk["id"] == "demo-skill" and sk["instructions"].startswith("# Body") and sk["steps"][0]["args"]["hours"] == 72
    again = skills.parse(skills.to_markdown({**sk, "version": 2}))
    assert {k: again[k] for k in ("id", "name", "tools", "steps", "when")} == {k: sk[k] for k in ("id", "name", "tools", "steps", "when")}
    with pytest.raises(skills.SkillError, match="front matter"):
        skills.parse("# no front matter")
    with pytest.raises(skills.SkillError, match="YAML"):
        skills.parse("---\nname: [unclosed\n---\nx")


def test_render_args_keeps_types_and_fallbacks():
    ctx = {"impacted_cis": ["ci-a", "ci-b"], "hosts": [], "service": "", "number": "INC1", "priority": 1}
    out = skills.render_args({"cis": "{{impacted_cis}}", "ci": "{{impacted_cis.0}}", "host": "{{hosts.0|lab-1}}",
                              "svc": "{{service}}", "text": "MI {{number}} P{{priority}}", "n": 5}, ctx)
    assert out == {"cis": ["ci-a", "ci-b"], "ci": "ci-a", "host": "lab-1", "text": "MI INC1 P1", "n": 5}   # empty service dropped


def test_applies_by_keyword_or_service():
    sk = {"when": {"keywords": ["nginx"], "services": ["Orders"]}}
    assert skills.applies(sk, "nginx down on web-1", [])
    assert skills.applies(sk, "slow", ["Orders"])
    assert not skills.applies(sk, "slow", ["Billing"])
    assert skills.applies({"when": {}}, "anything", [])


def test_bundled_skills_parse_and_use_read_tools():
    from mi.tools.registry import TOOLS
    for f in skills.BUNDLED.glob("*/SKILL.md"):
        sk = skills.parse(f.read_text(), f.parent.name)
        assert sk["id"] == f.parent.name and sk["instructions"]
        for t in sk["tools"] + [s["tool"] for s in sk["steps"]]:
            assert t in TOOLS and TOOLS[t][0] == 0, (f, t)


# ------------------------------------------------------------------ agent step conditions and validation
def test_step_conditions():
    f = {"title": "Orders portal 5xx", "symptoms": "", "impacted_services": ["Orders"], "priority": 2}
    assert agent_steps.matches({}, f) == (True, "always")
    assert agent_steps.matches({"keywords": ["5xx"], "priorities": [1, 2]}, f)[0]
    ok, why = agent_steps.matches({"priorities": [1]}, f)
    assert not ok and "P2" in why
    assert not agent_steps.matches({"services": ["Billing"]}, f)[0]


def test_place_puts_agent_steps_after_their_anchor():
    steps = [{"id": "triage"}, {"id": "declare"}, {"id": "comms"}, {"id": "investigate"}, {"id": "rca"},
             {"id": "as-x", "kind": "agent_step", "hook": "after_resolve"}, {"id": "as-y", "kind": "agent_step", "hook": "after_triage"}]
    assert [s["id"] for s in workflowdef.place(steps)] == ["triage", "as-y", "declare", "comms", "investigate", "rca", "as-x"]


def test_validate_agent_step(monkeypatch):
    monkeypatch.setattr(tool_catalog, "read_names", lambda: {"edge.status", "sn.change.window"})
    monkeypatch.setattr(skills, "get", lambda sid: {"id": sid} if sid == "edge-check" else None)
    st = workflowdef.validate_agent_step({"hook": "after_declare", "agent": "task", "title": "Edge check",
                                          "config": {"skills": ["edge-check"], "tools": ["edge.status"], "when": {"priorities": [1, "9"]}}},
                                         {"as-edge-check"})
    assert st["id"] == "as-edge-check-2" and st["stage"] == "DECLARED" and st["config"]["when"] == {"priorities": [1]}
    with pytest.raises(ValueError, match="skills"):
        workflowdef.validate_agent_step({"hook": "after_declare", "agent": "task", "config": {}}, set())
    with pytest.raises(ValueError, match="where it runs"):
        workflowdef.validate_agent_step({"hook": "never", "agent": "task", "config": {"skills": ["edge-check"]}}, set())
    with pytest.raises(ValueError, match="not available"):
        workflowdef.validate_agent_step({"hook": "after_declare", "agent": "task",
                                         "config": {"skills": ["edge-check"], "tools": ["sap.job.cancel"]}}, set())


# ------------------------------------------------------------------ tools: HTTP rules and execution helpers
def test_http_tool_rules(monkeypatch):
    monkeypatch.setattr(tool_catalog, "get", lambda n: None)
    base = {"name": "edge.status", "params": [], "http": {"method": "GET", "url": "https://x/y"}}
    monkeypatch.setattr(tool_catalog.db, "q", lambda *a, **k: [])
    for bad, msg in [({**base, "name": "Edge"}, "name"), ({**base, "name": "sap.job.cancel"}, "built-in"),
                     ({**base, "http": {"method": "DELETE", "url": "https://x"}}, "only read"),
                     ({**base, "http": {"method": "POST", "url": "https://x"}}, "confirmation"),
                     ({**base, "http": {"method": "GET", "url": "https://x/{{id}}"}}, "no parameter"),
                     ({**base, "http": {"method": "GET", "url": "https://x", "headers": {"Authorization": "x"}}}, "Vault"),
                     ({**base, "http": {"method": "GET", "url": "https://x", "auth": "bearer"}}, "Vault secret")]:
        with pytest.raises(tool_catalog.ToolError, match=msg):
            tool_catalog.save_http(bad, "t")


def test_coerce_pick_and_blocked_targets():
    p = [{"name": "n", "type": "integer", "required": True}, {"name": "tags", "type": "array", "required": False},
         {"name": "on", "type": "boolean", "required": False}]
    assert tool_catalog._coerce(p, {"n": "3", "tags": "a, b", "on": "yes"}) == {"n": 3, "tags": ["a", "b"], "on": True}
    with pytest.raises(tool_catalog.ToolError, match="required"):
        tool_catalog._coerce(p, {})
    data = {"regions": [{"r": "eu", "s": "ok"}, {"r": "us", "s": "down"}]}
    assert tool_catalog._pick(data, "regions.*.s") == ["ok", "down"] and tool_catalog._pick(data, "regions.1.r") == "us"
    for url in ("http://169.254.169.254/latest", "http://metadata.google.internal/x"):
        with pytest.raises(tool_catalog.ToolError, match="blocked"):
            tool_catalog._check_target(url)


# ------------------------------------------------------------------ MCP client against the emulator
def test_mcp_client_lists_and_calls(monkeypatch):
    import httpx
    from mi.clients.mcp import MCP, MCPError
    tc = TestClient(tools_app.app)

    def fake_post(url, json=None, headers=None, **_):
        r = tc.post("/mcp", json=json, headers=headers)
        return httpx.Response(r.status_code, headers=dict(r.headers), content=r.content)
    monkeypatch.setattr(httpx, "post", fake_post)
    c = MCP("http://emu/mcp", {"Authorization": f"Bearer {tools_app.TOKEN}"}).open()
    names = {t["name"]: t for t in c.tools()}
    assert names["cert_expiry"]["annotations"]["readOnlyHint"] and names["cache_purge"]["annotations"]["destructiveHint"]
    assert c.call("cert_expiry", {"host": "orders.northwind.example"})["days_left"] == 6
    with pytest.raises(MCPError):
        c.call("cert_expiry", {})
    with pytest.raises(MCPError, match="refused"):
        MCP("http://emu/mcp", {"Authorization": "Bearer wrong"}).open()
