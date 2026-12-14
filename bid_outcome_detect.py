"""Detect a won/lost outcome in inbound mail and attach it to a submitted bid.

Inbound solicitations are parsed onto the board by `inbound_email`; outcomes
were only ever discovered by the owner reading the thread. This module looks
for the small set of phrases a GC actually uses ("you have not been awarded",
"awarded to another contractor", "notice to proceed") and links the message to
the bid it belongs to.

It never changes a bid's status by itself. A detection is written to
`bid_outcome_signals` and the card offers **Mark lost** / **Mark won** /
**Dismiss**, so a mis-read phrase cannot silently delete a live bid.

Matching is deliberately conservative:

  * only `sent` / `shortlist` bids are candidates — an outcome on an unbid row
    is not ours to act on;
  * a project needs a reference hit, or at least half its name tokens, or a
    matching contact address;
  * a tie between two rows with the same project name (the VEG trades, for
    example) is ambiguous and is skipped rather than guessed.
"""
from __future__ import annotations

import re

import bid_notes

# Phrases that mean the opportunity is gone. Checked before the win patterns so
# "not been awarded" can never be read as a win.
LOSS_PATTERNS = (
    r"not\s+been\s+awarded",
    r"not\s+awarded",
    r"awarded\s+to\s+another",
    r"went\s+with\s+another",
    r"not\s+selected",
    r"unsuccessful",
    r"regret\s+to\s+inform",
    r"did\s+not\s+win",
    r"another\s+contractor",
    r"no\s+longer\s+under\s+consideration",
    r"bid\s+was\s+not\s+accepted",
)

WIN_PATTERNS = (
    r"has\s+been\s+awarded\s+to",
    r"have\s+been\s+awarded",
    r"you\s+have\s+been\s+awarded",
    r"awarded\s+(?:the\s+)?project",
    r"notice\s+to\s+proceed",
    r"congratulations[^.]{0,80}\b(?:award|won|selected)\b",
)

_LOSS_RE = tuple(re.compile(p, re.I) for p in LOSS_PATTERNS)
_WIN_RE = tuple(re.compile(p, re.I) for p in WIN_PATTERNS)

# Words that appear in almost every bid name and would make every candidate
# look like a match.
_STOP = {
    "bid", "invite", "invitation", "project", "the", "and", "for", "of", "at",
    "in", "va", "nc", "inc", "llc", "co", "construction", "renovation", "new",
    "reminder", "final", "status", "update", "company", "group", "contractors",
    "contractor", "services", "service",
}


def _tokens(text) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", (text or "").lower())
            if len(t) > 2 and t not in _STOP}


def detect(text: str):
    """Return (signal, evidence) for the first decisive phrase, else None."""
    raw = text or ""
    for pattern in _LOSS_RE:
        match = pattern.search(raw)
        if match:
            return "lost", _evidence(raw, match)
    for pattern in _WIN_RE:
        match = pattern.search(raw)
        if match:
            return "won", _evidence(raw, match)
    return None


def _evidence(raw: str, match) -> str:
    start = max(0, match.start() - 80)
    end = min(len(raw), match.end() + 140)
    return bid_notes.sanitize(raw[start:end])[:300]


_SCHEMA_READY = False


def ensure_schema(conn, force: bool = False) -> None:
    global _SCHEMA_READY
    if _SCHEMA_READY and not force:
        return
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS bid_outcome_signals (
                id BIGSERIAL PRIMARY KEY,
                bid_id BIGINT NOT NULL REFERENCES bid_opportunities(id) ON DELETE CASCADE,
                company VARCHAR(40) NOT NULL DEFAULT 'construction',
                signal VARCHAR(10) NOT NULL,
                evidence TEXT,
                comms_log_id BIGINT,
                detected_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                dismissed_at TIMESTAMP WITH TIME ZONE,
                UNIQUE (bid_id, comms_log_id)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_bid_outcome_signals_bid "
                    "ON bid_outcome_signals(bid_id, detected_at DESC);")
    conn.commit()
    _SCHEMA_READY = True


