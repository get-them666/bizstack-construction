"""Inbound email ingestion for lead replies.

Two paths feed this:
1. Gmail API poller (env GMAIL_INBOUND=on): reads the connected Google mailbox
   and matches sender addresses against leads. This is the live path -- mail is
   on Google, and outbound is the Gmail API too.
2. Resend-style webhook (POST /api/email/inbound): idempotent via external_id.

Every ingested reply writes a comms_logs row, flags the lead (status new ->
contacted, last_reply_at set) and appends the message to the lead notes.
"""

import hashlib
import json
import os
import re
import time
import urllib.request
import urllib.error
from email.header import decode_header
from email.utils import parseaddr
import imaplib
from email.parser import BytesParser

import psycopg
from psycopg.rows import dict_row

import html_text

_MULTI_WS = re.compile(r"[ \t\r\f\v]+")
_NEWLINES = re.compile(r"\n{3,}")
# Notification robots, not people. They must still be recorded, but they can
# never be matched to a lead or answered.
_NO_REPLY_RE = re.compile(
    r"^(no-?reply|do-?not-?reply|notifications?|mailer-daemon|postmaster|bounces?)@",
    re.I)


def _clean_addr(raw):
    name, addr = parseaddr((raw or "").strip())
    addr = addr.strip().lower()
    addr = addr.lstrip("<").rstrip(">. ").rstrip(".")
    if "@" not in addr or "." not in addr.split("@", 1)[1]:
        return ""
    return addr


def _norm(n):
    return (n or "").strip().lower()


def _decode_part(part):
    raw = part.get_payload(decode=True)
    if raw is None:
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return raw.decode(charset, "replace")
    except (LookupError, UnicodeDecodeError):
        return raw.decode("utf-8", "replace")


def _subject_header(raw):
    if not raw:
        return ""
    parts = decode_header(raw)
    out = []
    for text, enc in parts:
        if isinstance(text, bytes):
            try:
                text = text.decode(enc or "utf-8", "replace")
            except LookupError:
                text = text.decode("utf-8", "replace")
        out.append(text)
    return "".join(out)


def _body_text(msg):
    """Plain text of a message.

    HTML parts go through `html_text` rather than a tag-strip, because the CSS
    inside `<style>` is not a tag: it used to be printed above every message in
    the owner inbox. STOP detection and lead notes read this same text.
    """
    text = ""
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype == "text/plain" and not text:
                text = _decode_part(part)
            elif ctype == "text/html" and not text:
                text = html_text.to_text(_decode_part(part))
    else:
        ctype = msg.get_content_type()
        if ctype == "text/html":
            text = html_text.to_text(_decode_part(msg))
        else:
            text = _decode_part(msg)
    text = _MULTI_WS.sub(" ", text)
    text = _NEWLINES.sub("\n\n", text)
    return text.strip()[:8000]


def _safe_ddl(cur, statements, label=""):
    """Run DDL in its own savepoint, retrying once on lock contention.

    CREATE INDEX needs an AccessExclusiveLock, which deadlocks against the
    scheduler threads already writing to `leads`. Without this the whole startup
    transaction aborts and the tables after this point are never created. A
    savepoint keeps the failure local so the rest of startup still commits."""
    for attempt in range(2):
        sp = f"safe_ddl_{label or 'x'}"
        try:
            cur.execute(f"SAVEPOINT {sp};")
            cur.execute("SET LOCAL lock_timeout = '5s';")
            for stmt in statements:
                cur.execute(stmt)
            cur.execute(f"RELEASE SAVEPOINT {sp};")
            return True
        except Exception as exc:
            try:
                cur.execute(f"ROLLBACK TO SAVEPOINT {sp};")
            except Exception:
                pass
            if attempt == 0 and ("deadlock" in str(exc).lower() or "lock" in str(exc).lower()):
                time.sleep(1.0)
                continue
            print(f"[email-inbound] schema step '{label}' skipped: {exc}", flush=True)
            return False
    return False


