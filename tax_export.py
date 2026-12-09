"""Tax-year export for the construction books.

The owner asked for a way to send the books to TurboTax. TurboTax does not
accept a raw general ledger, so this module does the honest version of that:

* a Schedule C summary laid out in the order TurboTax asks for the numbers,
* every ledger line for the year, for a preparer or a spreadsheet,
* a printable PDF that can be uploaded to TurboTax Full Service, and
* a ZIP that holds all three plus plain-English instructions.

The totals come from ``ledger.income_statement`` -- the same double-entry
figures the Books page reports -- so the tax package cannot invent a number.
"""
from __future__ import annotations

import csv
import io
import zipfile
from datetime import date

from fpdf import FPDF

import ledger

COMPANY = "BuildStack Construction LLC"
ADDRESS = "701 Dana Dr, Chesapeake, VA 23321"

# Schedule C (Form 1040) line for each account in the construction chart.
# Several accounts can share a line (27a), so the summary groups by line while
# the detail CSV keeps the account breakdown.
SCHEDULE_C = {
    "4010": ("1", "Gross receipts"),
    "4020": ("1", "Gross receipts"),
    "4030": ("6", "Other income"),
    "4090": ("1", "Gross receipts"),
    "5010": ("22", "Supplies"),
    "5020": ("26", "Wages"),
    "5030": ("11", "Contract labor"),
    "5040": ("27a", "Other expenses - equipment"),
    "5050": ("27a", "Other expenses - permits and fees"),
    "6010": ("18", "Office expense"),
    "6020": ("9", "Car and truck expenses"),
    "6030": ("15", "Insurance"),
    "6040": ("20b", "Rent or lease - other business property"),
    "6050": ("8", "Advertising"),
    "6060": ("27a", "Other expenses - bank and merchant fees"),
    "6070": ("13", "Depreciation"),
}

LINE_ORDER = ["1", "6", "8", "9", "11", "13", "15", "18", "20b", "22", "26", "27a"]


def _money(value: float) -> str:
    return f"{value:,.2f}"


def _csv_safe(value) -> str:
    """Keep a description from becoming a formula in Excel/Sheets."""
    text = "" if value is None else str(value)
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def _year_bounds(year: int) -> tuple[date, date]:
    return date(int(year), 1, 1), date(int(year), 12, 31)


def summary_rows(conn, year: int, company: str = "construction") -> list[dict]:
    """Schedule C lines with the year's totals, grouped the way TurboTax asks."""
    start, end = _year_bounds(year)
    statement = ledger.income_statement(conn, start=start, end=end, company=company)
    grouped: dict[str, dict] = {}

    for item in statement["revenue"] + statement["expense"]:
        if abs(item["amount"]) < 0.005:
            continue
        line, label = SCHEDULE_C.get(item["code"], ("27a", item["name"]))
        row = grouped.setdefault(line, {"line": line, "description": label,
                                        "amount": 0.0, "accounts": []})
        row["amount"] = round(row["amount"] + item["amount"], 2)
        row["accounts"].append(f"{item['code']} {item['name']}")

    rows = []
    for line in LINE_ORDER:
        row = grouped.get(line)
        if row:
            row["accounts"] = "; ".join(row["accounts"])
            rows.append(row)
    # Any account outside the chart's normal lines still has to appear on the
    # return rather than silently vanish from the package.
    for line, row in grouped.items():
        if line not in LINE_ORDER:
            row["accounts"] = "; ".join(row["accounts"])
            rows.append(row)
    return rows


def totals(rows: list[dict]) -> dict:
    income = round(sum(r["amount"] for r in rows if r["line"] in ("1", "6")), 2)
    expenses = round(sum(r["amount"] for r in rows if r["line"] not in ("1", "6")), 2)
    return {"income": income, "expenses": expenses, "net": round(income - expenses, 2)}


