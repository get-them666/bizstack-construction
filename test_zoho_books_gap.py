"""Zoho Books gap report: what it flags, what it leaves alone, and that it only reads.

    python -m pytest test_zoho_books_gap.py -v

No database and no network: rows and Zoho responses are faked.
"""
import zoho_books
import zoho_books_gap as zg
import zoho_client


class _Resp:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body or {}

    def json(self):
        return self._body


class _Cursor:
    def __init__(self, results):
        self._results = results
        self._rows = []
        self.description = None

    def execute(self, sql):
        self._rows, columns = self._results.pop(0)
        self.description = [(name,) for name in columns]

    def fetchall(self):
        return self._rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Conn:
    def __init__(self, results):
        self._results = results

    def cursor(self):
        return _Cursor(self._results)


def _inv(**overrides):
    row = {"id": 1, "invoice_number": "BIZ-1042", "amount": 1000,
           "collected": 0, "zoho_invoice_id": "9001"}
    row.update(overrides)
    return row


def _zoho(total, balance):
    return lambda _invoice_id: {"total": total, "balance": balance}


def test_matching_invoice_is_not_a_gap():
    assert zg.invoice_gaps([_inv(collected=1000)], fetch=_zoho(1000, 0)) == []


def test_partial_payment_that_matches_is_not_a_gap():
    assert zg.invoice_gaps([_inv(collected=400)], fetch=_zoho(1000, 600)) == []


def test_money_zoho_never_recorded_is_a_gap():
    [gap] = zg.invoice_gaps([_inv(collected=1000)], fetch=_zoho(1000, 1000))
    assert gap["problem"] == "amounts differ"
    assert gap["site"] == 1000.0 and gap["zoho"] == 0.0


def test_money_on_an_invoice_missing_from_zoho_is_a_gap():
    [gap] = zg.invoice_gaps([_inv(collected=50, zoho_invoice_id=None)], fetch=_zoho(0, 0))
    assert gap["problem"] == "not in Zoho Books"


def test_unpaid_invoice_missing_from_zoho_is_not_a_money_gap():
    assert zg.invoice_gaps([_inv(collected=0, zoho_invoice_id=None)], fetch=_zoho(0, 0)) == []


def test_unreadable_zoho_invoice_is_reported_not_guessed():
    [gap] = zg.invoice_gaps([_inv(collected=10)], fetch=lambda _invoice_id: None)
    assert gap["problem"] == "Zoho invoice could not be read"
    assert gap["zoho"] is None


def test_unpushed_card_payment_is_listed_without_the_payment_id():
    gaps = zg.card_gaps([{"id": 7, "payment_id": "PAY-TEST-ID", "amount_cents": 15000}])
    assert gaps == [{"item": "card payment row 7", "site": 150.0, "zoho": 0.0,
                     "problem": "Zoho Books push never succeeded"}]
    assert "PAY-TEST-ID" not in str(gaps)


def test_tuple_rows_and_dict_rows_both_work():
    conn = _Conn([
        ([(1, "BIZ-1042", 1000, 1000, "9001")],
         ["id", "invoice_number", "amount", "collected", "zoho_invoice_id"]),
        ([(7, "PAY-TEST-ID", 5000)], ["id", "payment_id", "amount_cents"]),
    ])
    gaps = zg.run(conn, fetch=_zoho(1000, 1000))
    assert [g["problem"] for g in gaps] == ["amounts differ", "Zoho Books push never succeeded"]


def test_invoice_without_a_zoho_id_is_flagged_without_calling_zoho():
    rows = [{"id": 3, "invoice_number": "BIZ-1043", "amount": 500, "collected": 500,
             "zoho_invoice_id": None}]
    gaps = zg.invoice_gaps(rows, fetch=lambda _invoice_id: 1 / 0)
    assert gaps[0]["problem"] == "not in Zoho Books"


def test_zoho_reads_are_get_only(monkeypatch):
    calls = []
    monkeypatch.setattr(zoho_books, "ORG_ID", "ORG-TEST")
    monkeypatch.setattr(zoho_client, "is_configured", lambda: True)
    monkeypatch.setattr(zoho_client, "get_headers", lambda: {"Authorization": "Zoho-oauthtoken t"})

    def fake_request(method, url, **kwargs):
        calls.append((method, url))
        return _Resp(200, {"invoice": {"total": 1000, "balance": 0}})

    monkeypatch.setattr(zoho_client, "api_request", fake_request)
    assert zg.invoice_gaps([_inv(collected=1000)]) == []
    assert calls and all(method == "GET" for method, _ in calls)
    assert all(url.endswith("/invoices/9001") for _, url in calls)


def test_queries_only_read_the_database():
    for sql in (zg.INVOICES_SQL, zg.UNPUSHED_CARD_SQL):
        assert sql.lstrip().upper().startswith("SELECT")
        assert not any(word in sql.upper() for word in ("INSERT", "UPDATE", "DELETE"))


def test_main_refuses_to_run_without_a_database(monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert zg.main() == 2
    assert "DATABASE_URL is not set" in capsys.readouterr().out