def _ensure_schema(cur):
    _safe_ddl(cur, [
        "ALTER TABLE comms_logs ADD COLUMN IF NOT EXISTS external_id VARCHAR(255);",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_comms_logs_external_id ON comms_logs(external_id);",
        "ALTER TABLE comms_logs ADD COLUMN IF NOT EXISTS lead_id INTEGER;",
        "ALTER TABLE comms_logs ADD COLUMN IF NOT EXISTS sent_at TIMESTAMP WITH TIME ZONE;",
        "CREATE INDEX IF NOT EXISTS idx_comms_recipient ON comms_logs(LOWER(recipient));",
        "CREATE INDEX IF NOT EXISTS idx_comms_direction_channel_created "
        "ON comms_logs(direction, channel, created_at);",
    ], "comms")
    # This runs before `leads` is created on a fresh database; do not abort the
    # whole startup transaction if it is not there yet.
    _safe_ddl(cur, [
        "ALTER TABLE leads ADD COLUMN IF NOT EXISTS last_reply_at TIMESTAMP WITH TIME ZONE;",
        "UPDATE leads SET email = NULLIF(rtrim(email, '.'), '') WHERE email LIKE '%.';",
    ], "leads")


def _is_nextdoor_lead(sender: str, subject: str, body: str) -> bool:
    text = f"{sender} {subject} {body}".lower()
    return "nextdoor" in text


def _is_yelp_lead(sender: str, subject: str, body: str) -> bool:
    text = f"{sender} {subject} {body}".lower()
    return "yelp" in text


def _service_companies(subject: str, body: str) -> list[str]:
    text = f"{subject} {body}".lower()
    construction = any(k in text for k in (
        "remodel", "renovation", "reno", "repair", "roof", "siding", "deck", "fence",
        "drywall", "paint", "painting", "floor", "flooring", "tile", "bathroom", "kitchen",
        "addition", "garage", "concrete", "framing", "plumbing", "electrical", "hvac",
        "handyman", "contractor", "construction", "build", "builder", "carpentry", "window", "door",
    ))
    broom = any(k in text for k in (
        "clean", "cleaning", "deep clean", "move-in", "move in", "move-out", "move out", "turnover", "turn over",
        "airbnb", "vrbo", "str", "short-term", "short term", "co-host", "cohost", "hosting", "housekeeping", "maid",
        "guest ready", "guest-ready", "linen", "laundry", "checkout", "check-out", "residential cleaning",
    ))
    explicit_both = bool(construction and broom and any(k in text for k in (
        "and cleaning", "and host", "and co-host", "and cohost", "plus cleaning", "plus hosting",
        "also clean", "also need cleaning", "cleaning too", "hosting too",
    )))
    if explicit_both:
        return ["construction", "broom"]
    if construction and not broom:
        return ["construction"]
    if broom and not construction:
        return ["broom"]
    if construction:
        return ["construction"]
    if broom:
        return ["broom"]
    return ["construction"]


