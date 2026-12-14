"""Regression: solicitation email -> bid linking.

Three faults showed up together on bid #18424:

* the invitation's notes printed Url-encoded zero-width padding;
* a BidPrime digest was appended to a BuildingConnected invite;
* the parcel owner (NATIONS PARCEL LLC) replaced the GC that sent the invite
  (Loberg Construction).

The common cause was identity. `bid_opportunities` dedupes on
(company, reference, trade); a BuildingConnected invite arrives with neither a
reference nor a trade, so every invite shared the ("","") key and landed on the
same row. The note was then appended to "the newest N bids" rather than the
bids the email actually touched.

No database is used here: the upsert and the mail link are stubbed, and the SQL
the ingest issues is captured.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import bid_notes
import bid_opportunities
import bid_sources
import inbound_email

ROOT = Path(__file__).resolve().parent
TEMPLATE = ROOT / "templates" / "construction" / "bid_detail.html"

INVITE = """Bid Invite: Port of Subs - Virginia Beach, VA Project

Cathi Boldwyn from Loberg Construction has invited you to bid on

Port of Subs - Virginia Beach Project

View the RFP for Concrete Cut & Patch »

Project Details

Location: 4288 Holland Road, Virginia Beach, VA 23452, United States of America
"""


class _Cursor:
    def __init__(self, log):
        self.log = log
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.log.append((sql, params))

    def fetchone(self):
        return None

    def fetchall(self):
        return []


class _Conn:
    def __init__(self):
        self.log = []

    def cursor(self):
        return _Cursor(self.log)

    def commit(self):
        pass


def _stub_upsert(monkeypatch, ids):
    def fake(conn, rows, company):
        fake.rows = rows
        return {"created": len(rows), "updated": 0, "ids": list(ids),
                "errors": [], "loaded": len(rows)}
    monkeypatch.setattr(bid_opportunities, "upsert_pulled", fake)
    monkeypatch.setattr(bid_opportunities, "remember_source_email",
                        lambda *a, **k: True)
    return fake


def test_note_is_appended_to_the_bids_the_email_touched(monkeypatch):
    """It used to target ORDER BY id DESC LIMIT created, i.e. unrelated bids."""
    upsert = _stub_upsert(monkeypatch, [9001])
    conn = _Conn()

    inbound_email.ingest_bid_email(
        conn, "team@buildingconnected.com",
        "Bid Invite: Port of Subs - Virginia Beach, VA Project",
        INVITE, source={"message_id": "m-1"})

    assert upsert.rows, "the invite should produce a row"
    sql, params = conn.log[-1]
    assert "id = ANY(%s)" in sql
    assert "ORDER BY id DESC" not in sql
    assert params[2] == [9001]


def test_note_is_not_appended_twice(monkeypatch):
    """The same message polled again must not grow the notes column."""
    _stub_upsert(monkeypatch, [9001])
    conn = _Conn()

    inbound_email.ingest_bid_email(
        conn, "team@buildingconnected.com", "Bid Invite: X", INVITE,
        source={"message_id": "m-1"})

    sql, params = conn.log[-1]
    assert "strpos" in sql
    assert params[3]  # the marker used for the duplicate check


def test_invite_without_a_reference_gets_its_own_stable_key(monkeypatch):
    upsert = _stub_upsert(monkeypatch, [9001])
    conn = _Conn()

    inbound_email.ingest_bid_email(
        conn, "team@buildingconnected.com",
        "Bid Invite: Port of Subs - Virginia Beach, VA Project",
        INVITE, source={"message_id": "m-1"})

    row = upsert.rows[0]
    assert row["reference"].startswith("email:buildingconnected.com:")
    assert len(row["reference"]) <= 120

    first = inbound_email._email_reference(row["name"], "buildingconnected.com")
    again = inbound_email._email_reference(row["name"], "buildingconnected.com")
    assert first == again, "the same project must keep updating one row"

    other_project = inbound_email._email_reference(
        "Bid Invite: Chase Bank - First Colonial", "buildingconnected.com")
    assert other_project != first

    other_sender = inbound_email._email_reference(row["name"], "bidprime.com")
    assert other_sender != first, "a digest must never match an invite"


def test_inviting_gc_is_read_from_the_invitation_prose():
    rows, _ = bid_sources.parse_pasted(INVITE)
    assert rows and rows[0]["owner"] == "Loberg Construction"


def test_encoded_zero_width_padding_never_renders():
    junk = "1 new matched bid " + (
        "%E2%80%8C%E2%80%8B%E2%80%8D%E2%80%8E%E2%80%8F%EF%BB%BF" * 40)
    rendered = bid_notes.format_notes(junk)
    assert "%E2%80%8C" not in rendered
    assert "\u200c" not in rendered and "\u200b" not in rendered
    assert "1 new matched bid" in rendered
    assert bid_notes.sanitize(junk) == "1 new matched bid"


def test_owner_lookup_records_the_parcel_without_replacing_the_gc(monkeypatch):
    import construction_main as cm

    monkeypatch.setattr(cm, "require_admin",
                        lambda request: ("admin", "owner@example.com"))
    conn = _Conn()

    asyncio.run(cm.api_bid_owner_save(
        18424, object(), contact_name="NATIONS PARCEL LLC", db=conn))

    sql, params = conn.log[-1]
    assert "owner_of_record" in sql
    assert "owner = CASE" in sql
    assert params[0] == "NATIONS PARCEL LLC"


def test_source_detection_ignores_aggregator_digests(monkeypatch):
    """A BidPrime alert must never become a BuildingConnected bid's source."""
    import bid_attachments as ba
    import zoho_mail

    monkeypatch.setattr(bid_opportunities, "get_bid", lambda *a: {
        "id": 1, "name": "Port of Subs", "contact_email": "",
        "reference": "P-18424"})
    monkeypatch.setattr(zoho_mail, "account", lambda: ("ACC", "me@example.com"))
    monkeypatch.setattr(zoho_mail, "list_recent", lambda **k: [{
        "id": "M1", "account_id": "ACC", "folder_id": "F",
        "from": "no-reply@bidprime.com",
        "subject": "Bid Alert: Port of Subs P-18424", "received_ms": 1,
        "summary": "",
    }])

    assert ba._detect_source(None, 1, "construction") == 0


def test_source_detection_needs_more_than_a_shared_name(monkeypatch):
    """One common word in a subject is not enough to claim an email."""
    import bid_attachments as ba
    import zoho_mail

    monkeypatch.setattr(bid_opportunities, "get_bid", lambda *a: {
        "id": 1, "name": "Port of Subs", "contact_email": "", "reference": ""})
    monkeypatch.setattr(zoho_mail, "account", lambda: ("ACC", "me@example.com"))
    monkeypatch.setattr(zoho_mail, "list_recent", lambda **k: [{
        "id": "M1", "account_id": "ACC", "folder_id": "F",
        "from": "someone@example.com", "subject": "Port of Subs photos",
        "received_ms": 1, "summary": "",
    }])

    assert ba._detect_source(None, 1, "construction") == 0


def test_bid_card_uses_svg_not_variation_selector_emoji():
    """%EF%B8%8F is the URL encoding of U+FE0F, the emoji variation selector."""
    source = TEMPLATE.read_text(encoding="utf-8")
    assert "\u270d\ufe0f" not in source, "Contract icon still carries U+FE0F"
    assert "\u2709\ufe0f" not in source, "PNC icon still carries U+FE0F"
    assert "Send documents to PNC" in source
    assert "<svg" in source
