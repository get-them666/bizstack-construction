"""Bid housekeeping: clear expired unbid work and prompt on aging submissions.

Two jobs, deliberately separated from the board's read path:

  * An unsubmitted bid (`new` / `drafting`) whose due date has passed can no
    longer be bid. It is archived — `archived_at` set, row kept — so the active
    board stops showing work that is already lost to time. Sent and shortlist
    bids are never archived here: the date belongs to the GC once the package
    is in.

  * A submitted bid past due by the reminder window is recorded once per window
    in `bid_autopilot_log` (kind `status_reminder`). Nothing is emailed from
    this loop; the board surfaces the aging row and the owner sends the
    check-in.

`BID_EXPIRY_AUTO` is **off by default**. A deploy must not rewrite the board
before the owner has approved the one-off cleanup; turn it on with
`BID_EXPIRY_AUTO=1` once the existing rows have been reviewed.
`DISABLE_BID_EXPIRY=1` stops even that. `BID_EXPIRY_GRACE_DAYS` (default 1) and
`BID_STATUS_REMINDER_DAYS` (default 7) tune the windows.
"""
from __future__ import annotations

import logging
import os
import threading
import time

import psycopg
from psycopg.rows import dict_row

import bid_opportunities

log = logging.getLogger("bid_housekeeping")

COMPANY = "construction"


def _flag(name: str, default: bool = False) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def auto_enabled() -> bool:
    return _flag("BID_EXPIRY_AUTO", False)


def disabled() -> bool:
    return _flag("DISABLE_BID_EXPIRY", False)


def reminder_days() -> int:
    try:
        return max(1, int(os.getenv("BID_STATUS_REMINDER_DAYS") or 7))
    except (TypeError, ValueError):
        return 7


def active() -> bool:
    return auto_enabled() and not disabled()


def _log_reminders(db, aging: list[dict]) -> int:
    """One reminder per bid per window. Never sends anything."""
    if not aging:
        return 0
    try:
        import bid_autopilot
        bid_autopilot.ensure_schema(db)
    except Exception as exc:  # noqa: BLE001
        log.warning("could not ensure the reminder table: %s", exc)
        return 0
    written = 0
    with db.cursor() as cur:
        for bid in aging:
            cur.execute(
                "SELECT 1 FROM bid_autopilot_log "
                " WHERE bid_id = %s AND kind = 'status_reminder' "
                "   AND ran_at > now() - (%s::text || ' days')::interval "
                " LIMIT 1",
                (bid["id"], reminder_days()))
            if cur.fetchone():
                continue
            cur.execute(
                "INSERT INTO bid_autopilot_log (bid_id, kind, ok, note) "
                "VALUES (%s, 'status_reminder', TRUE, %s)",
                (bid["id"], f"Submitted, due {bid.get('due_date')}; no outcome yet"))
            written += 1
    db.commit()
    return written


def run_once(db=None, dry_run: bool = False) -> dict:
    """One pass. Never raises; returns a summary."""
    summary = {"archived": 0, "would_archive": 0, "aging": 0,
               "reminders": 0, "skipped": ""}
    if disabled():
        summary["skipped"] = "DISABLE_BID_EXPIRY is set"
        return summary
    if not auto_enabled():
        summary["skipped"] = "BID_EXPIRY_AUTO is off"
        return summary

    own = db is None
    if own:
        url = (os.getenv("DATABASE_URL") or "").strip()
        if not url:
            summary["skipped"] = "DATABASE_URL is not set"
            return summary
        db = psycopg.connect(url, row_factory=dict_row)
    try:
        result = bid_opportunities.archive_expired_unsubmitted(
            db, COMPANY, bid_opportunities.expiry_grace_days(), dry_run=dry_run)
        summary["would_archive"] = result["count"]
        summary["archived"] = result["archived"]
        aging = bid_opportunities.aging_submitted(db, COMPANY, reminder_days())
        summary["aging"] = len(aging)
        if not dry_run:
            summary["reminders"] = _log_reminders(db, aging)
    except Exception as exc:  # noqa: BLE001
        summary["skipped"] = f"error: {exc}"
        log.exception("bid housekeeping failed")
    finally:
        if own and db is not None:
            db.close()
    return summary


def start(interval_seconds: int = 3600) -> threading.Thread:
    def _loop():
        time.sleep(120)  # let startup DDL and the other threads settle
        while True:
            try:
                summary = run_once()
                if summary.get("archived") or summary.get("reminders"):
                    log.info("bid housekeeping: %s", summary)
            except Exception:  # noqa: BLE001
                log.exception("bid housekeeping loop error")
            time.sleep(interval_seconds)

    thread = threading.Thread(target=_loop, daemon=True, name="bid-housekeeping")
    thread.start()
    return thread
