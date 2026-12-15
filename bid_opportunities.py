"""Bid opportunities — solicitations BuildStack is pursuing.

Deliberately separate from `leads`. The `leads` table is inbound-customer intake:
creating a row there fires `auto_reply.auto_reply_to_lead` and the outbound voice
agent (`_follow_up_new_lead`). A GC contact is not a customer, so a bid must never
land in that table. Nothing in this module sends email, dials, or schedules follow-up.

Own module with its own `ensure_schema()` rather than growing construction_main.py,
which is already 8k lines. Nothing here is imported by the startup DDL block, so
the ALTER-before-CREATE ordering trap at :393-409 cannot be reached.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from datetime import date, datetime, timedelta, timezone

import bid_notes

# Bid lifecycle. `drafting` -> `sent` -> `shortlist` -> `won` / `lost` / `withdrawn`.
STATUSES = [
    "new",
    "drafting",
    "sent",
    "shortlist",
    "won",
    "lost",
    "withdrawn",
]

# Submitted means the package is with the GC. Its due date has passed from our
# side; the wait is theirs, so it is not "overdue".
SUBMITTED_STATUSES = ("sent", "shortlist")
UNSUBMITTED_STATUSES = ("new", "drafting")
TERMINAL_STATUSES = ("won", "lost", "withdrawn")


def due_state(status, due_date, today=None) -> dict:
    """One answer to "what does the due date mean for this bid?".

    `overdue` is reserved for work we never submitted. A sent or shortlist bid
    whose date has passed is waiting on the GC, not late, and a closed bid is
    history. Templates render this instead of recomputing days themselves, so
    the board and the card can never disagree.
    """
    if not due_date:
        return {"state": "none", "label": "no due date", "days": None}
    today = today or date.today()
    days = (due_date - today).days
    stamp = due_date.strftime("%b %d")
    if status in TERMINAL_STATUSES:
        return {"state": "closed", "label": stamp, "days": days}
    if status in SUBMITTED_STATUSES:
        return {"state": "submitted", "label": f"Submitted · due {stamp}", "days": days}
    if status in UNSUBMITTED_STATUSES and days < 0:
        return {"state": "overdue", "label": f"{stamp} · overdue", "days": days}
    if 0 <= days <= 10:
        left = "1d left" if days == 1 else f"{days}d left"
        return {"state": "urgent", "label": f"{stamp} · {left}", "days": days}
    return {"state": "normal", "label": stamp, "days": days}


def expiry_grace_days(default: int = 1) -> int:
    raw = (os.getenv("BID_EXPIRY_GRACE_DAYS") or "").strip()
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return default

# Which role we are playing. Determines bonding, risk, and who holds the RFI.
ROLES = ["prime", "sub"]

ROLE_NOTES = {
    "prime": "We hold the contract. Bond, RFI, insurance and references are ours.",
    "sub": "Another GC holds the contract. We price a trade package to them.",
}

# Incoming webhook payloads. Only these keys are read; anything else in the body is
# ignored rather than mass-assigned, so a sender cannot set id/company/status freely.
_WEBHOOK_FIELDS = {
    "name", "owner", "contact_name", "contact_email", "contact_phone",
    "reference", "role", "trade", "location", "due_date", "bid_amount",
    "status", "notes", "external_url",
}

# The DDL below runs once per process. See ensure_schema() for why the guard
# is load-bearing rather than a micro-optimisation.
_SCHEMA_READY = False


def webhook_secret() -> str:
    """Shared secret for inbound webhooks. Empty means the endpoint refuses everything."""
    return (os.getenv("BIDS_WEBHOOK_SECRET", "") or "").strip()


def webhook_enabled() -> bool:
    return bool(webhook_secret())


def sign_payload(raw: str, secret: str | None = None) -> str:
    """HMAC-SHA256 over the raw body, hex. Same value the sender must send in X-Bids-Signature."""
    secret = secret if secret is not None else webhook_secret()
    if not secret:
        return ""
    return hmac.new(secret.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_signature(raw: str, signature: str, secret: str | None = None) -> bool:
    """Constant-time compare. Returns False if unconfigured -- fail closed."""
    secret = secret if secret is not None else webhook_secret()
    if not secret or not signature:
        return False
    sig = signature.strip().lower()
    if sig.startswith("sha256="):
        sig = sig[7:]
    return hmac.compare_digest(sig, sign_payload(raw, secret))


def _coerce_date(v):
    """Accept ISO date/datetime or the common US forms. Returns None on anything else."""
    if v is None or v == "":
        return None
    if isinstance(v, date) and not isinstance(v, datetime):
        return v
    if isinstance(v, datetime):
        return v.date()
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _coerce_amount(v):
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = re.sub(r"[^0-9.\-]", "", str(v))
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


LOCAL_SEED_FILE = os.getenv("BIDS_LOCAL_SEED", "bids_local.json")


def load_local_bids(path: str | None = None) -> list[dict]:
    """Read the local seed file. Raises FileNotFoundError so the route can 404.

    The file is gitignored on purpose -- it carries live contract pricing and GC
    contacts, which must not land in a public repo. Missing file is a normal
    state, not an error worth logging loudly.
    """
    p = path or os.getenv("BIDS_LOCAL_SEED", LOCAL_SEED_FILE)
    if not os.path.exists(p):
        raise FileNotFoundError(p)
    with open(p, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    rows = data.get("bids") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise ValueError("seed file must contain a 'bids' list")
    return rows


def upsert_many(conn, rows: list[dict], company: str = "construction") -> dict:
    """Upsert a list of bid dicts. Returns counts plus per-row errors.

    status IS applied here, unlike the webhook path -- this is an explicit
    owner action ("load my bids"), not an untrusted sender.
    """
    return _upsert(conn, rows, company, apply_status=True)


def upsert_pulled(conn, rows: list[dict], company: str = "construction") -> dict:
    """Upsert rows fetched from an external source. Never touches status.

    An external listing does not know we shortlisted, priced, won or lost a
    solicitation, so a pull that reset status would quietly destroy the
    pipeline it was supposed to refresh. Status is honoured on insert only.

    Also stamps first_seen_at (insert only) and last_seen_at (every touch), so
    a returned list can report which solicitations are genuinely new.
    """
    return _upsert(conn, rows, company, apply_status=False)


def _upsert(conn, rows: list[dict], company: str = "construction",
            apply_status: bool = True) -> dict:
    created = updated = 0
    ids: list = []
    errors: list[dict] = []
    for row in rows:
        if not isinstance(row, dict) or not str(row.get("name", "")).strip():
            errors.append({"name": row.get("name") if isinstance(row, dict) else None,
                           "error": "name is required"})
            continue
        vals = {k: row.get(k) for k in _WEBHOOK_FIELDS if k in row}
        vals["role"] = str(vals.get("role") or "sub").strip().lower()
        vals["status"] = str(vals.get("status") or "new").strip().lower()
        if "kind" in row and row.get("kind") in ("solicitation", "permit"):
            vals["kind"] = row.get("kind")
        if vals["role"] not in ROLES:
            errors.append({"name": vals.get("name"), "error": f"role must be one of {ROLES}"})
            continue
        if not apply_status:
            # Pull path: whatever status the source claims is only a default
            # for a row we have never seen. Validate it only if it was given.
            if vals["status"] not in STATUSES:
                vals["status"] = "new"
        elif vals["status"] not in STATUSES:
            errors.append({"name": vals.get("name"),
                           "error": f"status must be one of {STATUSES}"})
            continue
        for k in ("name", "owner", "contact_name", "contact_email",
                  "contact_phone", "reference", "trade", "location", "notes"):
            vals[k] = str(vals.get(k) or "").strip()
        # Imported email bodies carry URL-encoded zero-width padding. Strip it
        # at the write boundary so it never reaches the card or the PDF.
        vals["notes"] = bid_notes.sanitize(vals.get("notes"))

        # A pull must not blank a field it simply did not return. Only overwrite
        # with a non-empty value; that keeps partial feeds from erasing notes
        # the owner typed in themselves.
        if not apply_status:
            updates = []
            # Refresh only what the source actually returned. A pull must not
            # blank a field it simply did not send.
            for k in ("name", "owner", "reference", "trade", "location",
                      "contact_name", "contact_email", "contact_phone"):
                if k in vals and vals.get(k):
                    updates.append(f"{k} = EXCLUDED.{k}")
            # `notes` is written by BOTH sides: normalize_bc_opportunity builds it
            # from the API (RFI deadline, job walk, trade), and the owner types
            # their own on the card. Replacing it wholesale meant every nightly
            # sync silently wiped the owner's notes, so a pull now only fills
            # the column when it is empty. To let a pull re-populate it, clear
            # the note; to keep both, the owner's text wins.
            if vals.get("notes"):
                updates.append(
                    "notes = CASE WHEN bid_opportunities.notes IS NULL "
                    "OR BTRIM(bid_opportunities.notes) = '' "
                    "THEN EXCLUDED.notes ELSE bid_opportunities.notes END")
            # The deep link into Bid Board never changed after the first insert,
            # so a re-pull could not fix one that had been stored stale or blank.
            if vals.get("external_url"):
                updates.append("external_url = EXCLUDED.external_url")
            if _num_ok(vals.get("bid_amount")) is not None:
                updates.append("bid_amount = EXCLUDED.bid_amount")
            if _coerce_date(vals.get("due_date")) is not None:
                updates.append("due_date = EXCLUDED.due_date")
            if vals.get("kind") in ("solicitation", "permit"):
                updates.append("kind = EXCLUDED.kind")
            updates.append("last_seen_at = now()")
            set_clause = ", ".join(updates)
        else:
            set_clause = (
                "  name = EXCLUDED.name, owner = EXCLUDED.owner, "
                "  contact_name = EXCLUDED.contact_name, contact_email = EXCLUDED.contact_email, "
                "  contact_phone = EXCLUDED.contact_phone, role = EXCLUDED.role, "
                "  due_date = EXCLUDED.due_date, bid_amount = EXCLUDED.bid_amount, "
                "  status = EXCLUDED.status, location = EXCLUDED.location, "
                "  notes = EXCLUDED.notes, updated_at = now(), "
            "  external_url = COALESCE(NULLIF(EXCLUDED.external_url,''), bid_opportunities.external_url)"
            )

        # Build the column list as a dict so it cannot contain duplicates.
        # due_date, bid_amount and status are in _WEBHOOK_FIELDS *and* were
        # being appended explicitly, which produced
        #   ERROR: column "due_date" specified more than once
        # and failed every row in the batch.
        colvals: dict = {k: vals.get(k) for k in vals}
        colvals["due_date"] = _coerce_date(vals.get("due_date"))
        colvals["bid_amount"] = _coerce_amount(vals.get("bid_amount"))
        colvals["status"] = vals["status"]
        if vals.get("kind") in ("solicitation", "permit"):
            colvals["kind"] = vals.get("kind")
        else:
            colvals["kind"] = "solicitation" if not apply_status and (row.get("external_url") or vals.get("external_url")) else ("permit" if not apply_status and (str(row.get("reference") or "").strip()[:1] in ("P", "C") and not row.get("external_url")) else "solicitation")
        colvals["company"] = company
        colvals["source"] = "pull" if not apply_status else "local"
        # Stamped on insert. first_seen_at is deliberately absent from every
        # ON CONFLICT set clause, so it records when we first ever saw the
        # solicitation and stays true across later pulls -- that is what makes
        # the board's "New" badge mean "new to us" rather than "new today".
        colvals["first_seen_at"] = datetime.now(timezone.utc)
        if not apply_status:
            colvals["last_seen_at"] = datetime.now(timezone.utc)
        cols = list(colvals)
        sql = (
            f"INSERT INTO bid_opportunities ({','.join(cols)}) "
            f"VALUES ({','.join(['%s'] * len(cols))}) "
            f"ON CONFLICT (company, COALESCE(reference,''), COALESCE(trade,'')) "
            f"DO UPDATE SET {set_clause} "
            f"RETURNING id, (xmax = 0) AS inserted"
        )
        params = [colvals[c] for c in cols]
        try:
            # Savepoint per row. Without one, a single malformed row aborts the
            # whole transaction and every later row fails with
            # "current transaction is aborted" -- so one bad record silently
            # emptied the batch instead of being skipped.
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(sql, params)
                    row = cur.fetchone()
            if row["inserted"]:
                created += 1
            else:
                updated += 1
            ids.append(row["id"])
        except Exception as e:
            errors.append({"name": vals.get("name"), "error": str(e)})
    conn.commit()
    return {"created": created, "updated": updated, "errors": errors,
            "loaded": created + updated, "ids": ids}


def _num_ok(v):
    if v in (None, ""):
        return None
    try:
        return float(str(v).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def start_pull(conn, source: str, company: str = "construction") -> int:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO bid_pull_runs (source, company) VALUES (%s, %s) RETURNING id",
            (source, company))
        rid = cur.fetchone()["id"]
    conn.commit()
    return rid


def finish_pull(conn, run_id: int, fetched: int = 0, created: int = 0,
                updated: int = 0, ok: bool = True, error: str | None = None) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE bid_pull_runs SET finished_at = now(), fetched = %s, "
            "created_count = %s, updated_count = %s, ok = %s, error = %s WHERE id = %s",
            (fetched, created, updated, ok, (error or "")[:2000] or None, run_id))
    conn.commit()


def recent_pulls(conn, company: str = "construction", limit: int = 8) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, source, started_at, finished_at, fetched, created_count, "
            "updated_count, ok, error FROM bid_pull_runs WHERE company = %s "
            "ORDER BY started_at DESC LIMIT %s", (company, limit))
        return cur.fetchall()


def upsert_from_webhook(conn, payload: dict, company: str = "construction") -> dict:
    """Create or update one bid from a webhook body. Idempotent on (reference, trade).

    On conflict, quantity/contact/dates/notes are refreshed but ``status`` is NOT.
    The webhook creates the record; the owner drives the bidding workflow
    (drafting -> sent -> shortlist -> won). A sender cannot walk a bid to "won".

    Returns {"id", "created", "status_kept", "error"}. Never touches `leads` and
    never sends anything outbound.
    """
    if not isinstance(payload, dict):
        return {"id": None, "created": False, "status_kept": None,
                "error": "payload must be an object"}

    fields = {k: payload[k] for k in _WEBHOOK_FIELDS if k in payload}
    string_limits = {
        "name": 255, "owner": 255, "contact_name": 255,
        "contact_email": 255, "contact_phone": 50, "reference": 120,
        "role": 20, "trade": 120, "location": 255,
    }
    for field, limit in string_limits.items():
        value = fields.get(field)
        if value is None:
            continue
        if not isinstance(value, str):
            return {"id": None, "created": False, "status_kept": None,
                    "error": f"{field} must be a string"}
        fields[field] = value.strip()
        if len(fields[field]) > limit:
            return {"id": None, "created": False, "status_kept": None,
                    "error": f"{field} is too long"}

    name = fields.get("name", "")
    if not name:
        return {"id": None, "created": False, "status_kept": None, "error": "name is required"}

    role = str(fields.get("role", "sub") or "sub").strip().lower()
    if role not in ROLES:
        return {"id": None, "created": False, "status_kept": None,
                "error": f"role must be one of {ROLES}"}

    status = str(fields.get("status", "new") or "new").strip().lower()
    if status not in STATUSES:
        return {"id": None, "created": False, "status_kept": None,
                "error": f"status must be one of {STATUSES}"}

    due = _coerce_date(fields.get("due_date"))
    amount = _coerce_amount(fields.get("bid_amount"))

    vals = {
        "name": name,
        "owner": str(fields.get("owner", "") or "").strip(),
        "contact_name": str(fields.get("contact_name", "") or "").strip(),
        "contact_email": str(fields.get("contact_email", "") or "").strip(),
        "contact_phone": str(fields.get("contact_phone", "") or "").strip(),
        "reference": str(fields.get("reference", "") or "").strip(),
        "role": role,
        "trade": str(fields.get("trade", "") or "").strip(),
        "location": str(fields.get("location", "") or "").strip(),
        "notes": str(fields.get("notes", "") or "").strip(),
        "external_url": str(fields.get("external_url", "") or "").strip(),
    }

    cols = list(vals) + ["due_date", "bid_amount", "status", "company"]
    sql = (
        f"INSERT INTO bid_opportunities ({','.join(cols)}, source) "
        f"VALUES ({','.join(['%s'] * len(cols))}, 'webhook') "
        f"ON CONFLICT (company, COALESCE(reference,''), COALESCE(trade,'')) "
        f"DO UPDATE SET "
        f"  name = EXCLUDED.name, owner = EXCLUDED.owner, "
        f"  contact_name = EXCLUDED.contact_name, contact_email = EXCLUDED.contact_email, "
        f"  contact_phone = EXCLUDED.contact_phone, due_date = EXCLUDED.due_date, "
        f"  bid_amount = EXCLUDED.bid_amount, location = EXCLUDED.location, "
        f"  notes = EXCLUDED.notes, updated_at = now(), "
        f"  external_url = COALESCE(NULLIF(EXCLUDED.external_url,''), bid_opportunities.external_url) "
        f"RETURNING id, (xmax = 0) AS inserted"
    )
    params = [vals[c] for c in vals] + [due, amount, status, company]

    with conn.cursor() as cur:
        cur.execute(sql, params)
        row = cur.fetchone()
        inserted = bool(row.get("inserted", True))
        kept = None
        if not inserted:
            cur.execute(
                "SELECT status FROM bid_opportunities WHERE id = %s AND company = %s;",
                (row["id"], company),
            )
            prev = cur.fetchone()
            kept = prev["status"] if prev else None
    conn.commit()
    return {
        "id": row["id"],
        "created": inserted,
        "status_kept": kept,
        "error": None,
    }


def _safe(name: str) -> str:
    """Quote an identifier for interpolation. psycopg has no identifier params."""
    if not re.fullmatch(r"[a-z_]+", name or ""):
        raise ValueError(f"unsafe identifier: {name!r}")
    return name


def ensure_schema(conn, force: bool = False) -> None:
    """Idempotent. Safe on every boot, and a no-op after the first pass.

    Request handlers call this too. Once the DDL has run, repeating the
    ALTER TABLEs on live traffic takes an ACCESS EXCLUSIVE lock; a single slow
    read transaction then queues every later query behind it and stalls the
    whole app, so the guard matters as much as the idempotency.
    """
    global _SCHEMA_READY
    if _SCHEMA_READY and not force:
        return
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS bid_opportunities (
                id SERIAL PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                owner VARCHAR(255),
                owner_of_record VARCHAR(255),
                contact_name VARCHAR(255),
                contact_email VARCHAR(255),
                contact_phone VARCHAR(50),
                reference VARCHAR(120),
                role VARCHAR(20) DEFAULT 'sub',
                trade VARCHAR(120),
                location VARCHAR(255),
                due_date DATE,
                bid_amount NUMERIC(14,2),
                status VARCHAR(30) DEFAULT 'new',
                notes TEXT,
                source VARCHAR(40) DEFAULT 'manual',
                company VARCHAR(40) DEFAULT 'construction',
                archived_at TIMESTAMP WITH TIME ZONE,
                archive_reason VARCHAR(40),
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS kind VARCHAR(20) DEFAULT 'solicitation';")
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS markup_pct NUMERIC(6,2) DEFAULT 0;")
        # The scope narrative that goes on the client's bid package. Not derived
        # from bid_costs: cost lines are priced per material unit, while scope is
        # written in the order the work happens, one line per trade task.
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS scope TEXT;")
        # external_url must exist before the backfill below references it. It used
        # to be added at the bottom of this function, so on a fresh database the
        # UPDATE raised "column external_url does not exist" and every later
        # ALTER in this module was skipped -- the whole bid feature was half-built.
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS external_url TEXT;")
        cur.execute("""
            UPDATE bid_opportunities
               SET kind = 'permit'
             WHERE (kind IS NULL OR kind = '')
               AND (external_url IS NULL OR external_url = '')
               AND (reference LIKE 'P%' OR reference LIKE 'CO%')
               AND (due_date IS NULL)
        """)
        cur.execute("""
            UPDATE bid_opportunities
               SET kind = 'solicitation'
             WHERE kind IS NULL OR kind = ''
        """)
        # ADDs only. Nothing is referenced by a CREATE in this module, so there is
        # no ordering constraint to violate the way the startup block has one.
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS owner VARCHAR(255);")
        # The county assessor names the property owner, which is often not the
        # GC that invited the bid. Keeping it in its own column means a parcel
        # lookup can record what it found without replacing the GC.
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS owner_of_record VARCHAR(255);")
        # Archiving keeps an expired, never-submitted solicitation out of the
        # active board without deleting it. Reversible: clear archived_at.
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS archived_at TIMESTAMP WITH TIME ZONE;")
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS archive_reason VARCHAR(40);")
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS contact_name VARCHAR(255);")
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS contact_email VARCHAR(255);")
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS contact_phone VARCHAR(50);")
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS reference VARCHAR(120);")
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS role VARCHAR(20) DEFAULT 'sub';")
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS trade VARCHAR(120);")
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS location VARCHAR(255);")
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS due_date DATE;")
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS bid_amount NUMERIC(14,2);")
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS status VARCHAR(30) DEFAULT 'new';")
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS notes TEXT;")
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS source VARCHAR(40) DEFAULT 'manual';")
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS company VARCHAR(40) DEFAULT 'construction';")
        # Manual link from a bid to the customer lead it came from. Bids pulled
        # from a feed usually have no lead row; the office can attach one on the
        # bid card so the project, portal and lead timeline share a customer.
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS lead_id INTEGER;")
        # A revision is a numbered snapshot of the price the customer was shown.
        # 0 means the original; the first saved change is Revision 1.
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS revision INTEGER DEFAULT 0;")
        # Where the bid actually lives, so the board can deep-link out to it.
        # BuildingConnected accepts
        #   https://app.buildingconnected.com/opportunities/{id}/info
        # with {id} being the `id` from GET opportunities. Without a column for
        # it there was nowhere to put that URL, so every bid on the board was a
        # dead card -- you could read it but not open it anywhere.
        # (Added above the kind backfill, which reads it.)
        # first_seen_at never moves; last_seen_at moves on every pull. Comparing
        # them is how the board knows a solicitation is one it has never seen
        # before, which is the whole point of pulling on a button rather than
        # keeping a manually maintained list.
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS first_seen_at TIMESTAMP WITH TIME ZONE;")
        cur.execute("ALTER TABLE bid_opportunities ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMP WITH TIME ZONE;")
        cur.execute("UPDATE bid_opportunities SET first_seen_at = COALESCE(first_seen_at, created_at) WHERE first_seen_at IS NULL;")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_bid_opportunities_first_seen ON bid_opportunities(first_seen_at DESC);")
        # Pull history, so the button can report "3 new since you last looked"
        # instead of just dumping a count.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS bid_pull_runs (
                id SERIAL PRIMARY KEY,
                source VARCHAR(40) NOT NULL,
                company VARCHAR(40) DEFAULT 'construction',
                started_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                finished_at TIMESTAMP WITH TIME ZONE,
                fetched INTEGER DEFAULT 0,
                created_count INTEGER DEFAULT 0,
                updated_count INTEGER DEFAULT 0,
                ok BOOLEAN DEFAULT TRUE,
                error TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_bid_pull_runs_company ON bid_pull_runs(company, started_at DESC);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_bid_opportunities_company ON bid_opportunities(company);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_bid_opportunities_status ON bid_opportunities(status);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_bid_opportunities_due ON bid_opportunities(due_date);")
        # Dedupe key so one row per solicitation + trade per company. Kept
        # because it is cheap and makes an importer idempotent later; rows are
        # entered through the board, not seeded at boot, so nothing in this
        # module carries live pipeline into version control.
        cur.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_bid_opportunities_dedupe
                ON bid_opportunities(company, COALESCE(reference,''), COALESCE(trade,''))
        """)
        # Documents attached to a bid (plans, specs, addenda, bid forms).
        # Stored via photo_store (R2) so files survive deploys; key is the
        # handle to serve via /media/{key}.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS bid_documents (
                id SERIAL PRIMARY KEY,
                bid_id INTEGER NOT NULL REFERENCES bid_opportunities(id) ON DELETE CASCADE,
                company VARCHAR(40) DEFAULT 'construction',
                filename VARCHAR(500) NOT NULL,
                key VARCHAR(500) NOT NULL,
                url TEXT,
                content_type VARCHAR(120),
                bytes INTEGER,
                document_type VARCHAR(40) DEFAULT 'other',
                uploaded_by VARCHAR(255),
                uploaded_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("ALTER TABLE bid_documents ADD COLUMN IF NOT EXISTS document_type VARCHAR(40) DEFAULT 'other';")
        # A replaced contract stays attached so the card can show what was sent
        # before; it is excluded from the Contract package by superseded_at.
        cur.execute("ALTER TABLE bid_documents ADD COLUMN IF NOT EXISTS superseded_at TIMESTAMP WITH TIME ZONE;")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_bid_documents_bid ON bid_documents(bid_id);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_bid_documents_type ON bid_documents(bid_id, document_type);")
        # The email a solicitation arrived in. Kept so the card can pull the
        # attached paperwork and drawings later, on demand, without re-parsing
        # the mailbox or guessing which message "this" bid came from.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS bid_source_emails (
                id SERIAL PRIMARY KEY,
                bid_id INTEGER NOT NULL REFERENCES bid_opportunities(id) ON DELETE CASCADE,
                company VARCHAR(40) DEFAULT 'construction',
                account_id VARCHAR(80) DEFAULT '',
                folder_id VARCHAR(80) DEFAULT '',
                message_id VARCHAR(120) NOT NULL,
                sender TEXT,
                subject TEXT,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_bid_source_emails_unique "
            "ON bid_source_emails(bid_id, company, message_id)"
        )
        # Every saved revision, with the price and line list it contained. The
        # card reads this for "Revision 3 · Nov 3 · $2,980.64"; the fingerprint
        # tells it whether the working card has drifted since the last save.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS bid_revisions (
                id SERIAL PRIMARY KEY,
                bid_id INTEGER NOT NULL REFERENCES bid_opportunities(id) ON DELETE CASCADE,
                company VARCHAR(40) DEFAULT 'construction',
                revision INTEGER NOT NULL,
                total NUMERIC(14,2),
                estimated_cost NUMERIC(14,2),
                markup_pct NUMERIC(6,2),
                fingerprint VARCHAR(64),
                lines JSONB,
                note TEXT,
                created_by VARCHAR(255),
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (bid_id, revision)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_bid_revisions_bid ON bid_revisions(bid_id);")
    conn.commit()
    _SCHEMA_READY = True


