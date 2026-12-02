"""Regression: the due-date badge and the unbid-expiry rule.

Bids we submitted (sent / shortlist) were labelled "overdue" once the date
passed, which is wrong: the wait belongs to the GC. Only new/drafting work can
be overdue. Expired unbid rows are archived rather than deleted.
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path

import bid_opportunities

TODAY = dt.date(2026, 12, 2)
PAST = dt.date(2026, 11, 1)
SOON = dt.date(2026, 12, 5)
FUTURE = dt.date(2027, 2, 1)
ROOT = Path(__file__).resolve().parent


class _Cursor:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.log.append((sql, params))
        if sql.strip().upper().startswith("UPDATE"):
            self.rowcount = len(self.conn.rows)

    def fetchall(self):
        return list(self.conn.rows)

    def fetchone(self):
        return None


class _Conn:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.log = []
        self.commits = 0

    def cursor(self):
        return _Cursor(self)

    def commit(self):
        self.commits += 1


def test_unsubmitted_past_due_is_overdue():
    for status in ("new", "drafting"):
        due = bid_opportunities.due_state(status, PAST, TODAY)
        assert due["state"] == "overdue"
        assert "overdue" in due["label"]


def test_submitted_bids_are_never_overdue():
    for status in ("sent", "shortlist"):
        due = bid_opportunities.due_state(status, PAST, TODAY)
        assert due["state"] == "submitted"
        assert "overdue" not in due["label"]
        assert due["label"].startswith("Submitted · due")


def test_terminal_bids_are_never_overdue():
    for status in ("won", "lost", "withdrawn"):
        due = bid_opportunities.due_state(status, PAST, TODAY)
        assert due["state"] == "closed"
        assert "overdue" not in due["label"]


def test_future_and_missing_dates():
    assert bid_opportunities.due_state("new", FUTURE, TODAY)["state"] == "normal"
    assert bid_opportunities.due_state("new", SOON, TODAY)["state"] == "urgent"
    assert bid_opportunities.due_state("new", None, TODAY)["state"] == "none"


def test_board_template_does_not_recompute_overdue():
    source = (ROOT / "templates" / "construction" / "bids.html").read_text(
        encoding="utf-8")
    assert "| bid_due" in source
    assert "status not in ('won','lost','withdrawn')" not in source
    assert "· overdue" not in source  # the label comes from due_state


def test_expired_query_only_considers_unsubmitted_rows():
    conn = _Conn(rows=[{"id": 1, "name": "x", "status": "new",
                        "due_date": PAST, "source": "pull"}])
    rows = bid_opportunities.expired_unsubmitted(conn, "construction", 1)
    sql, params = conn.log[-1]
    assert "status = ANY" in sql
    assert "due_date <= CURRENT_DATE" in sql
    assert "archived_at IS NULL" in sql
    assert list(bid_opportunities.UNSUBMITTED_STATUSES) in params
    assert rows


def test_dry_run_does_not_write():
    conn = _Conn(rows=[{"id": 7, "name": "x", "status": "new",
                        "due_date": PAST, "source": "pull"}])
    result = bid_opportunities.archive_expired_unsubmitted(
        conn, "construction", 1, dry_run=True)
    assert result == {"count": 1, "archived": 0, "rows": conn.rows}
    assert not any(sql.strip().upper().startswith("UPDATE")
                   for sql, _ in conn.log)


def test_archive_updates_only_the_selected_ids():
    rows = [{"id": 7, "name": "a", "status": "new", "due_date": PAST, "source": "pull"},
            {"id": 8, "name": "b", "status": "drafting", "due_date": PAST, "source": "pull"}]
    conn = _Conn(rows=rows)
    result = bid_opportunities.archive_expired_unsubmitted(
        conn, "construction", 1, dry_run=False)
    update = [(sql, params) for sql, params in conn.log
              if sql.strip().upper().startswith("UPDATE")]
    assert result["archived"] == 2
    assert update and update[0][1] == ("construction", [7, 8])
    assert "archive_reason = 'expired_unsubmitted'" in update[0][0]
    assert "archived_at IS NULL" in update[0][0]


def test_board_queries_hide_archived_rows_by_default():
    conn = _Conn()
    bid_opportunities.list_bids(conn, "construction", limit=10)
    assert "archived_at IS NULL" in conn.log[-1][0]

    bid_opportunities.list_bids(conn, "construction", limit=10, include_archived=True)
    assert "archived_at IS NULL" not in conn.log[-1][0]


def test_active_board_hides_terminal_statuses():
    conn = _Conn()
    bid_opportunities.list_bids(conn, "construction", limit=10, exclude_terminal=True)
    sql, params = conn.log[-1]
    assert "status <> ALL" in sql
    assert list(bid_opportunities.TERMINAL_STATUSES) in params


def test_aging_only_covers_submitted_statuses():
    conn = _Conn()
    bid_opportunities.aging_submitted(conn, "construction", 7)
    sql, params = conn.log[-1]
    assert list(bid_opportunities.SUBMITTED_STATUSES) in params
    assert "due_date <= CURRENT_DATE" in sql


def test_housekeeping_is_off_until_approved(monkeypatch):
    import bid_housekeeping
    monkeypatch.delenv("BID_EXPIRY_AUTO", raising=False)
    monkeypatch.delenv("DISABLE_BID_EXPIRY", raising=False)
    summary = bid_housekeeping.run_once()
    assert summary["archived"] == 0
    assert "BID_EXPIRY_AUTO" in summary["skipped"]