def candidates(conn, company: str = "construction") -> list[dict]:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT id, name, owner, reference, contact_email
              FROM bid_opportunities
             WHERE company = %s
               AND status = ANY(%s)
               AND archived_at IS NULL
        """, (company, ["sent", "shortlist"]))
        return cur.fetchall()


def match_bid(candidates: list[dict], subject: str, body: str, sender: str):
    """The one bid this message is about, or None when weak or ambiguous."""
    text = f"{subject or ''}\n{body or ''}"
    low = text.lower()
    tokens = _tokens(text)
    sender_l = (sender or "").strip().lower()

    scored: list[tuple[int, dict]] = []
    for bid in candidates:
        score = 0
        name_tokens = _tokens(bid.get("name"))
        hits = len(name_tokens & tokens)
        if name_tokens and hits >= max(2, (len(name_tokens) + 1) // 2):
            score += 3
        elif hits >= 2:
            score += 1
        reference = (bid.get("reference") or "").strip().lower()
        if reference and len(reference) >= 3 and reference in low:
            score += 3
        email = (bid.get("contact_email") or "").strip().lower()
        if email and email == sender_l:
            score += 2
        owner_tokens = _tokens(bid.get("owner"))
        if owner_tokens and len(owner_tokens & tokens) >= 2:
            score += 1
        if score:
            scored.append((score, bid))

    if not scored:
        return None
    scored.sort(key=lambda pair: pair[0], reverse=True)
    best_score = scored[0][0]
    best = [bid for score, bid in scored if score == best_score]
    if best_score < 3 or len(best) != 1:
        return None
    return best[0]


def scan_message(conn, company: str, sender: str, subject: str, body: str,
                 comms_log_id: int | None = None, commit: bool = False):
    """Detect and record one message. Returns the signal dict or None."""
    found = detect(f"{subject or ''}\n{body or ''}")
    if not found:
        return None
    signal, evidence = found
    bid = match_bid(candidates(conn, company), subject, body, sender)
    if not bid:
        return None
    ensure_schema(conn)
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO bid_outcome_signals
                (bid_id, company, signal, evidence, comms_log_id)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (bid_id, comms_log_id) DO NOTHING
            RETURNING id
        """, (bid["id"], company, signal, evidence, comms_log_id))
        row = cur.fetchone()
    if commit:
        conn.commit()
    return {"bid_id": bid["id"], "signal": signal, "evidence": evidence,
            "comms_log_id": comms_log_id, "created": bool(row)}


def latest_for_bids(conn, company: str, bid_ids: list[int]) -> dict:
    """Newest undismissed signal per bid, for the board."""
    ids = [int(i) for i in bid_ids or [] if i]
    if not ids:
        return {}
    ensure_schema(conn)
    with conn.cursor() as cur:
        cur.execute("""
            SELECT DISTINCT ON (bid_id) bid_id, signal, evidence, detected_at
              FROM bid_outcome_signals
             WHERE company = %s AND bid_id = ANY(%s) AND dismissed_at IS NULL
             ORDER BY bid_id, detected_at DESC
        """, (company, ids))
        return {row["bid_id"]: row for row in cur.fetchall()}


def dismiss(conn, bid_id: int, company: str = "construction") -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE bid_outcome_signals SET dismissed_at = now() "
                    "WHERE bid_id = %s AND company = %s AND dismissed_at IS NULL",
                    (bid_id, company))
    conn.commit()


def backfill(conn, company: str = "construction", dry_run: bool = False,
             limit: int | None = None) -> dict:
    """Scan inbound mail that has not been examined yet. Used for the one-off."""
    ensure_schema(conn)
    sql = """
        SELECT cl.id, cl.sender, cl.message_body
          FROM comms_logs cl
         WHERE cl.direction = 'inbound' AND cl.channel = 'email'
           AND NOT EXISTS (SELECT 1 FROM bid_outcome_signals s
                            WHERE s.comms_log_id = cl.id)
         ORDER BY cl.id DESC
    """
    params: list = []
    if limit:
        sql += " LIMIT %s"
        params.append(int(limit))
    with conn.cursor() as cur:
        cur.execute(sql, params)
        messages = cur.fetchall()

    hits = []
    for msg in messages:
        body = msg.get("message_body") or ""
        subject, _, text = body.partition("\n")
        result = scan_message(conn, company, msg.get("sender") or "",
                              subject, text, comms_log_id=msg["id"], commit=False)
        if result and result.get("created"):
            hits.append(result)
    if dry_run:
        conn.rollback()
    else:
        conn.commit()
    return {"examined": len(messages), "matched": len(hits), "hits": hits}