def _db_url() -> str:
    return os.getenv("DATABASE_URL", "")


def list_bids(conn, company: str = "construction", status: str = "", include_permits: bool = False,
              limit: int | None = None, offset: int = 0,
              include_archived: bool = False,
              exclude_terminal: bool = False) -> list[dict]:
    """Bids for one company, soonest due first.

    `limit`/`offset` default to "no limit" so the JSON API keeps returning the
    whole set. The HTML board must pass a limit: without one it shipped every
    row to the browser, and at 995 bids that was a 4 MB response -- enough that
    roughly a thousand page views would have consumed a whole month of hosting
    bandwidth. The card board does not need 995 rows to be useful; it needs the
    next 200 and a way to ask for more.

    Archived rows are excluded unless `include_archived` is set. They are still
    on disk, so nothing is lost; the board just stops showing work that can no
    longer be submitted.
    """
    sql = ["SELECT * FROM bid_opportunities WHERE company = %s"]
    params: list = [company]
    if not include_permits:
        sql.append("AND COALESCE(kind,'solicitation') <> 'permit'")
    if not include_archived:
        sql.append("AND archived_at IS NULL")
    if exclude_terminal:
        sql.append("AND status <> ALL(%s)")
        params.append(list(TERMINAL_STATUSES))
    if status:
        sql.append("AND status = %s")
        params.append(status)
    sql.append("ORDER BY due_date NULLS LAST, id DESC")
    if limit is not None:
        sql.append("LIMIT %s OFFSET %s")
        params.extend([int(limit), max(0, int(offset))])
    with conn.cursor() as cur:
        cur.execute(" ".join(sql), params)
        return cur.fetchall()