def _handle_platform_lead(db, company_key: str, sender: str, reply_to: str, subject: str, text: str) -> dict:
    """Handle Nextdoor/Yelp lead emails. Returns dict with handled bool."""
    is_nextdoor = _is_nextdoor_lead(sender, subject, text)
    is_yelp = _is_yelp_lead(sender, subject, text)
    if not (is_nextdoor or is_yelp):
        return {"handled": False}
    target = _clean_addr(reply_to) or sender
    if _NO_REPLY_RE.match(target):
        return {"handled": True, "skipped": "no_reply_target"}
    companies = _service_companies(subject, text)
    if company_key not in companies:
        # Strict routing: do not log construction-only leads in broom and vice versa.
        return {"handled": True, "skipped": f"routed_to_{','.join(companies)}"}
    source = "nextdoor" if is_nextdoor else "yelp"
    lead_status = "pending_review" if is_yelp else "new"
    note = f"[{source} lead {time.strftime('%Y-%m-%d %H:%M')}] reply_to={target}\n{subject}\n{text[:800]}"
    with db.cursor() as cur:
        _ensure_schema(cur)
        cur.execute(
            "SELECT id, email, name, notes, status, phone FROM leads WHERE company = %s AND LOWER(email) = %s ORDER BY id DESC LIMIT 1;",
            (company_key, _norm(target)),
        )
        lead = cur.fetchone()
        if lead:
            lead_id = lead["id"]
            cur.execute(
                "UPDATE leads SET notes = COALESCE(notes,'') || %s, status = CASE WHEN %s = 'pending_review' THEN %s ELSE status END WHERE id = %s;",
                ("\n" + note, lead_status, lead_status, lead_id),
            )
        else:
            cur.execute(
                """
                INSERT INTO leads (name, phone, email, project_type, address, description, status, company, source, notes)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id;
                """,
                (f"{source.title()} Lead", "", _norm(target), source, "", text[:1000], lead_status, company_key, source, note),
            )
            lead_id = cur.fetchone()["id"]
    db.commit()
    # Send AI auto-reply immediately via reply-to relay.
    try:
        import auto_reply
        auto_reply.auto_reply_to_lead(
            db, company_key,
            name=f"{source.title()} Lead",
            email=target,
            service=source,
            message=text[:1000],
            source=source,
            lead_id=lead_id,
        )
        if is_yelp:
            with db.cursor() as cur:
                cur.execute(
                    "UPDATE leads SET status = 'pending_review', notes = COALESCE(notes,'') || %s WHERE id = %s;",
                    (f"\n[yelp auto-reply sent {time.strftime('%Y-%m-%d %H:%M')} to {target}; awaiting owner review/accept]", lead_id),
                )
            db.commit()
        elif is_nextdoor:
            with db.cursor() as cur:
                cur.execute(
                    "UPDATE leads SET status = 'contacted', notes = COALESCE(notes,'') || %s WHERE id = %s;",
                    (f"\n[nextdoor auto-reply sent {time.strftime('%Y-%m-%d %H:%M')} to {target}]", lead_id),
                )
            db.commit()
    except Exception as exc:
        print(f"[inbound-email] platform auto-reply failed: {exc}", flush=True)
    return {"handled": True, "lead_id": lead_id, "source": source, "company": company_key}


