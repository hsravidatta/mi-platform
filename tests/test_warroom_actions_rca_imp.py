"""War-room Action agent intent rules, the RCA fishbone, and impersonation guards (no services needed)."""
import datetime as dt

import pytest

from mi import impersonation
from mi.agents import actions
from mi.api import report_html


@pytest.mark.parametrize("text,kinds", [
    ("Service restarted and ticket can be closed", ["resolve"]),
    ("Users confirm order entry works again", ["resolve"]),
    ("Can someone please restart the enqueue service?", ["action"]),
    ("We rolled back the change, watching for recurrence", ["monitoring"]),
    ("Not resolved yet, still seeing errors", []),
    ("Should we close the incident?", []),
    ("Please send an update to leadership", ["comms"]),
    ("We need a DBA on this", ["invite"]),
    ("Page the network team", ["invite"]),
])
def test_classify(text, kinds):
    assert sorted(x["kind"] for x in actions.classify(text)) == sorted(kinds)


def test_fishbone_svg_renders_all_bones():
    fb = {"effect": "SAP order entry unavailable", "cause": "Month-end job held enqueue locks",
          "bones": {c: ([f"fact about {c}"] if i % 2 else []) for i, c in enumerate(
              ["Change & release", "Technology & capacity", "Process & runbooks", "People & knowledge",
               "Monitoring & detection", "Vendors & external"])}}
    svg = report_html.fishbone_svg(fb)
    assert svg.startswith("<svg") and svg.rstrip().endswith("</svg>")
    for c in fb["bones"]:
        assert c.replace("&", "&amp;") in svg
    assert "none recorded" in svg and "SAP order entry" in svg
    assert "<svg" not in report_html.fishbone_svg(None)


def test_impersonation_expiry():
    now = dt.datetime.now(dt.timezone.utc)
    live = {"impersonator": {"ends_at": (now + dt.timedelta(minutes=5)).isoformat()}}
    gone = {"impersonator": {"ends_at": (now - dt.timedelta(minutes=1)).isoformat()}}
    assert not impersonation.expired(live)
    assert impersonation.expired(gone)
    assert impersonation.expired({"impersonator": {"ends_at": "garbage"}})
    assert not impersonation.expired({})


def test_impersonation_off_by_default(monkeypatch):
    from mi import runtime
    monkeypatch.setattr(runtime, "get", lambda k, *a, **kw: None)
    c = impersonation.cfg()
    assert c["enabled"] is False and c["decisions"] is False and c["consent"] == "consent" and c["minutes"] == 30
    assert impersonation.may_impersonate({"name": "admin", "role": "elt_viewer", "admin": True}) is False


@pytest.mark.parametrize("text", [
    "@mi pls close this incident as it is resolved with manual step",
    "we can close this incident now",
    "issue resolved by restarting the pool",
    "it is fixed now",
    "mark it as resolved please",
])
def test_classify_resolve_phrasings(text):
    out = actions.classify(text)
    assert [x["kind"] for x in out] == ["resolve"]
    assert not out[0]["payload"]["note"].lower().startswith(("@mi", "pls"))


@pytest.mark.parametrize("text", ["still not fixed, do not close this incident", "should we close this incident?"])
def test_classify_resolve_negatives(text):
    assert actions.classify(text) == []


def test_notify_delivery():
    from mi import notify
    u = {"name": "priya.nair", "role": "mim_manager"}
    assert notify.wanted({"type": "notify", "to": ["priya.nair"]}, u)
    assert not notify.wanted({"type": "notify", "to": ["arjun.mehta"]}, u)
    assert not notify.wanted({"type": "notify", "to": ["priya.nair"]}, {**u, "impersonator": {"name": "x"}})
    assert notify.wanted({"kind": "declared"}, u)                       # ordinary events: everyone
