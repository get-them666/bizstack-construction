"""Read-only check: money on the site that Zoho Books does not show.

Compares each construction invoice with its Zoho Books invoice, and lists card
payments whose Zoho push never succeeded. It reads the database and sends GET
requests to Zoho Books; it writes to neither. Output carries invoice numbers,
row ids and amounts only, never customer names, emails or addresses.
"""
from __future__ import annotations

import os
from typing import Callable, Dict, List, Optional

import zoho_books

TOLERANCE = 0.005

INVOICES_SQL = (
    "SELECT id, invoice_number, amount, collected, zoho_invoice_id "
    "FROM bid_invoices WHERE company = 'construction' ORDER BY id;"
)
UNPUSHED_CARD_SQL = (
    "SELECT id, payment_id, amount_cents FROM portal_payments "
    "WHERE zoho_pushed_at IS NULL ORDER BY id;"
)


def _as_dicts(cur) -> List[Dict]:
    """Rows as dicts, whether the connection returns tuples or dict rows."""
    names = [col[0] for col in cur.description or []]
    return [dict(row) if isinstance(row, dict) else dict(zip(names, row))
            for row in cur.fetchall()]


def zoho_paid(zoho_invoice: Dict) -> Optional[float]:
    """The amount Zoho Books shows as paid, or None when it cannot be read."""
    try:
        return round(float(zoho_invoice["total"]) - float(zoho_invoice["balance"]), 2)
    except (KeyError, TypeError, ValueError):
        return None


def invoice_gaps(invoices: List[Dict],
                 fetch: Optional[Callable[[str], Optional[Dict]]] = None) -> List[Dict]:
    fetch = fetch or zoho_books.get_invoice
    gaps = []
    for inv in invoices:
        site = round(float(inv.get("collected") or 0), 2)
        label = inv.get("invoice_number") or f"invoice row {inv.get('id')}"
        if not inv.get("zoho_invoice_id"):
            if site > TOLERANCE:
                gaps.append({"item": label, "site": site, "zoho": 0.0,
                             "problem": "not in Zoho Books"})
            continue
        paid = zoho_paid(fetch(str(inv["zoho_invoice_id"])) or {})
        if paid is None:
            gaps.append({"item": label, "site": site, "zoho": None,
                         "problem": "Zoho invoice could not be read"})
        elif abs(paid - site) > TOLERANCE:
            gaps.append({"item": label, "site": site, "zoho": paid,
                         "problem": "amounts differ"})
    return gaps


def card_gaps(unpushed: List[Dict]) -> List[Dict]:
    return [{"item": f"card payment row {row['id']}",
             "site": round((row.get("amount_cents") or 0) / 100, 2),
             "zoho": 0.0, "problem": "Zoho Books push never succeeded"}
            for row in unpushed]


def run(conn, fetch: Optional[Callable[[str], Optional[Dict]]] = None) -> List[Dict]:
    with conn.cursor() as cur:
        cur.execute(INVOICES_SQL)
        invoices = _as_dicts(cur)
        cur.execute(UNPUSHED_CARD_SQL)
        unpushed = _as_dicts(cur)
    return invoice_gaps(invoices, fetch) + card_gaps(unpushed)


def main() -> int:
    import psycopg

    url = os.environ.get("DATABASE_URL", "")
    if not url:
        print("DATABASE_URL is not set.")
        return 2
    with psycopg.connect(url) as conn:
        gaps = run(conn)
    print(f"Zoho Books gap report: {len(gaps)} item(s) to look at.")
    for gap in gaps:
        zoho = "n/a" if gap["zoho"] is None else f"{gap['zoho']:.2f}"
        print(f"  {gap['item']}: site {gap['site']:.2f}, Zoho {zoho}, {gap['problem']}")
    return 1 if gaps else 0