def count_bids(conn, company: str = "construction", status: str = "",
               include_permits: bool = False, include_archived: bool = False,
               exclude_terminal: bool = False) -> int:
    """Total matching rows, so the board can say "showing 200 of 995" instead of
    silently looking like the missing ones were deleted."""
    sql = ["SELECT COUNT(*) AS n FROM bid_opportunities WHERE company = %s"]
    params: list = [company]
    if not include_permits:
        sql.append("AND COALESCE(kind,'solicitation') <> 'permit'")
    if not include_archived:
        sql.append("AND archived_at IS NULL")
    if exclude_terminal:
        sql.append("AND status <> ALL(%s)")
        params.append(list(TERMINAL_STATUSES))
    if status:
        sql.append("AND status = %s")
        params.append(status)
    with conn.cursor() as cur:
        cur.execute(" ".join(sql), params)
        row = cur.fetchone()
    return int((row or {}).get("n") or 0)


def expired_unsubmitted(conn, company: str = "construction",
                        grace_days: int | None = None) -> list[dict]:
    """Unbid, past-due rows that should leave the active board.

    Only `new` / `drafting`: once a package is sent the date belongs to the GC,
    not to us. `grace_days` is measured in whole days; 1 means a bid due
    yesterday is expired, one due today is not.
    """
    grace = expiry_grace_days() if grace_days is None else max(0, int(grace_days))
    with conn.cursor() as cur:
        cur.execute("""
            SELECT id, name, status, due_date, source
              FROM bid_opportunities
             WHERE company = %s
               AND COALESCE(kind, 'solicitation') <> 'permit'
               AND status = ANY(%s)
               AND due_date IS NOT NULL
               AND due_date <= CURRENT_DATE - %s
               AND archived_at IS NULL
             ORDER BY due_date, id
        """, (company, list(UNSUBMITTED_STATUSES), grace))
        return cur.fetchall()


