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

from pathlib import Path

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


def test_force_still_runs_after_the_guard_is_set(monkeypatch):
    """Boot must be able to force the migration a deploy's new columns need."""
    monkeypatch.setattr(bid_costing, "_SCHEMA_READY", True)
    monkeypatch.setattr(bid_costing, "_table_exists", lambda conn, name: True)
    log = []
    bid_costing.ensure_accounting_schema(_RecordingConn(log), force=True)
    assert log, "force=True must not be skipped by the once-per-process guard"

    monkeypatch.setattr(bid_opportunities, "_SCHEMA_READY", True)
    log = []
    bid_opportunities.ensure_schema(_RecordingConn(log), force=True)
    assert log, "force=True must not be skipped by the once-per-process guard"


def test_lifespan_forces_both_bid_schema_migrations():
    source = (Path(__file__).resolve().parent / "construction_main.py").read_text(
        encoding="utf-8")
    assert "bid_opportunities.ensure_schema(conn, force=True)" in source
    assert "bid_costing.ensure_accounting_schema(conn, force=True)" in source
