from mi.agents import scribe


def test_scribe_tags_decision_and_impact():
    assert "decision" in scribe.classify("Decision: we cancel ZBILL_MONTHEND now. Finance agreed.")
    assert "customer_impact" in scribe.classify("Customers cannot confirm orders")
    assert "hypothesis" in scribe.classify("Suspect the DLP transport rule")
    assert "question" in scribe.classify("what are we waiting on?")
