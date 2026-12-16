import csv
import io
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone


def _digits(phone: str) -> str:
    d = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if len(d) == 11 and d.startswith("1"):
        d = d[1:]
    return d[-10:] if len(d) >= 10 else ""


def _e164(phone: str) -> str:
    d = _digits(phone)
    return f"+1{d}" if len(d) == 10 else ""


def ensure_dnc_schema(db) -> None:
    with db.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS dnc_numbers (
                phone VARCHAR(20) PRIMARY KEY,
                source VARCHAR(50),
                checked_at TIMESTAMP
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS dnc_opt_outs (
                phone VARCHAR(20) PRIMARY KEY,
                company_number VARCHAR(20),
                reason VARCHAR(100),
                created_at TIMESTAMP
            );
            """
        )
    db.commit()


def _get_one(cur):
    row = cur.fetchone()
    if row is None:
        return None
    if isinstance(row, dict):
        return next(iter(row.values()))
    return row[0]


def is_dnc_blocked(db, phone, is_inbound_inquiry=False) -> tuple[bool, str]:
    """Return (blocked, reason). Company-scoped (this app's DB)."""
    key = _digits(phone)
    if not key:
        return True, "invalid_phone"
    if is_notification_sender(phone):
        return True, "notification_sender"
    ensure_dnc_schema(db)
    with db.cursor() as cur:
        cur.execute("SELECT 1 FROM dnc_opt_outs WHERE phone = %s LIMIT 1;", (key,))
        if _get_one(cur) is not None:
            return True, "dnc_opt_out"

        if is_inbound_inquiry:
            return False, ""

        cur.execute("SELECT 1 FROM dnc_numbers WHERE phone = %s LIMIT 1;", (key,))
        if _get_one(cur) is not None:
            return True, "dnc_list"

    # Out-of-state/cold outbound only: optional external check when local DNC not found.
    api_url = (os.getenv("DNC_API_URL", "") or "").strip()
    api_key = (os.getenv("DNC_API_KEY", "") or "").strip()
    if not api_url or not api_key:
        return False, ""

    # US 10-digit number; if area code is local-ish we skip external call (conservative: only call API when configured).
    # The requirement says "for out-of-state area codes, check the external API once..." 
    local_area_codes = {a.strip() for a in (os.getenv("DNC_LOCAL_AREA_CODES", "") or "").split(",") if a.strip()}
    area = key[:3]
    if local_area_codes and area in local_area_codes:
        return False, ""

    try:
        sep = "&" if "?" in api_url else "?"
        url = f"{api_url}{sep}phone={urllib.parse.quote(_e164(phone) or key)}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
        blocked = bool(payload.get("dnc") or payload.get("blocked") or payload.get("listed"))
        if blocked:
            with db.cursor() as cur:
                cur.execute(
                    "INSERT INTO dnc_numbers (phone, source, checked_at) VALUES (%s, %s, %s) ON CONFLICT (phone) DO UPDATE SET source=EXCLUDED.source, checked_at=EXCLUDED.checked_at;",
                    (key, "external_api", datetime.now(timezone.utc).replace(tzinfo=None)),
                )
            db.commit()
            return True, "dnc_external"
        # Cache negative? No: only cache positives per requirement "cache the result in dnc_numbers".
        return False, ""
    except Exception:
        # Fail open on API errors; local DNC/opt-out still enforced.
        return False, ""


def record_stop_opt_out(db, phone, company_number="", reason="STOP") -> bool:
    key = _digits(phone)
    if not key:
        return False
    ensure_dnc_schema(db)
    with db.cursor() as cur:
        cur.execute(
            """
            INSERT INTO dnc_opt_outs (phone, company_number, reason, created_at)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (phone) DO UPDATE SET company_number=EXCLUDED.company_number, reason=EXCLUDED.reason, created_at=EXCLUDED.created_at;
            """,
            (key, (company_number or "")[:20], (reason or "STOP")[:100], datetime.now(timezone.utc).replace(tzinfo=None)),
        )
    db.commit()
    return True


def import_dnc_file(db, content: bytes, filename: str = "", source: str = "ftc_upload") -> dict:
    ensure_dnc_schema(db)
    text = content.decode("utf-8", errors="replace")
    # Accept .txt (one number per line) or .csv (first/any column containing a phone)
    rows = []
    if (filename or "").lower().endswith(".csv"):
        reader = csv.reader(io.StringIO(text))
        for row in reader:
            for cell in row:
                d = _digits(cell)
                if len(d) == 10:
                    rows.append(d)
                    break
    else:
        for line in text.splitlines():
            d = _digits(line)
            if len(d) == 10:
                rows.append(d)
    rows = list(dict.fromkeys(rows))
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    inserted = 0
    with db.cursor() as cur:
        for d in rows:
            cur.execute(
                "INSERT INTO dnc_numbers (phone, source, checked_at) VALUES (%s, %s, %s) ON CONFLICT (phone) DO NOTHING;",
                (d, (source or "ftc_upload")[:50], now),
            )
            inserted += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    db.commit()
    return {"ok": True, "inserted": inserted, "total": len(rows)}


def is_notification_sender(phone: str) -> bool:
    d = _digits(phone)
    if not d:
        return True
    if len(d) < 10:
        return True
    toll_free = {"800", "833", "844", "855", "866", "877", "888"}
    return d[:3] in toll_free


def notification_reason(phone: str, body: str) -> str:
    b = (body or "").lower()
    if is_notification_sender(phone):
        return "notification_sender"
    markers = ["new fave", "new mention", "nextdoor.com/", "yelp.com/"]
    for m in markers:
        if m in b:
            return f"notification:{m}"
    return ""


def extract_nextdoor_mention_url(body: str) -> str:
    import re
    m = re.search(r"(https?://(?:www\.)?nextdoor\.com/p/[^\s\"'<>]+)", body or "", re.I)
    return m.group(1).rstrip(".,)") if m else ""


def handle_nextdoor_sms_notification(db, from_phone: str, body: str, company: str) -> dict:
    """Handle Nextdoor SMS notifications. Returns {handled: bool, action: str}."""
    d = _digits(from_phone)
    b = (body or "")
    bl = b.lower()
    is_nextdoor_notice = d == "8884059299" or "nextdoor" in bl or "new fave" in bl or "new mention" in bl
    if not is_nextdoor_notice:
        return {"handled": False}
    if "new fave" in bl and "new mention" not in bl:
        return {"handled": True, "action": "ignored_fave"}
    url = extract_nextdoor_mention_url(b)
    if "new mention" in bl or url:
        ensure_dnc_schema(db)  # harmless; ensures DB usable
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with db.cursor() as cur:
            cur.execute(
                """
                INSERT INTO leads (name, phone, email, project_type, address, description, status, company, source, notes)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id;
                """,
                ("Nextdoor Mention", "", "", "nextdoor_mention", url or "", b[:1000], "pending_review", company, "nextdoor_mention",
                 f"[nextdoor mention {now.isoformat()}] {url}\n{b[:800]}"),
            )
            row = cur.fetchone()
            lead_id = row["id"] if isinstance(row, dict) else (row[0] if row else None)
        db.commit()
        return {"handled": True, "action": "saved_mention", "lead_id": lead_id, "url": url}
    # other nextdoor notification
    return {"handled": True, "action": "ignored_notification"}
