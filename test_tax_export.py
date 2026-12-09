"""The tax package must be complete and readable without a database."""

import io
import zipfile

import tax_export


ROWS = [
    {"line": "1", "description": "Gross receipts", "amount": 18847.00, "accounts": "4010 Contract Revenue"},
    {"line": "22", "description": "Supplies", "amount": 1250.00, "accounts": "5010 Materials - Direct"},
    {"line": "27a", "description": "Other expenses - bank and merchant fees", "amount": 45.00, "accounts": "6060 Bank and Merchant Fees"},
]

DETAIL = [{
    "entry_date": __import__("datetime").date(2026, 9, 4),
    "entry_no": "JE-2026-000065",
    "source_type": "manual_real_job",
    "memo": "Bid 6713 deposit",
    "account_code": "1010",
    "account_name": "Cash - Business Checking",
    "description": "Deposit",
    "debit_cents": 291000,
    "credit_cents": 0,
}]


def test_schedule_c_mapping_covers_the_chart():
    import ledger
    for code, _name, kind in ledger.CHART:
        if kind in (ledger.REVENUE, ledger.EXPENSE):
            assert code in tax_export.SCHEDULE_C, code


def test_totals_split_income_and_expenses():
    total = tax_export.totals(ROWS)
    assert total["income"] == 18847.00
    assert total["expenses"] == 1295.00
    assert total["net"] == 17552.00


def test_summary_csv_is_clean_and_named():
    text = tax_export.summary_csv(ROWS, 2026)
    assert "TurboTax Schedule C line" in text
    assert "Gross receipts" in text
    assert "18,847.00" in text
    assert "Net profit" in text
    assert "17,552.00" in text


def test_detail_csv_keeps_the_journal_lines():
    text = tax_export.detail_csv(DETAIL, 2026)
    assert "JE-2026-000065" in text
    assert "Cash - Business Checking" in text
    assert "2,910.00" in text


def test_pdf_and_zip_are_real_files():
    pdf = tax_export.package_pdf(ROWS, DETAIL, 2026)
    assert pdf.startswith(b"%PDF")
    assert len(pdf) > 1000

    blob = tax_export.package_zip(ROWS, DETAIL, 2026)
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        names = set(zf.namelist())
        assert {"README.txt", "schedule-c-summary.csv", "ledger-detail.csv", "tax-package.pdf"} <= names
        assert zf.read("tax-package.pdf").startswith(b"%PDF")
        readme = zf.read("README.txt").decode()
        assert "TurboTax" in readme
        assert "2026" in readme
