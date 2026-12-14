"""Permit leads must be able to carry the same paperwork as a bid.

The portal lists documents from ``bid_documents`` keyed by a bid id, so a lead
with no bid could never show a quote. These tests pin the synthetic-bid bridge,
the three stored slots, and the fact that preparation sends nothing.
"""
import io
from pathlib import Path

import bid_opportunities
import build_bid_documents
import job_documents
import lead_documents
import portal_service
from pypdf import PdfReader


LEAD = {
    "id": 2529,
    "name": "Test Customer",
    "email": "customer@example.com",
    "phone": "+15555550100",
    "address": "123 Main St",
    "project_type": "French doors",
    "description": "Permit-sourced interior work",
    "source": "permit_finder",
}


class _Cursor:
    def __init__(self, conn):
        self.conn = conn
        self.sql = ""
        self._one = None
        self._all = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self.sql = " ".join(sql.split())
        if "app_settings" in self.sql and self.sql.startswith("SELECT"):
            self._one = {"value": self.conn.setting}
        elif "INSERT INTO bid_opportunities" in self.sql:
            self.conn.setting = "999"
            self._one = {"id": 999}
        elif "INSERT INTO app_settings" in self.sql:
            self.conn.setting = "999"
            self._one = None
        elif "FROM bid_documents" in self.sql:
            self._all = self.conn.docs
        elif "FROM bid_opportunities" in self.sql:
            self._one = {"id": 999, "contact_email": "customer@example.com"}
        elif "FROM projects" in self.sql:
            self._one = None
        elif "FROM bid_invoices" in self.sql or "FROM portal_messages" in self.sql:
            self._all = []
        else:
            self._one = None
            self._all = []

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class _Conn:
    def __init__(self, docs=()):
        self.setting = None
        self.docs = list(docs)

    def cursor(self):
        return _Cursor(self)

    def commit(self):
        pass

    def rollback(self):
        pass


def test_ensure_synthetic_bid_uses_the_key_the_portal_reads():
    conn = _Conn()
    bid_id = job_documents.ensure_synthetic_bid(
        conn, 2529, {"name": "Test job", "contact_email": "customer@example.com",
                     "bid_amount": lead_documents.TOTAL})
    assert bid_id == 999
    assert conn.setting == "999"
    assert job_documents._synthetic_bid_id(conn, 2529) == 999


def test_attach_documents_stores_three_slots_without_sending_anything(monkeypatch):
    stored = []

    def _add(conn, bid_id, company, filename, key, **kw):
        stored.append((bid_id, company, filename, key, kw))
        return len(stored)

    monkeypatch.setattr(job_documents, "ensure_synthetic_bid", lambda *a, **k: 999)
    monkeypatch.setattr(job_documents, "generate_sow", lambda *a, **k: b"%sow%")
    monkeypatch.setattr(job_documents, "generate_itemized_pricing", lambda *a, **k: b"%price%")
    monkeypatch.setattr(job_documents, "generate_contract", lambda *a, **k: b"%contract%")
    monkeypatch.setattr(job_documents, "get_owner_signature", lambda *a, **k: None)
    monkeypatch.setattr(job_documents, "create_signing_request",
                        lambda *a, **k: {"token": "tok", "bid_id": 999})
    monkeypatch.setattr(job_documents, "provision_portal_account",
                        lambda *a, **k: {"email": "customer@example.com", "created": True})
    monkeypatch.setattr(lead_documents.photo_store, "save",
                        lambda pdf, name, **kw: {"key": f"bids/999/{name}", "url": f"/media/{name}"})
    monkeypatch.setattr(bid_opportunities, "add_document", _add)

    def _no_send(*a, **k):
        raise AssertionError("document preparation must not send anything")

    monkeypatch.setattr(job_documents, "send_contract_email", _no_send)
    monkeypatch.setattr(job_documents, "send_portal_credentials_email", _no_send)

    result = lead_documents.attach_documents(_Conn(), LEAD)

    assert result["ok"] is True
    assert result["bid_id"] == 999
    assert [d["type"] for d in result["documents"]] == ["sow", "itemized", "contract"]
    assert [d["filename"] for d in result["documents"]] == [
        "01-Scope-of-Work.pdf", "02-Itemized-Quote.pdf", "03-Renovation-Agreement.pdf"]
    assert all(row[0] == 999 and row[1] == "construction" for row in stored)
    assert all(row[4]["document_type"] in ("sow", "itemized", "contract")
               and row[4].get("supersede") is True for row in stored)
    assert lead_documents.QUOTE_B_PRICE == 5140.0
    assert lead_documents.TOTAL == 6740.0
    assert lead_documents.job_for_lead(LEAD)["bid_amount"] == 6740.0


def test_itemized_quote_names_the_job_and_shows_the_combined_price():
    job = lead_documents.job_for_lead(LEAD)
    job["id"] = 999
    pdf = build_bid_documents.build_itemized_pricing(job, lead_documents.COSTS)
    text = "\n".join(
        page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages)

    assert "Hallway, runner and bathroom" not in text
    assert "French doors and partition wall" in text
    assert "$6,740.00" in text


def test_pdf_quote_and_portal_quote_use_the_same_active_hour_pricing():
    import importlib.util

    root = Path(__file__).resolve().parent
    path = root / "docs/quotes/build_vb_french_doors_quote.py"
    spec = importlib.util.spec_from_file_location("vb_quote_under_test", path)
    quote = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(quote)

    assert quote.B_AMOUNT == lead_documents.QUOTE_B_PRICE == 5140
    assert quote.COMBINED_AMOUNT == lead_documents.TOTAL == 6740
    assert quote.QUOTE_A["price"] == "1,650"
    assert quote.QUOTE_B["price"] == "5,140"
    assert "4 to 5 working days" not in quote.QUOTE_B["duration"]
    assert "active hands-on hours" in quote.QUOTE_B["duration"]


def test_portal_lists_the_documents_attached_to_the_lead_bid(monkeypatch):
    docs = [
        {"id": 1, "filename": "01-Scope-of-Work.pdf", "key": "bids/999/01.pdf",
         "url": None, "content_type": "application/pdf", "bytes": 10,
         "document_type": "sow", "uploaded_at": None},
        {"id": 2, "filename": "02-Itemized-Quote.pdf", "key": "bids/999/02.pdf",
         "url": None, "content_type": "application/pdf", "bytes": 10,
         "document_type": "itemized", "uploaded_at": None},
        {"id": 3, "filename": "03-Renovation-Agreement.pdf", "key": "bids/999/03.pdf",
         "url": None, "content_type": "application/pdf", "bytes": 10,
         "document_type": "contract", "uploaded_at": None},
    ]
    monkeypatch.setattr(portal_service.photo_store, "exists", lambda key: True)
    monkeypatch.setattr(portal_service.photo_store, "url_for", lambda key: f"/media/{key}")

    data = portal_service.portal_data(_Conn(docs), 999, 0)

    assert [d["document_type"] for d in data["documents"]] == [
        "sow", "itemized", "contract"]
    assert all(d["href"] for d in data["documents"])