def _ingest(db, company_key, msgs, mailbox_from):
    """Insert inbound email comms rows. Returns match/insert/dedup counts."""
    matched = inserted = deduped = skipped = unmatched = 0
    bid_count = bids_created = 0
    bid_errors: list = []
    with db.cursor() as cur:
        _ensure_schema(cur)
        for m in msgs:
            sender = _clean_addr(m.get("from") or "")
            if not sender:
                skipped += 1
                continue
            # Nextdoor/Yelp lead notifications: extract Reply-To relay, log lead, auto-reply.
            try:
                platform = _handle_platform_lead(
                    db, company_key, sender, (m.get("reply_to") or ""), m.get("subject") or "", m.get("text") or ""
                )
                if platform.get("handled"):
                    continue
            except Exception as _pe:
                print(f"[inbound-email] platform lead handler failed: {_pe}", flush=True)
            # Bid solicitation? Parsed onto the bid board, never onto leads.
            # Wrapped because a parse failure must not stop the message being
            # recorded as comms -- losing the email itself is the worse outcome.
            try:
                if looks_like_bid_email(sender, m.get("subject") or "", m.get("to") or ""):
                    bid_count += 1
                    bid_result = ingest_bid_email(db, sender, m.get("subject") or "",
                                                  m.get("text") or "", company_key,
                                                  source={
                                                      "account_id": m.get("account_id") or "",
                                                      "folder_id": m.get("folder_id") or "",
                                                      "message_id": m.get("message_id") or "",
                                                  })
                    bids_created += bid_result.get("created", 0)
            except Exception as _be:
                bid_errors.append(str(_be)[:200])
            cur.execute(
                "SELECT id, email, name, notes, status FROM leads "
                "WHERE LOWER(email) = %s AND company = %s;",
                (_norm(sender), company_key),
            )
            lead = None if _NO_REPLY_RE.match(sender) else cur.fetchone()
            text = (m.get("text") or "").strip()
            subject = (m.get("subject") or "").strip() or "(no subject)"
            ext_id = (m.get("external_id") or "").strip() or _make_content_id(sender, subject, m.get("date") or "")
            body = subject
            if text:
                body = f"{subject}\n\n{text[:7000]}"
            cur.execute(
                "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body, external_id) "
                "VALUES ('inbound', 'email', %s, %s, %s, %s) "
                "ON CONFLICT (external_id) DO NOTHING RETURNING id;",
                (sender, mailbox_from, body[:10000], ext_id),
            )
            row = cur.fetchone()
            if not row:
                deduped += 1
                continue
            inserted += 1
            # Persist the message before touching the lead. A later lead update
            # can fail on a deadlock or a bad row; rolling that back must not
            # also lose the email itself.
            db.commit()
            # An award/loss reply is recorded as a signal for the owner to
            # confirm on the card. This never changes a bid's status by itself.
            try:
                import bid_outcome_detect
                bid_outcome_detect.scan_message(
                    db, company_key, sender, subject, text,
                    comms_log_id=row["id"])
            except Exception as _oe:
                db.rollback()
                print(f"[inbound-email] outcome scan failed: {_oe}", flush=True)
            if not lead:
                # Still recorded in comms_logs above, but there is no lead row to
                # hang the reply note on. Previously this `continue`d and the
                # message was never recorded at all.
                unmatched += 1
                db.commit()
                continue
            matched += 1
            lead_id = lead["id"]
            # Attach the inbound row to the lead. Without this the reply sits in
            # comms_logs with lead_id NULL, lead_store.recompute() finds no
            # inbound for the lead, last_inbound_at stays NULL, and the funnel's
            # Replied stage can never move -- a real reply from a real lead read
            # as "never replied".
            try:
                cur.execute("UPDATE comms_logs SET lead_id = %s WHERE id = %s;",
                            (lead_id, row["id"]))
            except Exception as exc:
                # The inbound row is already committed above; only the link is
                # lost. Roll back so the suppression/reply path does not inherit
                # an aborted transaction ("current transaction is aborted").
                db.rollback()
                print(f"[inbound-email] could not attach comms log to lead {lead_id}: {exc}", flush=True)
                continue
            cur.execute("SELECT id, email, name, notes, status, phone FROM leads WHERE id = %s;", (lead_id,))
            lead = cur.fetchone()
            notes = lead.get("notes") or ""
            stamp = time.strftime("%Y-%m-%d %H:%M")
            note = f"[reply {stamp} from {sender}] {subject}: {text[:500]}"
            notes = (notes.strip() + "\n" + note).strip() if notes else note
            notes = notes[:4000]
            # A reply is the one thing that must reach the top of the queue:
            # lifecycle only produces ACTION_RESPOND for stage 'engaged', and
            # this used to write 'contacted', so every real reply stayed in
            # "waiting"/"follow_up" and "Replied — respond" read 0 forever.
            cur.execute(
                "UPDATE leads SET notes = %s, last_reply_at = CURRENT_TIMESTAMP, "
                "status = CASE WHEN status IN ('won', 'lost', 'closed', 'cancelled', 'archived') "
                "              THEN status ELSE 'engaged' END "
                "WHERE id = %s;",
                (notes, lead_id),
            )
            # Commit the inbound row + reply note before any AI work, so a slow or
            # failing draft call can never roll the recorded reply away.
            db.commit()
            try:
                from bizstack_leads import store as lead_store
                lead_store.recompute(db, lead_id)
            except Exception as exc:
                db.rollback()
                print(f"[inbound-email] recompute failed for lead {lead_id}: {exc}", flush=True)
            # "Reply STOP" has been in every email; this is the first thing that
            # honours it. An opt-out ends every automated touch for the lead and
            # must not be answered by the reply bot.
            try:
                import followups
                if followups.is_opt_out(text):
                    followups.mark_opted_out(db, lead_id, "email", text)
                    try:
                        import zoho_sync
                        zoho_sync.on_opt_out(db, lead_id)
                    except Exception as exc:
                        db.rollback()
                        print(f"[inbound-email] zoho opt-out sync failed: {exc}", flush=True)
                    print(f"[inbound-email] lead #{lead_id} opted out", flush=True)
                    continue
            except Exception as exc:
                db.rollback()
                print(f"[inbound-email] opt-out check failed for #{lead_id}: {exc}", flush=True)
            try:
                import auto_reply
                auto_reply.ensure_lead_reply(
                    db,
                    company_key,
                    name=lead.get("name") or "",
                    phone=lead.get("phone") or "",
                    email=sender,
                    service="",
                    message=f"Previous reply: {subject}\n{text[:500]}",
                    source="inbound-email",
                    lead_id=lead_id,
                )
            except Exception as exc:
                db.rollback()
                print(f"[email-inbound] auto-reply failed for lead {lead_id}: {exc}", flush=True)
        db.commit()
    return {"matched": matched, "inserted": inserted, "deduped": deduped,
            "skipped": skipped, "unmatched": unmatched,
            "bids_seen": bid_count, "bids_created": bids_created,
            "bid_errors": bid_errors}


