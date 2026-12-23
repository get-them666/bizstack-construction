"""Zoho Books payment recording: the documented endpoint, modes, contact and bank account.

    python -m pytest test_zoho_books_payments.py -v

The Zoho client is faked, so nothing leaves the machine. A payment posts to
/customerpayments with the invoice it settles. A failed push raises, so the portal
leaves zoho_pushed_at empty instead of reporting a payment Zoho never took.
"""
import pytest

import zoho_books
import zoho_books_sync
import zoho_client

INVOICE = {"zoho_invoice_id": "9001", "invoice_number": "BIZ-1042"}


class _Resp:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body or {}
        self.text = ""

    def json(self):
        return self._body


@pytest.fixture
def books(monkeypatch):
    calls = []
    status = {"post": 201}
    monkeypatch.setattr(zoho_books, "ORG_ID", "ORG-TEST")
    monkeypatch.setattr(zoho_client, "is_configured", lambda: True)
    monkeypatch.setattr(zoho_client, "get_headers", lambda: {"Authorization": "Zoho-oauthtoken test"})
    monkeypatch.delenv("ZOHO_BOOKS_BANK_ACCOUNT_ID", raising=False)

    def fake_request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if method == "GET":
            return _Resp(200, {"invoice": {"invoice_id": "9001", "customer_id": "CUST-TEST"}})
        return _Resp(status["post"], {"code": 0, "payment": {"payment_id": "PAY-TEST"}})

    monkeypatch.setattr(zoho_client, "api_request", fake_request)
    return calls, status


def _posts(calls):
    return [kwargs["json"] for method, _, kwargs in calls if method == "POST"]


def test_card_payment_is_posted_as_a_customer_payment(books):
    calls, _ = books
    zoho_books_sync.record_payment_in_zoho(None, INVOICE, 150.0, "card",
                                           reference="Zoho Payments PAY-TEST")
    method, url, kwargs = [c for c in calls if c[0] == "POST"][0]
    assert url.endswith("/customerpayments")
    assert kwargs["params"] == {"organization_id": "ORG-TEST"}
    assert kwargs["json"]["customer_id"] == "CUST-TEST"
    assert kwargs["json"]["payment_mode"] == "creditcard"
    assert kwargs["json"]["invoices"] == [{"invoice_id": "9001", "amount_applied": 150.0}]
    assert "account_id" not in kwargs["json"]


@pytest.mark.parametrize("method, mode", [
    ("cash", "cash"),
    ("check", "check"),
    ("other", "others"),
    ("venmo", "others"),
    ("ach", "banktransfer"),
    ("zelle", "banktransfer"),
])
def test_site_methods_map_to_zoho_documented_modes(books, method, mode):
    calls, _ = books
    zoho_books_sync.record_payment_in_zoho(None, INVOICE, 10.0, method)
    assert _posts(calls)[0]["payment_mode"] == mode


def test_bank_transfers_deposit_into_the_bank_account(books, monkeypatch):
    calls, _ = books
    monkeypatch.setenv("ZOHO_BOOKS_BANK_ACCOUNT_ID", "BANK-TEST")
    zoho_books_sync.record_payment_in_zoho(None, INVOICE, 75.0, "zelle")
    zoho_books_sync.record_payment_in_zoho(None, INVOICE, 75.0, "ach")
    assert [body["account_id"] for body in _posts(calls)] == ["BANK-TEST", "BANK-TEST"]


def test_card_money_stays_out_of_the_bank_account(books, monkeypatch):
    calls, _ = books
    monkeypatch.setenv("ZOHO_BOOKS_BANK_ACCOUNT_ID", "BANK-TEST")
    zoho_books_sync.record_payment_in_zoho(None, INVOICE, 75.0, "card")
    assert "account_id" not in _posts(calls)[0]


def test_failed_push_raises_so_the_payment_is_not_marked_pushed(books):
    _, status = books
    status["post"] = 400
    with pytest.raises(RuntimeError):
        zoho_books_sync.record_payment_in_zoho(None, INVOICE, 75.0, "check")


def test_an_invoice_without_a_zoho_id_raises(books):
    calls, _ = books
    with pytest.raises(RuntimeError):
        zoho_books_sync.record_payment_in_zoho(None, {"invoice_number": "BIZ-1042"}, 75.0, "cash")
    assert _posts(calls) == []