def detail_rows(conn, year: int, company: str = "construction") -> list[dict]:
    """Every posted ledger line in the tax year, newest last."""
    start, end = _year_bounds(year)
    with conn.cursor() as cur:
        cur.execute("""
            SELECT e.entry_date, e.entry_no, e.source_type, e.memo,
                   l.account_code, a.name AS account_name, l.description,
                   l.debit_cents, l.credit_cents
            FROM ledger_lines l
            JOIN ledger_entries e ON e.id = l.entry_id
            JOIN ledger_accounts a ON a.code = l.account_code AND a.company = e.company
            WHERE e.company = %s AND e.entry_date >= %s AND e.entry_date <= %s
            ORDER BY e.entry_date, e.id, l.id
        """, (company, start, end))
        return cur.fetchall()


def summary_csv(rows: list[dict], year: int) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["TurboTax Schedule C line", "Description", "Amount", "Accounts included"])
    for row in rows:
        writer.writerow([_csv_safe(row["line"]), _csv_safe(row["description"]),
                         _money(row["amount"]), _csv_safe(row.get("accounts", ""))])
    total = totals(rows)
    writer.writerow([])
    writer.writerow(["", "Total income", _money(total["income"]), ""])
    writer.writerow(["", "Total expenses", _money(total["expenses"]), ""])
    writer.writerow(["", "Net profit", _money(total["net"]), ""])
    writer.writerow([])
    writer.writerow([f"Tax year {year}"])
    return out.getvalue()


def detail_csv(rows: list[dict], year: int) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Date", "Entry", "Source", "Memo", "Account code",
                     "Account", "Line description", "Debit", "Credit", "Amount",
                     "Schedule C line"])
    for row in rows:
        amount = (int(row["debit_cents"] or 0) - int(row["credit_cents"] or 0)) / 100.0
        mapped = SCHEDULE_C.get(row["account_code"])
        line = mapped[0] if mapped else ""
        writer.writerow([
            _csv_safe(row["entry_date"]), _csv_safe(row["entry_no"]),
            _csv_safe(row["source_type"] or ""), _csv_safe(row["memo"] or ""),
            _csv_safe(row["account_code"]), _csv_safe(row["account_name"]),
            _csv_safe(row["description"] or ""),
            _money(int(row["debit_cents"] or 0) / 100.0),
            _money(int(row["credit_cents"] or 0) / 100.0),
            _money(amount), line,
        ])
    writer.writerow([])
    writer.writerow([f"Tax year {year}"])
    return out.getvalue()


def _txt(value) -> str:
    """FPDF's core fonts are latin-1; do not let a curly quote kill the PDF."""
    return str(value or "").encode("latin-1", "replace").decode("latin-1")