def _make_content_id(sender, subject, date):
    """Stable synthetic id for a message that carries none of its own.

    Used as a last-resort dedup key, so it must be derived from content rather
    than arrival time -- the same message arriving twice has to hash the same
    way or dedup fails. Prefixed `content|` so it cannot collide with the
    `gmail|`, `wh|`, or `raw|` namespaces used by the paths that do have a real
    provider id.
    """
    h = hashlib.sha1(f"{sender}|{subject}|{date}".encode("utf-8", "replace")).hexdigest()[:24]
    return f"content|{h}"


def poll_gmail_inbox(db, service: str, company_key: str, mailbox_from: str,
                     user_email: str = "", max_results: int = 25) -> dict:
    """Poll the connected Google mailbox for lead replies via the Gmail API.

    This is the primary inbound path now that mail is on Google. It reads
    `google_tokens` for a refresh token, lists unread/recent inbox messages,
    converts them to the same shape `_ingest` consumes, and lets the existing
    `external_id` dedup make re-polling harmless.

    Gmail is append-only per message id, so re-reading the same window is safe:
    duplicates are deduped on the `gmail|<id>` external_id.
    """
    import google_gmail
    import google_oauth

    owner = (user_email or os.getenv("GMAIL_OWNER", "") or os.getenv("SMTP_FROM", "")
             or "hello@bizstackperks.com").strip()
    try:
        tokens = google_oauth.get_google_tokens(service, owner)
    except Exception as exc:
        return {"error": f"token lookup failed: {exc}"}
    if not tokens or not tokens.get("refresh_token"):
        return {"error": f"no Google refresh token for {service}/{owner} — sign in with Google first"}

    # Only look at unread mail we have not already triaged. `is:unread` plus a
    # recency window keeps each poll cheap; dedup handles any overlap.
    query = os.getenv("GMAIL_INBOUND_QUERY", "in:inbox is:unread newer_than:7d")
    try:
        listing = google_gmail.list_messages(service, owner, query=query, max_results=max_results)
    except Exception as exc:
        return {"error": f"Gmail list failed: {exc}"}

    stubs = listing.get("messages") or []
    if not stubs:
        return {"matched": 0, "inserted": 0, "deduped": 0, "skipped": 0,
                "unmatched": 0, "checked": 0}

    msgs = []
    for stub in stubs:
        mid = stub.get("id")
        if not mid:
            continue
        try:
            full = google_gmail.get_message(service, owner, mid, format="full")
        except Exception as exc:
            print(f"[gmail-inbound] fetch {mid} failed: {exc}", flush=True)
            continue
        parsed = google_gmail._parse_message(full)
        reply_to = (parsed.get("reply_to") or parsed.get("reply-to") or parsed.get("replyTo") or "")
        msgs.append({
            "from": parsed.get("from") or "",
            "reply_to": reply_to,
            "to": parsed.get("to") or "",
            "subject": parsed.get("subject") or "",
            "date": parsed.get("date") or "",
            "text": parsed.get("body_text") or parsed.get("snippet") or "",
            "external_id": f"gmail|{mid}",
        })
    if not msgs:
        return {"matched": 0, "inserted": 0, "deduped": 0, "skipped": 0,
                "unmatched": 0, "checked": 0}
    result = _ingest(db, company_key, msgs, mailbox_from)
    result["checked"] = len(msgs)
    return result


