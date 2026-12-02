"""Regression: bid schema DDL must run once per process, not per request.

Both ``bid_opportunities.ensure_schema`` and
``bid_costing.ensure_accounting_schema`` are called from live request handlers
(``/bids``, ``/bids/{id}``, uploads, takeoff) as well as from startup. Re-running
their ALTER TABLEs on live traffic takes an ACCESS EXCLUSIVE lock; one slow read
transaction is then enough to queue every later query behind it. On 2026-12-02
that froze the whole event loop and the site stopped answering, static files
included.

These tests fail without the ``_SCHEMA_READY`` guard because the repeat call
reaches for the connection and hits ``_ExplodingConn``.
"""
from __future__ import annotations

import bid_costing
import bid_opportunities


class _RecordingCursor:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.log.append(sql)

    def fetchone(self):
        return {"t": True}


class _RecordingConn:
    def __init__(self, log):
        self.log = log

    def cursor(self):
        return _RecordingCursor(self.log)

    def commit(self):
        self.log.append("COMMIT")


class _ExplodingConn:
    """Fails the test if a repeat call touches the connection at all."""

    def __getattr__(self, name):
        raise AssertionError(
            f"schema DDL touched the live connection on a repeat call: .{name}"
        )


def test_accounting_schema_runs_once(monkeypatch):
    monkeypatch.setattr(bid_costing, "_SCHEMA_READY", False)
    # The projects table is owned by construction_main's startup block; pretend
    # it exists so the conditional FK branch is exercised without a database.
    monkeypatch.setattr(bid_costing, "_table_exists", lambda conn, name: True)

    log = []
    bid_costing.ensure_accounting_schema(_RecordingConn(log))
    assert log, "first call must run the DDL"
    assert bid_costing._SCHEMA_READY is True

    before = len(log)
    bid_costing.ensure_accounting_schema(_ExplodingConn())
    assert len(log) == before, "repeat call must not issue any SQL"


def test_bid_schema_runs_once(monkeypatch):
    monkeypatch.setattr(bid_opportunities, "_SCHEMA_READY", False)

    log = []
    bid_opportunities.ensure_schema(_RecordingConn(log))
    assert log, "first call must run the DDL"
    assert bid_opportunities._SCHEMA_READY is True

    before = len(log)
    bid_opportunities.ensure_schema(_ExplodingConn())
    assert len(log) == before, "repeat call must not issue any SQL"
