"""Vendor intro email must be compliant and suppression-gated.

    ./venv/bin/python -m pytest test_vendor_intro_email.py -v
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCRIPT = (ROOT / "scripts" / "send_vendor_intro.py").read_text(encoding="utf-8")


def test_copy_carries_address_and_opt_out() -> None:
    assert "701 Dana Dr, Chesapeake, VA 23321" in SCRIPT
    assert "Reply STOP" in SCRIPT


def test_copy_uses_the_construction_number_only() -> None:
    assert "(757) 846-9275" in SCRIPT
    assert "908-7121" not in SCRIPT and "9087121" not in SCRIPT


def test_suppression_runs_before_send() -> None:
    assert SCRIPT.index("is_suppressed") < SCRIPT.index("send_email(")