def handle_webhook_payload(payload, company_key, mailbox_from):
    """Ingest a Resend-style 'email.received' array or a single object.

    Supports both the raw Resend envelope ({"type": "email.received",
    "data": {...}}) and pre-flattened dicts. Resend webhooks only carry
    metadata, so the message body is fetched from the Receiving API when
    an email_id is present (RESEND_API_KEY required); otherwise the raw
    text/html fields are used.
    """
    records = payload if isinstance(payload, list) else [payload]
    msgs = []
    for rec in records:
        if isinstance(rec, dict) and rec.get("type") == "email.received" and isinstance(rec.get("data"), dict):
            rec = rec["data"]
        if not isinstance(rec, dict):
            continue
        email_id = rec.get("email_id") or rec.get("id") or ""
        text = rec.get("text") or rec.get("html") or ""
        if email_id and not text:
            text = _resend_fetch_body(email_id)
        msgs.append({
            "from": rec.get("from") or "",
            "to": (rec.get("to") or ""),
            "subject": rec.get("subject") or "",
            "date": rec.get("created_at") or rec.get("date") or "",
            "text": text,
            # Operator precedence bug: `"wh|" + str(x) or ""` is
            # `("wh|" + str(x)) or ""`, so an id-less payload collapsed onto the
            # constant "wh|" and every later one was silently deduped away.
            "external_id": (f"wh|{email_id}" if email_id
                            else _make_content_id(rec.get("from") or "",
                                              rec.get("subject") or "",
                                              rec.get("created_at") or rec.get("date") or "")),
        })
    db = psycopg.connect(os.getenv("DATABASE_URL", ""), row_factory=dict_row)
    db.autocommit = False
    try:
        return _ingest(db, company_key, msgs, mailbox_from)
    finally:
        try:
            db.close()
        except Exception:
            pass


def _resend_fetch_body(email_id):
    """Fetch an inbound email's text body from the Resend Receiving API."""
    key = (os.getenv("RESEND_API_KEY", "") or "").strip()
    if not key or not email_id:
        return ""
    url = f"https://api.resend.com/emails/receiving/{email_id}"
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {key}",
        "User-Agent": "bizstack-inbound/1.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError, OSError) as exc:
        print(f"[email-inbound] receiving.get failed for {email_id}: {exc}", flush=True)
        return ""
    text = (data.get("text") or data.get("html") or "").strip()
    if not text:
        return ""
    if not data.get("text"):
        # HTML-only payload: strip the stylesheet blocks too, not just tags.
        text = html_text.to_text(text)
    return text[:8000]


if __name__ == "__main__":
    # One-shot poll of the Google mailbox. Polling on a schedule is the
    # construction_main._gmail_inbound_loop thread's job, gated on GMAIL_INBOUND.
    import psycopg
    from psycopg.rows import dict_row

    _company = (os.getenv("INBOUND_COMPANY_KEY", "") or "").strip() or "construction"
    _mailbox = (os.getenv("SMTP_FROM", "") or "").strip() or "hello@bizstackperks.com"
    with psycopg.connect(os.getenv("DATABASE_URL", ""), row_factory=dict_row) as _db:
        _db.autocommit = False
        print(json.dumps(poll_gmail_inbox(_db, _company, _company, _mailbox)), flush=True)

# --- Bids by email -----------------------------------------------------------
# A general contractor emailing an addendum, an RFI response, or a new
# solicitation should land on the bid board, not in the lead pipeline. A GC is
# not a customer, so nothing here may create a leads row -- that is what fires
# the auto-reply and the outbound voice agent.
#
# Reuses the same parse the paste box uses (bid_sources.parse_pasted) so an
# email and a pasted CSV produce identical rows.

# Markers that an inbound email is about a solicitation rather than a customer.
_BID_SUBJECT_HINTS = (
    "bid", "rfp", "rfq", "solicitation", "addendum", "addenda", "rfi",
    "invitation to bid", "invitation to bid?", "scope", "takeoff",
    "proposal due", "due date", "draw", "submittal", "prequalification",
)

# Only senders that look like a trade partner get auto-parsed. Without this
# any customer email mentioning "scope" would spawn a phantom bid.
_BID_SENDER_HINTS = (
    "estimating", "estimator", "bids", "procurement", "purchasing", "contracts",
    "gmail.com",  # placeholder replaced by real list below
)
# Deliberately NOT a generic domain match: a GC's own email domain is
# unknown, so this is configured, not guessed.
BIDS_INBOX_ENABLED = os.getenv("BIDS_INBOX_ENABLED", "").strip().lower() in ("1", "true", "yes")
BIDS_INBOX_SENDERS = tuple(
    s.strip().lower() for s in os.getenv("BIDS_INBOX_SENDERS", "").split(",") if s.strip()
)