def archive_expired_unsubmitted(conn, company: str = "construction",
                                grace_days: int | None = None,
                                dry_run: bool = False) -> dict:
    """Archive, never delete, the unbid rows whose date has passed."""
    rows = expired_unsubmitted(conn, company, grace_days)
    if dry_run or not rows:
        return {"count": len(rows), "archived": 0, "rows": rows}
    ids = [r["id"] for r in rows]
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE bid_opportunities
               SET archived_at = now(), archive_reason = 'expired_unsubmitted',
                   updated_at = now()
             WHERE company = %s AND id = ANY(%s) AND archived_at IS NULL
        """, (company, ids))
        archived = cur.rowcount
    conn.commit()
    return {"count": len(rows), "archived": archived, "rows": rows}


def aging_submitted(conn, company: str = "construction", days: int = 7) -> list[dict]:
    """Bids we submitted, past due by `days` or more, with no outcome yet."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT *
              FROM bid_opportunities
             WHERE company = %s
               AND COALESCE(kind, 'solicitation') <> 'permit'
               AND status = ANY(%s)
               AND due_date IS NOT NULL
               AND due_date <= CURRENT_DATE - %s
               AND archived_at IS NULL
             ORDER BY due_date, id
        """, (company, list(SUBMITTED_STATUSES), max(0, int(days))))
        return cur.fetchall()


def get_bid(conn, bid_id: int, company: str = "construction") -> dict | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM bid_opportunities WHERE id = %s AND company = %s;",
            (bid_id, company),
        )
        return cur.fetchone()


def create_bid(conn, company: str = "construction", **f) -> int:
    cols = [
        "name", "owner", "contact_name", "contact_email", "contact_phone",
        "reference", "role", "trade", "location", "due_date", "bid_amount",
        "status", "notes", "scope",
    ]
    use = [_safe(c) for c in cols if c in f]
    if not use:
        raise ValueError("no writable fields")
    vals = [f[c] for c in use]
    placeholders = ",".join(["%s"] * len(use))
    sql = (f"INSERT INTO bid_opportunities ({','.join(use)}, company) "
           f"VALUES ({placeholders}, %s) RETURNING id")
    with conn.cursor() as cur:
        cur.execute(sql, vals + [company])
        row = cur.fetchone()
    conn.commit()
    return row["id"]


def set_status(conn, bid_id: int, status: str, company: str = "construction") -> bool:
    if status not in STATUSES:
        raise ValueError(f"unknown status {status!r}")
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE bid_opportunities
               SET status = %s, updated_at = now()
             WHERE id = %s AND company = %s
        """, (status, bid_id, company))
        ok = cur.rowcount > 0
    conn.commit()
    return ok


