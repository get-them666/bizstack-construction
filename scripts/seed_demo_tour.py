"""Seed the Construction demo database used by the product tour.

Deliberately refuses to run against anything whose database name does not
contain "demo", and requires DEMO_TOUR_SEED=1. Every value is a placeholder
(Test Customer, owner@example.com, 123 Main St) — no real customer data.

    DATABASE_URL=postgresql://.../bz_demo_tour DEMO_TOUR_SEED=1 \
        ./venv/bin/python scripts/seed_demo_tour.py
"""
from __future__ import annotations

import hashlib
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import psycopg
from psycopg.rows import dict_row

import portal_service

COMPANY = "construction"
TODAY = date.today()


def _pin_hash(pin: str) -> str:
    secret = (os.getenv("SESSION_COOKIE_SECRET") or os.getenv("APP_SECRET")
              or os.getenv("SECRET_KEY") or "dev-insecure-secret")
    return hashlib.sha256(f"{pin}|{secret}".encode()).hexdigest()


def _bid(cur, **kw) -> int:
    cols = ["name", "owner", "contact_name", "contact_email", "contact_phone",
            "reference", "role", "trade", "location", "due_date", "bid_amount",
            "status", "notes", "company", "kind", "source", "first_seen_at",
            "last_seen_at", "won_date", "lost_date", "lost_reason",
            "contract_value", "archived_at", "archive_reason"]
    vals = {c: kw.get(c) for c in cols}
    vals["company"] = COMPANY
    vals["kind"] = "solicitation"
    vals["role"] = kw.get("role") or "sub"
    vals["source"] = kw.get("source") or "pull"
    vals["first_seen_at"] = datetime.now(timezone.utc)
    vals["last_seen_at"] = datetime.now(timezone.utc)
    cur.execute(
        f"INSERT INTO bid_opportunities ({','.join(cols)}) "
        f"VALUES ({','.join(['%s'] * len(cols))}) RETURNING id",
        [vals[c] for c in cols])
    return cur.fetchone()["id"]