def package_pdf(rows: list[dict], detail: list[dict], year: int) -> bytes:
    total = totals(rows)
    pdf = FPDF(format="Letter")
    pdf.set_title(f"Tax package {year}")
    pdf.set_author(COMPANY)
    pdf.set_margins(14, 14, 14)
    pdf.set_auto_page_break(True, 14)
    pdf.add_page()

    pdf.set_font("Helvetica", "B", 15)
    pdf.cell(0, 8, _txt(COMPANY), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 8)
    pdf.cell(0, 4, _txt(ADDRESS), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "B", 13)
    pdf.ln(4)
    pdf.cell(0, 7, _txt(f"{year} Tax Package - Schedule C Summary"),
             new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 8)
    pdf.cell(0, 4, _txt(f"Prepared from the general ledger on {date.today().isoformat()}"),
             new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)

    pdf.set_font("Helvetica", "B", 9)
    pdf.set_fill_color(238, 242, 255)
    pdf.cell(24, 6, "Line", border=1, fill=True)
    pdf.cell(130, 6, "Description", border=1, fill=True)
    pdf.cell(32, 6, "Amount", border=1, fill=True, align="R",
             new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 9)
    for row in rows:
        pdf.cell(24, 6, _txt(row["line"]), border=1)
        pdf.cell(130, 6, _txt(row["description"]), border=1)
        pdf.cell(32, 6, _txt(_money(row["amount"])), border=1, align="R",
                 new_x="LMARGIN", new_y="NEXT")
    if not rows:
        pdf.cell(186, 6, "No posted income or expenses in this year.", border=1,
                 new_x="LMARGIN", new_y="NEXT")

    pdf.ln(3)
    pdf.set_font("Helvetica", "B", 10)
    for label, value in (("Total income", total["income"]),
                         ("Total expenses", total["expenses"]),
                         ("Net profit", total["net"])):
        pdf.cell(154, 6, _txt(label), align="R")
        pdf.cell(32, 6, _txt(_money(value)), align="R", new_x="LMARGIN", new_y="NEXT")

    pdf.ln(4)
    pdf.set_font("Helvetica", "", 8)
    pdf.multi_cell(186, 4, _txt(
        "Use the line totals above in TurboTax's Business Income & Expenses "
        "(Schedule C) interview. The full detail is in ledger-detail.csv. "
        "This package is not a filed tax return."))

    pdf.add_page()
    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(0, 7, _txt(f"{year} Ledger Detail"), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 7)
    widths = (16, 26, 16, 16, 48, 50)
    headers = ("Date", "Entry", "Account", "Source", "Line description", "Memo")
    pdf.set_font("Helvetica", "B", 7)
    pdf.set_fill_color(238, 242, 255)
    for width, label in zip(widths, headers):
        pdf.cell(width, 5, _txt(label), border=1, fill=True)
    pdf.cell(15, 5, "Amount", border=1, fill=True, align="R",
             new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 6.5)
    for row in detail:
        amount = (int(row["debit_cents"] or 0) - int(row["credit_cents"] or 0)) / 100.0
        values = (
            row["entry_date"].isoformat() if hasattr(row["entry_date"], "isoformat") else row["entry_date"],
            row["entry_no"], row["account_code"], row["source_type"] or "",
            (row["description"] or row["memo"] or "")[:42],
            (row["memo"] or "")[:42],
        )
        for width, value in zip(widths, values):
            pdf.cell(width, 5, _txt(value)[:48], border=1)
        pdf.cell(15, 5, _txt(_money(amount)), border=1, align="R",
                 new_x="LMARGIN", new_y="NEXT")
    if not detail:
        pdf.cell(193, 5, "No posted ledger lines in this year.", border=1,
                 new_x="LMARGIN", new_y="NEXT")

    return bytes(pdf.output())


def readme_text(year: int) -> str:
    return f"""{COMPANY}
{ADDRESS}

{year} tax package
Prepared from the Books page on {date.today().isoformat()}.

Files in this package
---------------------
schedule-c-summary.csv
    One row per Schedule C line, in the order TurboTax asks for the numbers.
    The "Accounts included" column shows which book accounts made up the total.

ledger-detail.csv
    Every posted journal line in {year}. Give this to a preparer if they want
    the underlying transactions.

tax-package.pdf
    A printable copy of the summary and detail. Upload this to TurboTax Full
    Service with your other tax documents, or hand it to your tax preparer.

How to use it with TurboTax
---------------------------
1. Open your return and go to Business Income & Expenses (Schedule C).
2. Enter the totals from schedule-c-summary.csv. The line column matches the
   Schedule C line numbers in TurboTax.
3. If you use TurboTax Full Service, upload tax-package.pdf instead of typing
   the totals. A tax expert can read the summary and detail from the PDF.

TurboTax does not import a raw general-ledger file. This package gives it the
same figures in the form TurboTax's Schedule C interview expects, without
typing them from a separate spreadsheet.
"""


def package_zip(rows: list[dict], detail: list[dict], year: int) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("README.txt", readme_text(year))
        zf.writestr("schedule-c-summary.csv", summary_csv(rows, year))
        zf.writestr("ledger-detail.csv", detail_csv(detail, year))
        zf.writestr("tax-package.pdf", package_pdf(rows, detail, year))
    return buf.getvalue()