def set_bid_amount(conn, bid_id: int, amount, company: str = "construction") -> bool:
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE bid_opportunities
               SET bid_amount = %s, updated_at = now()
             WHERE id = %s AND company = %s
        """, (amount, bid_id, company))
        ok = cur.rowcount > 0
    conn.commit()
    return ok


def add_note(conn, bid_id: int, note: str, company: str = "construction") -> bool:
    """Append to notes. Bids accrue context; overwriting it loses the trail."""
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE bid_opportunities
               SET notes = CASE
                              WHEN notes IS NULL OR notes = '' THEN %s
                              ELSE notes || E'\\n---\\n' || %s
                          END,
                   updated_at = now()
             WHERE id = %s AND company = %s
        """, (note, note, bid_id, company))
        ok = cur.rowcount > 0
    conn.commit()
    return ok


def delete_bid(conn, bid_id: int, company: str = "construction") -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM bid_opportunities WHERE id = %s AND company = %s;",
            (bid_id, company),
        )
        ok = cur.rowcount > 0
    conn.commit()
    return ok


def stats(conn, company: str = "construction", include_permits: bool = False,
          include_archived: bool = False) -> dict:
    """Priced value by status. Counts only -- no contact data leaves this module."""
    sql = ["SELECT status, COUNT(*) AS n, COALESCE(SUM(bid_amount), 0) AS total FROM bid_opportunities WHERE company = %s"]
    params = [company]
    if not include_permits:
        sql.append("AND COALESCE(kind,'solicitation') <> 'permit'")
    if not include_archived:
        sql.append("AND archived_at IS NULL")
    sql.append("GROUP BY status")
    with conn.cursor() as cur:
        cur.execute(" ".join(sql), params)
        rows = cur.fetchall()
    out = {
        "by_status": {r["status"]: {"count": r["n"], "total": float(r["total"])} for r in rows},
        "open": sum(r["n"] for r in rows if r["status"] not in ("won", "lost", "withdrawn")),
        "open_value": sum(float(r["total"]) for r in rows
                          if r["status"] not in ("won", "lost", "withdrawn")),
    }
    return out