def looks_like_bid_email(sender: str, subject: str, to: str = "") -> bool:
    """True when this inbound email should be parsed onto the bid board.

    Two ways in, either sufficient:
      - the subject says it is a solicitation, AND
      - the sender is on the configured partner list.

    Requiring both is deliberate. Subject keywords alone would turn every
    customer email containing the word "scope" into a bid; a sender allowlist
    alone would miss a GC who mails from an unfamiliar domain. Together they
    are conservative, and a missed bid is recoverable while a phantom one
    pollutes the pipeline.
    """
    if not BIDS_INBOX_ENABLED:
        return False
    s = (subject or "").lower()
    if not any(h in s for h in _BID_SUBJECT_HINTS):
        return False
    if not BIDS_INBOX_SENDERS:
        return False
    sender_l = (sender or "").lower()
    return any(d in sender_l for d in BIDS_INBOX_SENDERS)


def _sender_domain(sender: str) -> str:
    """The mailbox domain, used to keep two boards' senders apart."""
    addr = (parseaddr(sender or "")[1] or sender or "").strip().lower()
    return addr.rsplit("@", 1)[-1] if "@" in addr else ""


def _email_reference(name: str, domain: str) -> str:
    """Stable dedupe key for an email that carries no solicitation number.

    The board's unique index is (company, reference, trade). A BuildingConnected
    invite names neither, so without this every invite shared the ("","") key
    and folded unrelated projects onto whichever bid was created first. Hashing
    the project name plus the sender domain keeps one row per project and stops
    a BidPrime digest from ever matching a BuildingConnected invite.
    """
    key = re.sub(r"[^a-z0-9]+", "", (name or "").lower())
    digest = hashlib.sha1(f"{domain}:{key}".encode("utf-8")).hexdigest()[:16]
    return f"email:{domain}:{digest}"[:120]


def ingest_bid_email(conn, sender: str, subject: str, text: str,
                     company_key: str = "construction",
                     source: dict | None = None) -> dict:
    """Parse a solicitation email into bid rows. Never touches leads.

    `source` carries the mailbox coordinates of the message (account/folder/
    message id). It is recorded against every bid the email produced so the card
    can pull the attached paperwork and drawings later, on demand.
    """
    import bid_notes
    import bid_opportunities
    import bid_sources

    body = f"{subject}\n\n{text or ''}".strip()
    rows, note = bid_sources.parse_pasted(body)
    if not rows:
        # Nothing structured to extract. Do not invent a bid: a row with a
        # guessed name is worse than nothing, and the full email is already
        # preserved verbatim in comms_logs by _ingest.
        return {"created": 0, "updated": 0, "note": note or "nothing structured"}

    # Two things must be true before the row reaches the board:
    #   1. it has a dedupe key of its own, or unrelated emails will collide on
    #      the empty (reference, trade) pair and overwrite each other;
    #   2. its notes carry no encoded zero-width padding from the email HTML.
    domain = _sender_domain(sender)
    for row in rows:
        if not str(row.get("reference") or "").strip():
            row["reference"] = _email_reference(row.get("name"), domain)
        if row.get("notes"):
            row["notes"] = bid_notes.sanitize(row["notes"])

    res = bid_opportunities.upsert_pulled(conn, rows, company_key)
    source = source or {}
    if source.get("message_id"):
        for bid_id in res.get("ids") or []:
            try:
                bid_opportunities.remember_source_email(
                    conn, bid_id, company_key,
                    account_id=source.get("account_id") or "",
                    folder_id=source.get("folder_id") or "",
                    message_id=source.get("message_id") or "",
                    sender=sender, subject=subject)
            except Exception as exc:
                print(f"[bid-email] could not link email to bid {bid_id}: {exc}", flush=True)

    # The note belongs to the bids this email produced. The old query appended
    # it to the newest N bids, which is how a BidPrime digest ended up printed
    # on an unrelated BuildingConnected invitation. `ids` is the list the upsert
    # actually touched.
    ids = [bid_id for bid_id in (res.get("ids") or []) if bid_id]
    marker = bid_notes.sanitize(
        f"--- from email {sender}: {subject[:200]} ---")
    if ids:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE bid_opportunities SET notes = COALESCE(notes,'') || %s "
                "WHERE company = %s AND id = ANY(%s) "
                "AND strpos(COALESCE(notes,''), %s) = 0",
                (f"\n\n{marker}", company_key, ids, marker))
    conn.commit()
    return {**res, "note": note}


