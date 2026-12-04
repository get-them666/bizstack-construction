"""Vendor targets must stay out of the customer lead pipeline.

    ./venv/bin/python -m pytest test_vendor_outreach.py -v

Property managers are B2B prospects. The risk this pins is subtle: seeding them
into `leads` (or a customer sequence) would email vendors as if they were
customers. They live in `vendor_targets`, keyed by website so re-seeding cannot
duplicate a company.
"""

from __future__ import annotations

from pathlib import Path

import vendor_outreach

ROOT = Path(__file__).resolve().parent


def test_target_list_is_the_nine() -> None:
    assert len(vendor_outreach.TARGETS) == 9
    assert all(len(row) == 4 for row in vendor_outreach.TARGETS)


def test_seed_is_idempotent_on_website() -> None:
    src = (ROOT / "vendor_outreach.py").read_text(encoding="utf-8")
    assert "ON CONFLICT (website) DO NOTHING" in src
    assert "CREATE TABLE IF NOT EXISTS vendor_targets" in src


def test_vendor_table_is_separate_from_leads() -> None:
    src = (ROOT / "vendor_outreach.py").read_text(encoding="utf-8")
    assert "INSERT INTO leads" not in src
    assert "vendor_targets" in src


def test_page_route_exists() -> None:
    src = (ROOT / "construction_main.py").read_text(encoding="utf-8")
    assert '@app.get("/vendors"' in src
    assert "vendor_outreach.seed(db)" in src


def test_no_broom_number_in_vendor_assets() -> None:
    for name in ("vendor_outreach.py", "templates/construction/vendors.html"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "908-7121" not in text and "9087121" not in text
