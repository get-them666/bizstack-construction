"""Operator view and one-off cleanup for the bid board.

Read-only by default:

    ./venv/bin/python scripts/bid_cleanup.py

Applies one action at a time, and only when asked:

    ./venv/bin/python scripts/bid_cleanup.py --archive-expired
    ./venv/bin/python scripts/bid_cleanup.py --scan-outcomes

`--archive-expired` archives (never deletes) `new`/`drafting` rows whose due
date is past the grace window. `--scan-outcomes` writes the won/lost signals
detected in existing inbound mail; the cards still ask the owner to confirm.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# Run from the repo root, but make the modules importable when invoked as
# `python scripts/bid_cleanup.py`.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import psycopg
from psycopg.rows import dict_row

import bid_housekeeping
import bid_opportunities
import bid_outcome_detect

COMPANY = "construction"


def _connect():
    url = (os.getenv("DATABASE_URL") or "").strip()
    if not url:
        print("DATABASE_URL is not set", file=sys.stderr)
        raise SystemExit(2)
    return psycopg.connect(url, row_factory=dict_row)


def _outcome_hits(conn) -> list[dict]:
    """Read-only: phrase match + conservative bid match, nothing written."""
    candidates = bid_outcome_detect.candidates(conn, COMPANY)
    hits: list[dict] = []
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, sender, message_body FROM comms_logs "
            "WHERE direction = 'inbound' AND channel = 'email' ORDER BY id DESC")
        messages = cur.fetchall()
    for msg in messages:
        body = msg.get("message_body") or ""
        subject, _, text = body.partition("\n")
        found = bid_outcome_detect.detect(f"{subject}\n{text}")
        if not found:
            continue
        bid = bid_outcome_detect.match_bid(candidates, subject, text,
                                           msg.get("sender") or "")
        if not bid:
            continue
        signal, evidence = found
        hits.append({"comms_log_id": msg["id"], "bid_id": bid["id"],
                     "bid": bid.get("name"), "signal": signal,
                     "evidence": evidence})
    return hits


def preview(conn) -> None:
    expired = bid_opportunities.expired_unsubmitted(conn, COMPANY)
    aging = bid_opportunities.aging_submitted(
        conn, COMPANY, bid_housekeeping.reminder_days())
    hits = _outcome_hits(conn)

    print(f"\nA. unsubmitted past due -> archive ({len(expired)})")
    print(f"{'id':>7}  {'status':<9} {'due':<10} {'source':<8} name")
    for row in expired:
        print(f"{row['id']:>7}  {row['status']:<9} {str(row['due_date']):<10} "
              f"{(row.get('source') or 'manual'):<8} {row['name'][:70]}")

    print(f"\nB. submitted, aging {bid_housekeeping.reminder_days()}+ days "
          f"({len(aging)})")
    print(f"{'id':>7}  {'status':<9} {'due':<10} {'contact':<32} name")
    for row in aging:
        print(f"{row['id']:>7}  {row['status']:<9} {str(row['due_date']):<10} "
              f"{(row.get('contact_email') or '-')[:32]:<32} {row['name'][:55]}")

    print(f"\nC. outcome phrases matched to a submitted bid ({len(hits)})")
    for hit in hits:
        print(f"  comms #{hit['comms_log_id']} -> bid #{hit['bid_id']} "
              f"[{hit['signal']}] {hit['bid'][:50]}")
        print(f"      {hit['evidence'][:150]}")

    print("\nDry run. Nothing was written.")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive-expired", action="store_true")
    parser.add_argument("--scan-outcomes", action="store_true")
    args = parser.parse_args()

    conn = _connect()
    try:
        if args.archive_expired:
            result = bid_opportunities.archive_expired_unsubmitted(
                conn, COMPANY, bid_opportunities.expiry_grace_days())
            print(f"archived {result['archived']} of {result['count']} expired unsubmitted bids")
            return 0
        if args.scan_outcomes:
            result = bid_outcome_detect.backfill(conn, COMPANY)
            print(f"examined {result['examined']} messages, wrote {result['matched']} signals")
            return 0
        preview(conn)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
