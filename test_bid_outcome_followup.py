"""Regression: outcome detection and the status check-in draft.

Detected outcomes are a signal for the owner to confirm, never a silent status
change. Matching must not guess between two bids with the same project name,
and a billing email is not a lost bid.
"""
from __future__ import annotations

import bid_followup
import bid_outcome_detect as bod

HILTON = {
    "id": 18044,
    "name": "Hilton Garden Inn - Town Center",
    "owner": "Steve Hoegger & Associates",
    "reference": "",
    "contact_email": "matt@shoegger.com",
}

VEG_A = {
    "id": 18029,
    "name": "VEG | ER for Pets (Embree) - Virginia Beach, VA",
    "owner": "Embree Construction Group, Inc.",
    "reference": "",
    "contact_email": "wmohr@embreegroup.com",
}

VEG_B = {
    "id": 18030,
    "name": "VEG | ER for Pets (Embree) - Virginia Beach, VA",
    "owner": "Embree Construction Group, Inc.",
    "reference": "",
    "contact_email": "",
}


def test_loss_notice_is_detected():
    found = bod.detect(
        "Re: Deposit request\n\nThis is to notify you that you have not been "
        "awarded this project.\n\nGet Outlook for iOS")
    assert found
    signal, evidence = found
    assert signal == "lost"
    assert "not been awarded" in evidence.lower()


def test_win_notice_is_detected():
    found = bod.detect("Congratulations — your company has been awarded the project.")
    assert found and found[0] == "won"


def test_billing_email_is_not_an_outcome():
    assert bod.detect("$4.80 payment to RentCast was unsuccessful again") is not None
    # The phrase is found, but it must not attach to a bid (see match_bid).
    assert bod.match_bid(
        [HILTON],
        "Billing problem",
        "$4.80 payment to RentCast was unsuccessful again",
        "billing@example.com") is None


def test_hilton_reply_matches_its_bid():
    bid = bod.match_bid(
        [HILTON],
        "Re: Deposit request - HIlton Garden Inn - Town Center (INV-2026-0004)",
        "This is to notify you that you have not been awarded this project",
        "matt@shoegger.com")
    assert bid and bid["id"] == 18044


def test_ambiguous_project_is_not_guessed():
    bid = bod.match_bid(
        [VEG_A, VEG_B],
        "RE: Bid Proposal - VEG | ER for Pets - Virginia Beach, VA",
        "We are still reviewing the proposals.",
        "someone@example.com")
    assert bid is None


def test_contact_address_breaks_the_tie():
    bid = bod.match_bid(
        [VEG_A, VEG_B],
        "RE: Bid Proposal - VEG | ER for Pets - Virginia Beach, VA",
        "We are still reviewing the proposals.",
        "wmohr@embreegroup.com")
    assert bid and bid["id"] == VEG_A["id"]


def test_unrelated_project_does_not_match():
    bid = bod.match_bid(
        [HILTON],
        "RE: Bid Proposal - Some Other Project",
        "You have not been awarded this project",
        "someone@example.com")
    assert bid is None


def test_followup_draft_is_short_and_specific():
    draft = bid_followup.draft(
        {"name": "Hilton Garden Inn - Town Center", "reference": "B-9",
         "contact_name": "Matt Frazier", "contact_email": "matt@shoegger.com"},
        {"name": "BuildStack Construction", "phone": "+17578469275",
         "email": "hello@bizstackperks.com"})
    assert draft["subject"] == "Status update — Hilton Garden Inn - Town Center"
    assert draft["to_email"] == "matt@shoegger.com"
    assert "Hi Matt," in draft["body"]
    assert "ref B-9" in draft["body"]
    assert "awarded" in draft["body"]
    assert "+17578469275" in draft["body"]