def _make_ext_id(sender, subject, date):
    h = hashlib.sha1(f"{sender}|{subject}|{date}".encode("utf-8", "replace")).hexdigest()[:24]
    return f"imap|{h}"


def _fetch_imap_messages(host, user, password, ssl_flag=True, port=993):
    msgs = []
    if ssl_flag:
        M = imaplib.IMAP4_SSL(host, int(port or 993), timeout=30)
    else:
        M = imaplib.IMAP4(host, int(port or 143), timeout=30)
    try:
        M.login(user, password)
        M.select("INBOX")
        typ, data = M.search(None, "UNSEEN")
        ids = (data[0] or b"").split()
        for b in ids[-200:]:
            raw_id = b.decode("ascii") or "0"
            t, mdata = M.fetch(raw_id, "(RFC822)")
            if not mdata or not mdata[0] or not isinstance(mdata[0], tuple):
                continue
            msg = BytesParser().parsebytes(mdata[0][1])
            mid = msg.get("Message-ID") or ""
            ext = ("raw|" + mid) if mid else _make_ext_id(
                msg.get("From") or "", msg.get("Subject") or "", msg.get("Date") or "")
            msgs.append({
                "from": msg.get("From") or "",
                "reply_to": (msg.get("Reply-To") or msg.get("Reply-to") or ""),
                "to": msg.get("To") or "",
                "subject": _subject_header(msg.get("Subject")),
                "date": msg.get("Date") or "",
                "text": _body_text(msg),
                "external_id": ext,
            })
    finally:
        try:
            M.logout()
        except Exception:
            pass
    return msgs


def poll_inbox():
    """Poll configured IMAP mailbox once for lead replies."""
    host = (os.getenv("INBOUND_IMAP_HOST", "") or os.getenv("IMAP_HOST", "") or "").strip() or "imappro.zoho.com"
    port = int(os.getenv("INBOUND_IMAP_PORT", "") or os.getenv("IMAP_PORT", "") or "993")
    user = (os.getenv("INBOUND_IMAP_USER", "") or os.getenv("IMAP_USER", "") or os.getenv("SMTP_USER", "") or "").strip()
    password = (os.getenv("INBOUND_IMAP_PASS", "") or os.getenv("IMAP_PASS", "") or os.getenv("SMTP_PASS", "") or "").strip()
    company_key = (os.getenv("INBOUND_COMPANY_KEY", "") or "").strip() or "construction"
    mailbox_from = (os.getenv("SMTP_FROM", "") or user or "hello@bizstackperks.com").strip()
    if not user or not password:
        return {"error": "no IMAP_USER/IMAP_PASS configured - polling disabled"}
    msgs = _fetch_imap_messages(host, user, password, ssl_flag=True, port=port)
    db = psycopg.connect(os.getenv("DATABASE_URL", ""), row_factory=dict_row)
    db.autocommit = False
    try:
        result = _ingest(db, company_key, msgs, mailbox_from)
    finally:
        try:
            db.close()
        except Exception:
            pass
    result["checked"] = len(msgs)
    return result


def poll_loop():
    """Daemon loop. Runs every INBOUND_POLL_SECONDS while INBOUND_POLL is on."""
    user = (os.getenv("INBOUND_IMAP_USER", "") or os.getenv("IMAP_USER", "") or os.getenv("SMTP_USER", "") or "").strip()
    password = (os.getenv("INBOUND_IMAP_PASS", "") or os.getenv("IMAP_PASS", "") or os.getenv("SMTP_PASS", "") or "").strip()
    if not user or not password:
        print("[inbound-email] INBOUND_POLL=on but IMAP_USER/IMAP_PASS not set - not polling", flush=True)
        return
    try:
        interval = max(30, int(os.getenv("INBOUND_POLL_SECONDS", "180") or 180))
    except Exception:
        interval = 180
    print(f"[inbound-email] imap poller started (every {interval}s)", flush=True)
    while True:
        try:
            result = poll_inbox()
            if result.get("error"):
                print(f"[inbound-email] poll: {result['error']}", flush=True)
            elif result.get("inserted") or result.get("matched"):
                print(f"[inbound-email] {result}", flush=True)
        except Exception as exc:
            print(f"[inbound-email] poll error: {exc}", flush=True)
        time.sleep(interval)
