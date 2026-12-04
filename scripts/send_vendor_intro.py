"""Send the vendor intro to property managers and set the follow-up date.

    python scripts/send_vendor_intro.py --dry-run
    python scripts/send_vendor_intro.py

Vendors are B2B prospects in `vendor_targets`, never leads. Every address goes
through suppression first; a blocked address is marked and skipped, never sent.
Marketing copy carries the physical address and an opt-out, as required.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

import psycopg

import documents_service
import suppression
import vendor_outreach

SUBJECT = "Vendor for make-readies and turnovers — licensed GC, Hampton Roads"

BODY = """Hi {company} team,

I run BuildStack Construction, a licensed, bonded and insured general contractor in Chesapeake. I'm looking to be added to your vendor list for make-readies, turnovers, punch lists and small repairs.

What that looks like for you: one point of contact, a written scope and fixed price before we start, permits pulled where required, and the unit cleaned and photo-documented at the end. We handle paint, drywall, flooring, doors, fixtures and light plumbing and electrical, so you're not coordinating four trades.

I can send a certificate of insurance and W-9 today, and I'll take your first three work orders at cost so you can judge the work.

BuildStack Construction LLC
(757) 846-9275 · construction.bizstackperks.com
701 Dana Dr, Chesapeake, VA 23321
Reply STOP and I won't contact you again."""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = documents_service.smtp_config_from_env()
    db = psycopg.connect(os.environ["DATABASE_URL"])
    vendor_outreach.ensure_schema(db)
    vendor_outreach.seed(db)
    suppression.ensure_schema(db)

    with db.cursor() as cur:
        cur.execute(
            "SELECT id, company, email FROM vendor_targets "
            "WHERE status = 'new' AND email IS NOT NULL ORDER BY id;")
        rows = cur.fetchall()

    sent = blocked = failed = 0
    for vid, company, email in rows:
        blocked_flag, reason = suppression.is_suppressed(db, email=email)
        if blocked_flag:
            with db.cursor() as cur:
                cur.execute(
                    "UPDATE vendor_targets SET status='blocked', notes=%s WHERE id=%s;",
                    (f"suppressed: {reason}"[:300], vid))
            db.commit()
            blocked += 1
            print(f"blocked  {company} <{email}>  {reason}")
            continue

        body = BODY.format(company=company)
        if args.dry_run:
            print(f"would send  {company} <{email}>  ({len(body)} chars)")
            continue

        ok = asyncio.run(documents_service.send_email(cfg, email, SUBJECT, body))
        with db.cursor() as cur:
            cur.execute(
                "UPDATE vendor_targets SET status=%s, last_contacted_at=NOW(),"
                " next_followup_at = NOW() + INTERVAL '3 days',"
                " notes = COALESCE(notes,'') || %s WHERE id=%s;",
                ("contacted" if ok else "failed",
                 f"\nintro sent {company}" if ok else "\nintro failed", vid))
        db.commit()
        print(f"{'sent' if ok else 'failed'}     {company} <{email}>")
        sent += 1 if ok else 0
        failed += 0 if ok else 1

    db.close()
    print(f"done: sent={sent} blocked={blocked} failed={failed} dry_run={args.dry_run}")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
