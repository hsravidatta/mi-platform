from mi import landscape
from mi.agents import scribe


def test_scribe_tags_decision_and_impact():
    assert "decision" in scribe.classify("Decision: we cancel ZBILL_MONTHEND now. Finance agreed.")
    assert "customer_impact" in scribe.classify("Customers cannot confirm orders")
    assert "hypothesis" in scribe.classify("Suspect the DLP transport rule")
    assert "question" in scribe.classify("what are we waiting on?")


def test_landscape_catalog_has_40_plus_sap_systems():
    systems = landscape.systems()
    assert sum(1 for s in systems if s["family"].startswith("SAP")) >= 40
    assert len({s["id"] for s in systems}) == len(systems)
    assert {s["monitor"] for s in systems} >= {"lab:sap", "lab:sfdc", "synthetic"}