def seed(conn) -> dict:
    with conn.cursor() as cur:
        cur.execute("""
            TRUNCATE portal_messages, portal_project_access, portal_clients,
                     bid_invoices, project_assignments, timesheets, projects,
                     crew, bid_costs, bid_opportunities, leads
            RESTART IDENTITY CASCADE
        """)

        # --- bids across the pipeline -------------------------------------
        shortlist = _bid(
            cur, name="Harborview Kitchen & Bath Renovation",
            owner="Demo GC Construction", contact_name="Jordan Lee",
            contact_email="gc@example.com", contact_phone="+15555550100",
            reference="DEMO-1001", trade="Interior Remodel",
            location="123 Main St, Virginia Beach, VA 23451",
            due_date=TODAY + timedelta(days=5), bid_amount=48500,
            status="shortlist",
            notes="Two walkthroughs completed. Waiting on the GC's final scope "
                  "confirmation before sending the package.")
        _bid(
            cur, name="Seabreeze Office Fit-Out",
            owner="Coastal Builders", contact_name="Morgan Reed",
            contact_email="estimating@example.com", reference="DEMO-1002",
            trade="Commercial Fit-Out",
            location="456 Ocean Ave, Norfolk, VA 23510",
            due_date=TODAY - timedelta(days=9), bid_amount=126400,
            status="sent",
            notes="Package sent. GC said the award decision is due this week.")
        _bid(
            cur, name="Riverside Deck Replacement",
            owner="Example Homes", reference="DEMO-1003", trade="Decks",
            location="789 River Rd, Chesapeake, VA 23320",
            due_date=TODAY - timedelta(days=3), status="new",
            notes="Invite received. No site visit booked yet.")
        _bid(
            cur, name="Oak Street Bath Remodel",
            owner="Example Homes", reference="DEMO-1004", trade="Bathroom",
            location="22 Oak St, Portsmouth, VA 23704",
            due_date=TODAY + timedelta(days=2), status="drafting",
            notes="Measuring on Thursday; pricing the tile and glass package.")
        won = _bid(
            cur, name="Foundry Loft Conversion",
            owner="Demo GC Construction", contact_name="Jordan Lee",
            contact_email="gc@example.com", reference="DEMO-1005",
            trade="Renovation", location="9 Foundry Ln, Virginia Beach, VA 23451",
            due_date=TODAY - timedelta(days=30), bid_amount=210000,
            status="won", won_date=TODAY - timedelta(days=14),
            contract_value=210000,
            notes="Awarded. Deposit invoiced; crew mobilised this week.")
        _bid(
            cur, name="Pinewood Garage Addition",
            owner="Example Homes", reference="DEMO-1006", trade="Addition",
            location="5 Pinewood Dr, Suffolk, VA 23434",
            due_date=TODAY - timedelta(days=40), bid_amount=88000,
            status="lost", lost_date=TODAY - timedelta(days=25),
            lost_reason="Awarded to another contractor.",
            notes="Lost on price; keep for the next garage enquiry.")
        _bid(
            cur, name="Cedar Point Roof Replacement",
            owner="Coastal Builders", reference="DEMO-1007", trade="Roofing",
            location="31 Cedar Point, Hampton, VA 23664",
            due_date=TODAY + timedelta(days=20), status="new",
            notes="Awaiting drawings from the GC.")

        # --- takeoff lines on the shortlist bid ---------------------------
        lines = [
            ("labor", "Carpentry labour", 120, "hr", 55, 6600),
            ("material", "Drywall and finishes", 40, "sheet", 18, 720),
            ("sub", "Electrical rough-in", 1, "allowance", 8500, 8500),
            ("equipment", "Dumpster and lift", 1, "allowance", 1200, 1200),
        ]
        for category, desc, qty, unit, unit_cost, estimated in lines:
            cur.execute("""
                INSERT INTO bid_costs
                    (bid_id, category, description, qty, unit, unit_cost, estimated, company)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """, (shortlist, category, desc, qty, unit, unit_cost, estimated, COMPANY))

        # --- won bid becomes the live project ----------------------------
        cur.execute("""
            INSERT INTO projects (name, address, summary, start_date, status, company, bid_id)
            VALUES (%s, %s, %s, %s, 'active', %s, %s) RETURNING id
        """, ("Foundry Loft Conversion",
              "9 Foundry Ln, Virginia Beach, VA 23451",
              "Convert the second floor into two rental lofts.",
              TODAY - timedelta(days=10), COMPANY, won))
        project = cur.fetchone()["id"]

        # --- crew ---------------------------------------------------------
        cur.execute("""
            INSERT INTO crew (name, phone, email, role, pay_type, pay_rate, pin_hash)
            VALUES (%s, %s, %s, 'crew', 'hourly', %s, %s) RETURNING id
        """, ("Alex Rivera", "+15555550101", "crew@example.com", 55,
              _pin_hash("2468")))
        crew_alex = cur.fetchone()["id"]
        cur.execute("""
            INSERT INTO crew (name, phone, email, role, pay_type, pay_rate, pin_hash)
            VALUES (%s, %s, %s, 'foreman', 'hourly', %s, %s) RETURNING id
        """, ("Sam Carter", "+15555550102", "foreman@example.com", 65,
              _pin_hash("1357")))
        crew_sam = cur.fetchone()["id"]

        for crew_id in (crew_alex, crew_sam):
            cur.execute("INSERT INTO project_assignments (project_id, crew_id) "
                        "VALUES (%s, %s)", (project, crew_id))
        for days_ago, hours in ((3, 8), (2, 7.5), (1, 8)):
            for crew_id in (crew_alex, crew_sam):
                cur.execute("""
                    INSERT INTO timesheets
                        (crew_id, project_id, work_date, start_time, end_time,
                         hours, work_type, source, status, notes)
                    VALUES (%s, %s, %s, '07:00', '15:30', %s, 'regular',
                            'manual', 'approved', 'Demo hours')
                """, (crew_id, project, TODAY - timedelta(days=days_ago), hours))

        # --- leads ---------------------------------------------------------
        lead_rows = [
            ("Test Customer", "+15555550100", "customer@example.com",
             "Kitchen Remodel", "123 Main St, Virginia Beach, VA 23451",
             "$25,000–$50,000", "Next 3 months", "new",
             "Full kitchen refresh, cabinets and counters."),
            ("Sample Homeowner", "+15555550103", "homeowner@example.com",
             "Bathroom Remodel", "44 Sample Ave, Norfolk, VA 23510",
             "$15,000–$25,000", "Within 30 days", "contacted",
             "Two bathrooms, one hall bath."),
            ("Demo Property LLC", "+15555550104", "property@example.com",
             "Rental Make-Ready", "88 Demo St, Chesapeake, VA 23320",
             "$5,000–$10,000", "ASAP", "quoted",
             "Turnover clean and paint between tenants."),
        ]
        for (name, phone, email, ptype, addr, budget, timeline, status, desc) in lead_rows:
            cur.execute("""
                INSERT INTO leads (name, phone, email, project_type, address,
                                   budget, timeline, description, source,
                                   company, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'website', %s, %s)
            """, (name, phone, email, ptype, addr, budget, timeline, desc,
                  COMPANY, status))

        # --- invoices on the won bid --------------------------------------
        invoices = [
            ("DEMO-INV-001", "deposit", 63000, 63000, "paid",
             TODAY - timedelta(days=12), "Deposit — 30%"),
            ("DEMO-INV-002", "progress", 84000, 0, "sent",
             TODAY - timedelta(days=2), "Progress billing — rough-in complete"),
            ("DEMO-INV-003", "final", 63000, 0, "draft",
             TODAY + timedelta(days=20), "Final — on acceptance"),
        ]
        for number, kind, amount, collected, status, issued, desc in invoices:
            cur.execute("""
                INSERT INTO bid_invoices
                    (bid_id, invoice_number, issued_date, due_date, status,
                     amount, collected, description, company, kind)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (won, number, issued, issued + timedelta(days=15), status,
                  amount, collected, desc, COMPANY, kind))

    conn.commit()

    client_id = portal_service.create_client(
        conn, "client@example.com", "Test Customer", "TourDemo123!")
    with conn.cursor() as cur:
        cur.execute("INSERT INTO portal_project_access (client_id, bid_id) "
                    "VALUES (%s, %s) ON CONFLICT DO NOTHING", (client_id, won))
        cur.execute("""
            INSERT INTO portal_messages (bid_id, client_id, sender_role, body)
            VALUES (%s, %s, 'owner', %s), (%s, %s, 'client', %s)
        """, (won, client_id,
              "Welcome to your project portal. The deposit is received and the "
              "crew starts Monday. You can approve documents and message us here.",
              won, client_id,
              "Thanks — the family is excited. Will the crew need parking permits?"))
    conn.commit()

    return {"bids": 7, "project": project, "crew": [crew_alex, crew_sam],
            "client_id": client_id, "won_bid": won}


def main() -> int:
    url = (os.getenv("DATABASE_URL") or "").strip()
    if os.getenv("DEMO_TOUR_SEED") != "1":
        print("Refusing to run without DEMO_TOUR_SEED=1", file=sys.stderr)
        return 2
    if "demo" not in url.lower():
        print("Refusing to seed a database whose name does not contain 'demo'",
              file=sys.stderr)
        return 2
    conn = psycopg.connect(url, row_factory=dict_row)
    try:
        summary = seed(conn)
    finally:
        conn.close()
    print("seeded:", summary)
    print("admin:  admin@example.com / TourDemo123!")
    print("client: client@example.com / TourDemo123!")
    print("crew:   phone +15555550101, PIN 2468")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
