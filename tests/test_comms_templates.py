"""War-room and executive message templates: fixed wording, facts from code."""
import pytest

from mi import comms_templates as ct


def test_render_drops_lines_with_empty_values_and_uses_fallbacks():
    t = "Update · {{number}}\nCause: {{cause|under investigation}}\nRuled out: {{ruled_out}}\n\nOwner: {{owner}}"
    title, body = ct.render(t, {"number": "INC1", "cause": "", "ruled_out": "", "owner": "Priya"})
    assert title == "Update · INC1"
    assert body == "Cause: under investigation\n\nOwner: Priya"
    assert ct.render(t, {"number": "INC1", "cause": "DNS", "ruled_out": "network", "owner": "P"})[1].splitlines()[:2] == \
        ["Cause: DNS", "Ruled out: network"]


def test_defaults_use_only_known_placeholders_and_have_a_title():
    for key, d in ct.DEFAULTS.items():
        assert ct.unknown(d["text"]) == [], key
        assert ct.render(d["text"], {k: "x" for k in ct.VARS})[0], key
    assert set(ct.DEFAULTS) == {f"{c}.{m}" for c in ("warroom", "exec") for m in ("declared", "update", "resolved")} | {"exec.rca"}


def test_save_refuses_typos(monkeypatch):
    monkeypatch.setattr(ct, "_init", lambda: None)
    with pytest.raises(ValueError, match="titel"):
        ct.save("exec.update", "Hello {{titel}}", True, "t")
    with pytest.raises(KeyError):
        ct.save("nope", "x", True, "t")


def test_comms_facts_cover_every_placeholder():
    import inspect

    from mi.agents import comms
    src = inspect.getsource(comms.facts)
    missing = [k for k in ct.VARS if f'"{k}"' not in src]
    assert not missing, missing