def deduplicate_bids(conn, company: str = "construction") -> dict:
    """Delete duplicate bid opportunities, keeping the oldest (lowest id).

    Matches on normalized reference, name, and location so pastes/pulls/webhooks
    don't create multiple cards for the same solicitation.
    """
    with conn.cursor() as cur:
        cur.execute("""
            WITH ranked AS (
                SELECT id,
                       ROW_NUMBER() OVER (
                           PARTITION BY company,
                                        LOWER(TRIM(COALESCE(reference,''))),
                                        LOWER(TRIM(COALESCE(name,''))),
                                        LOWER(TRIM(COALESCE(location,'')))
                           ORDER BY id ASC
                       ) AS rn
                FROM bid_opportunities
                WHERE company = %s
            )
            DELETE FROM bid_opportunities b
            USING ranked r
            WHERE b.id = r.id AND r.rn > 1
            RETURNING b.id
        """, (company,))
        deleted = cur.fetchall()
    conn.commit()
    return {"deleted": len(deleted), "ids": [d["id"] for d in deleted]}


SINGLE_SLOT_TYPES = ("sow", "quote", "itemized", "contract")


def add_document(conn, bid_id: int, company: str, filename: str, key: str,
                  url: str | None = None, content_type: str | None = None,
                  bytes_count: int | None = None, uploaded_by: str = "",
                  document_type: str = "other", supersede: bool = False) -> int:
    """Attach a document. `supersede` retires the previous one in that slot.

    The card has one "in use" document for each of sow/quote/itemized/contract.
    Uploading a revised contract without retiring the old one left two current
    contracts, and the package could keep serving the older file. Plans and
    "other" are deliberately multi-file, so they are never auto-retired.
    """
    # Don't duplicate the same file on the same bid
    with conn.cursor() as cur:
        cur.execute("""
            SELECT id FROM bid_documents
            WHERE bid_id = %s AND company = %s AND key = %s
        """, (bid_id, company, key))
        if cur.fetchone():
            cur.execute("""
                SELECT id FROM bid_documents
                WHERE bid_id = %s AND company = %s AND LOWER(filename)=LOWER(%s)
                ORDER BY id DESC LIMIT 1
            """, (bid_id, company, filename))
            row = cur.fetchone()
            return row["id"] if row else 0
        if supersede and document_type in SINGLE_SLOT_TYPES:
            cur.execute("""
                UPDATE bid_documents SET superseded_at = now()
                WHERE bid_id = %s AND company = %s AND document_type = %s
                  AND superseded_at IS NULL
            """, (bid_id, company, document_type))
        cur.execute("""
            INSERT INTO bid_documents (bid_id, company, filename, key, url, content_type, bytes, document_type, uploaded_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id
        """, (bid_id, company, filename, key, url, content_type, bytes_count, document_type, uploaded_by))
        row = cur.fetchone()
    conn.commit()
    return row["id"]


