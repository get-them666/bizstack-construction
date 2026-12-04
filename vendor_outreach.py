"""Vendor-outreach targets: property managers who can hand us make-readies.

These are B2B prospects, **not leads**. They must never enter the customer lead
pipeline or a customer email sequence (see the vendor/lead separation rule in
SESSIONS.md). They live in their own table and are worked by hand or by an
explicit vendor campaign.

Seeding is idempotent on the website, so re-running never duplicates a company.
"""

from __future__ import annotations

TARGETS = [
    ("KRS Holdings", "https://www.krsholdings.com", "", ""),
    ("Osprey Property Management", "https://www.ospreyrentalmanagement.com", "info@ospreypm.com", ""),
    ("Keyrenter Hampton Roads", "https://www.keyrenterhamptonroads.com", "", ""),
    ("Abrams Realty", "https://www.abramsrent.com", "rentals@abramshomes.com", ""),
    ("PPM Virginia", "https://www.ppmva.com", "office@ppmva.com", ""),
    ("TREG — The Real Estate Group", "https://www.treg.com", "gary@treg.com", "757-512-7225"),
    ("Hampton Roads Property Management", "https://www.hamptonroadspropertymanagement.com",
     "propertymanager@movewithprime.com", ""),
    ("Doud Realty Services", "https://www.doudrs.com", "info@doudrs.com", ""),
    ("Encompass Property Management", "https://www.encompassrespm.com",
     "info@encompassrespm.com", ""),
]


def ensure_schema(db) -> None:
    with db.cursor() as cur:
        cur.execute(
            "CREATE TABLE IF NOT EXISTS vendor_targets ("
            " id SERIAL PRIMARY KEY,"
            " company VARCHAR(200) NOT NULL,"
            " website VARCHAR(300) UNIQUE NOT NULL,"
            " email VARCHAR(200),"
            " phone VARCHAR(40),"
            " status VARCHAR(20) NOT NULL DEFAULT 'new',"
            " notes TEXT,"
            " last_contacted_at TIMESTAMP WITH TIME ZONE,"
            " next_followup_at TIMESTAMP WITH TIME ZONE,"
            " created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW());"
        )
        cur.execute("ALTER TABLE vendor_targets ADD COLUMN IF NOT EXISTS next_followup_at TIMESTAMP WITH TIME ZONE;")
    db.commit()


def seed(db) -> int:
    """Insert the target list once. Returns how many rows were added."""
    ensure_schema(db)
    added = 0
    for company, website, email, phone in TARGETS:
        status = "new" if email else "needs_email"
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO vendor_targets (company, website, email, phone, status) "
                "VALUES (%s, %s, NULLIF(%s, ''), NULLIF(%s, ''), %s) "
                "ON CONFLICT (website) DO NOTHING;",
                (company, website, email, phone, status),
            )
            added += cur.rowcount
    db.commit()
    return added


def list_targets(db) -> list[dict]:
    ensure_schema(db)
    with db.cursor() as cur:
        cur.execute(
            "SELECT id, company, website, email, phone, status, last_contacted_at "
            "FROM vendor_targets ORDER BY id;"
        )
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]
