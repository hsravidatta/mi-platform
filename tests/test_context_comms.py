"""Context agent change flagging, and the Comms agent's text shortening."""
import datetime as dt

from mi.agents import comms, context

START = dt.datetime(2026, 12, 6, 10, 0, tzinfo=dt.timezone.utc)


def test_change_that_ended_hours_before_is_flagged():
    c = {"number": "CHG1", "short_description": "Increase parallel tasks", "type": "normal", "end": "2026-12-05 14:00:00"}
    assert context._suspicious(c, START) == "ended 20 h before the incident"


def test_old_normal_change_is_not_flagged_but_emergency_is():
    assert context._suspicious({"type": "normal", "end": "2026-12-01 10:00:00"}, START) is None
    assert context._suspicious({"type": "emergency", "end": "2026-12-01 10:00:00"}, START) == "emergency change"


def test_platform_raised_remediation_change_is_never_a_suspect():
    c = {"type": "emergency", "short_description": "[INC0010000] Cancel billing job", "end": "2026-12-06 09:00:00"}
    assert context._suspicious(c, START) is None


def test_short_cuts_at_sentence_or_word():
    assert comms._short("Host CPU is a symptom. Not the cause.") == "Host CPU is a symptom"
    s = comms._short("word " * 60, 40)
    assert s.endswith("…") and len(s) <= 41 and "  " not in s