def set_document_type(conn, doc_id: int, company: str, document_type: str) -> bool:
    """Re-file one document into a different slot.

    Uploads are filed by a dropdown, and a contract uploaded as "Quote" is why
    the card kept showing the old contract. This is the correction without
    asking the owner to upload the same file again. Moving a file into a
    single-slot slot retires whatever was there, so the choice is immediate.
    """
    document_type = (document_type or "").strip().lower()
    if document_type not in ("sow", "quote", "itemized", "contract", "plans", "other"):
        return False
    with conn.cursor() as cur:
        cur.execute("SELECT bid_id FROM bid_documents WHERE id = %s AND company = %s;",
                    (doc_id, company))
        found = cur.fetchone()
        if not found:
            conn.commit()
            return False
        bid_id = found["bid_id"]
        cur.execute("UPDATE bid_documents SET document_type = %s "
                    "WHERE id = %s AND company = %s RETURNING id;",
                    (document_type, doc_id, company))
        ok = cur.fetchone() is not None
        if ok and document_type in SINGLE_SLOT_TYPES:
            cur.execute("""
                UPDATE bid_documents SET superseded_at = now()
                WHERE bid_id = %s AND company = %s AND document_type = %s
                  AND id <> %s AND superseded_at IS NULL
            """, (bid_id, company, document_type, doc_id))
    conn.commit()
    return ok


