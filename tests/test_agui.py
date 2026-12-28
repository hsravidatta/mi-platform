"""AG-UI layer: events valid per the official SDK, shared-state patches, intents, approval interrupt and resume."""
import asyncio
import json

from ag_ui.core import events as E
from ag_ui.core import types as T

from mi import agui


def _events(frames):
    out = []
    for f in frames:
        for line in f.splitlines():
            if line.startswith("data:"):
                out.append(json.loads(line[5:]))
    return out


def test_patch_is_json_patch_on_top_level_keys():
    old = {"stage": "INVESTIGATING", "confidence": 0.6, "gone": 1}
    new = {"stage": "MITIGATING", "confidence": 0.6, "approvals": [{"id": "A"}]}
    ops = agui.patch(old, new)
    assert {"op": "replace", "path": "/stage", "value": "MITIGATING"} in ops
    assert {"op": "add", "path": "/approvals", "value": [{"id": "A"}]} in ops
    assert {"op": "remove", "path": "/gone"} in ops and len(ops) == 3
    E.StateDeltaEvent(delta=ops)                     # the SDK accepts it as JSON Patch


def test_intents():
    assert agui._intent("Approve only the safe steps") == "approve"
    assert agui._intent("what changed before INC0010171?") == "changes"
    assert agui._intent("draft the exec update") == "exec"
    assert agui._intent("who is on call for SAP?") == "people"
    assert agui._intent("how do we restart nginx?") == "knowledge"
    assert agui._intent("why is it down") == "status" and agui._intent("hello") == "status"


def test_interrupts_are_valid_run_finished_outcome():
    st = {"number": "INC1", "approvals": [{"id": "INC1-R1", "title": "Restart nginx", "tier": 2, "why": "w",
                                           "blast_radius": "1 host", "rollback": "stop", "change": None, "since": "x"}]}
    ints = agui._interrupts(st)
    ev = E.RunFinishedEvent(thread_id="t", run_id="r", outcome={"type": "interrupt", "interrupts": ints})
    d = json.loads(agui.sse(ev)[5:])
    assert d["outcome"]["type"] == "interrupt" and d["outcome"]["interrupts"][0]["id"] == "approve:INC1-R1"
    assert d["outcome"]["interrupts"][0]["responseSchema"]["properties"]["decision"]["enum"] == ["approve", "reject"]


def test_tool_ledger_row_becomes_a_tool_call_sequence():
    row = {"id": 7, "agent": "agent-erp", "tool": "splunk.search", "args": {"host": "web-02"}, "allowed": True,
           "reason": "allow", "latency_ms": 12, "result_preview": '{"events": []}'}
    evs = _events(agui.sse(x) for x in agui.tool_events(row))
    assert [e["type"] for e in evs] == ["TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END", "TOOL_CALL_RESULT"]
    assert evs[0]["toolCallName"] == "splunk.search" and json.loads(evs[1]["delta"]) == {"host": "web-02"}


def test_resume_applies_the_decision_with_the_rest_rules(monkeypatch):
    calls = []

    async def decide(aid, decision, reason):
        calls.append((aid, decision, reason))
        return {"ok": True}

    monkeypatch.setattr(agui.db, "q1", lambda sql, args=(): {"incident": "INC1"})
    monkeypatch.setattr(agui, "mi_state", lambda n: {"number": n, "approvals": []})
    inp = T.RunAgentInput.model_validate({"threadId": "t", "runId": "r2", "state": {}, "messages": [], "tools": [],
                                          "context": [], "forwardedProps": {"incident": "INC1"},
                                          "resume": [{"interruptId": "approve:INC1-R1", "status": "resolved",
                                                      "payload": {"decision": "approve"}},
                                                     {"interruptId": "approve:INC1-R2", "status": "cancelled"}]})

    async def run():
        return [f async for f in agui.commander(inp, {"name": "p"}, decide)]
    evs = _events(asyncio.run(run()))
    types = [e["type"] for e in evs]
    assert calls == [("INC1-R1", "approve", "")]
    assert types[0] == "RUN_STARTED" and types[-1] == "RUN_FINISHED" and "STATE_SNAPSHOT" in types
    text = "".join(e["delta"] for e in evs if e["type"] == "TEXT_MESSAGE_CONTENT")
    assert "Approved INC1-R1" in text and "INC1-R2 for later" in text
    assert evs[-1]["outcome"] == {"type": "success"}


def test_errors_end_the_run_cleanly(monkeypatch):
    def boom(n):
        raise RuntimeError("db down")
    monkeypatch.setattr(agui, "mi_state", boom)
    inp = T.RunAgentInput.model_validate({"threadId": "t", "runId": "r", "state": {}, "tools": [], "context": [],
                                          "forwardedProps": {}, "messages": [{"id": "m", "role": "user", "content": "why is INC0000009 down"}]})

    async def run():
        return [f async for f in agui.commander(inp, {}, None)]
    evs = _events(asyncio.run(run()))
    assert evs[0]["type"] == "RUN_STARTED" and evs[-1]["type"] == "RUN_ERROR" and "db down" in evs[-1]["message"]
