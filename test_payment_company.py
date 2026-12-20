"""Stripe payments must land in the books of the brand that owns them."""

import construction_main as cm


def test_metadata_company_wins_over_lead_row():
    assert cm._payment_company({"company": "broom"}, {"company": "construction"}) == "broom"
    assert cm._payment_company({"company": "construction"}, {"company": "broom"}) == "construction"


def test_lead_company_is_the_fallback_for_older_sessions():
    assert cm._payment_company({}, {"company": "broom"}) == "broom"
    assert cm._payment_company(None, {"company": "construction"}) == "construction"


def test_unknown_or_missing_brand_defaults_to_construction():
    assert cm._payment_company({}, None) == "construction"
    assert cm._payment_company({"company": "evil"}, {"company": "other"}) == "construction"
    assert cm._payment_company({"company": "  "}, {}) == "construction"


def test_default_is_configurable_for_other_callers():
    assert cm._payment_company({}, None, default="broom") == "broom"