def list_documents(conn, bid_id: int, company: str = "construction") -> list[dict]:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT id, filename, key, url, content_type, bytes, document_type,
                   superseded_at, uploaded_by, uploaded_at
            FROM bid_documents
            WHERE bid_id = %s AND company = %s
            ORDER BY uploaded_at DESC, id DESC
        """, (bid_id, company))
        return cur.fetchall()


def remember_source_email(conn, bid_id: int, company: str, *,
                          account_id: str = "", folder_id: str = "",
                          message_id: str, sender: str = "", subject: str = "") -> bool:
    """Link a bid to the email that solicited it.

    Called after a bid is parsed from an inbound solicitation, so the card can
    later ask Zoho for that message's attachments. Re-ingesting the same email
    updates the row instead of stacking duplicates.
    """
    message_id = (message_id or "").strip()
    if not (bid_id and message_id):
        return False
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO bid_source_emails
                (bid_id, company, account_id, folder_id, message_id, sender, subject)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (bid_id, company, message_id) DO UPDATE SET
                account_id = EXCLUDED.account_id,
                folder_id = EXCLUDED.folder_id,
                sender = EXCLUDED.sender,
                subject = EXCLUDED.subject
        """, (bid_id, company, str(account_id or ""), str(folder_id or ""),
              message_id, (sender or "")[:500], (subject or "")[:500]))
    conn.commit()
    return True


def source_emails(conn, bid_id: int, company: str = "construction") -> list[dict]:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT id, account_id, folder_id, message_id, sender, subject, created_at
            FROM bid_source_emails
            WHERE bid_id = %s AND company = %s
            ORDER BY created_at DESC, id DESC
        """, (bid_id, company))
        return cur.fetchall()


def source_email_body(conn, bid_id: int, company: str = "construction") -> str:
    """The original solicitation text, read back from comms_logs.

    `inbound_email` already stores every polled message verbatim under
    `external_id = 'zoho|<id>'`, so the card can show the scope, RFI list and
    instructions without another mailbox call and without a second copy of the
    body in the bid tables.
    """
    with conn.cursor() as cur:
        cur.execute("""
            SELECT cl.message_body
            FROM bid_source_emails se
            JOIN comms_logs cl ON cl.external_id = 'zoho|' || se.message_id
            WHERE se.bid_id = %s AND se.company = %s
            ORDER BY se.created_at DESC, se.id DESC
            LIMIT 1
        """, (bid_id, company))
        row = cur.fetchone()
    if not row:
        return ""
    return (row.get("message_body") if isinstance(row, dict) else row[0]) or ""


def delete_document(conn, doc_id: int, company: str = "construction") -> bool:
    """Supersede a document instead of erasing it.

    The file stays attached and visible as history, but the Contract package
    ignores it from the moment it is superseded, so a replaced contract cannot
    keep answering the download button.
    """
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE bid_documents SET superseded_at = now() "
            "WHERE id = %s AND company = %s AND superseded_at IS NULL RETURNING id",
            (doc_id, company),
        )
        ok = cur.fetchone() is not None
    conn.commit()
    return ok


def restore_document(conn, doc_id: int, company: str = "construction") -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE bid_documents SET superseded_at = NULL "
            "WHERE id = %s AND company = %s AND superseded_at IS NOT NULL RETURNING id",
            (doc_id, company),
        )
        ok = cur.fetchone() is not None
    conn.commit()
    return ok

def _set_markup(conn, bid_id: int, markup_pct, company: str = "construction") -> bool:
    try:
        mp = float(markup_pct or 0)
    except Exception:
        mp = 0
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE bid_opportunities
               SET markup_pct = %s, updated_at = now()
             WHERE id = %s AND company = %s
        """, (mp, bid_id, company))
        ok = cur.rowcount > 0
    conn.commit()
    return ok
