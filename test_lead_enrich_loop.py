"""The daily enrichment autopilot spends only what it is allowed to.

    python3 -m pytest test_lead_enrich_loop.py -v

What this pins, and why each one costs real money if it drifts:

  - the kill switch parses the string "false" as OFF, not ON
  - the once-per-day marker is consulted before any provider is reached
  - Skip Sherpa is never called without a full ZIP (a billed wrong-door match)
  - the PDL step is gone from the waterfall (that account is not in use)
  - a gained contact stages a draft and nothing else -- never a send

No network and no database: providers and cursors are stubs.
"""

import os

import pytest

import data_enrichment
import lead_enrich_loop as loop


class _Cur:
    def __init__(self, rows=None, one=None):
        self.rows = rows or []
        self.one = one
        self.executed = []
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.one


class _Db:
    def __init__(self, cursor=None):
        self._cur = cursor or _Cur()
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return self._cur

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass


# --- flags and caps ---------------------------------------------------------

def test_string_false_does_not_disable(monkeypatch):
    """An unset flag can arrive as 'false'. Bare truthiness would read that
    as ON and the autopilot would never start -- the exact bug test_flag_semantics
    exists for elsewhere."""
    monkeypatch.setenv("DISABLE_LEAD_ENRICH", "false")
    assert loop._env_flag("DISABLE_LEAD_ENRICH") is False
    monkeypatch.setenv("DISABLE_LEAD_ENRICH", "true")
    assert loop._env_flag("DISABLE_LEAD_ENRICH") is True
    monkeypatch.setenv("DISABLE_LEAD_ENRICH", "1")
    assert loop._env_flag("DISABLE_LEAD_ENRICH") is True


def test_daily_max_defaults_to_twenty_five_and_survives_garbage(monkeypatch):
    monkeypatch.delenv("LEAD_ENRICH_MAX", raising=False)
    assert loop._daily_max() == 25
    monkeypatch.setenv("LEAD_ENRICH_MAX", "garbage")
    assert loop._daily_max() == 25
    monkeypatch.setenv("LEAD_ENRICH_MAX", "0")
    assert loop._daily_max() == 0


def test_run_once_stops_on_the_kill_switch_before_touching_anything(monkeypatch):
    monkeypatch.setenv("DISABLE_LEAD_ENRICH", "true")
    result = loop.run_once(db=_Db())
    assert result["examined"] == 0
    assert "DISABLE_LEAD_ENRICH" in result["skipped"]


def test_run_once_stops_when_cap_is_zero(monkeypatch):
    monkeypatch.delenv("DISABLE_LEAD_ENRICH", raising=False)
    monkeypatch.setenv("LEAD_ENRICH_MAX", "0")
    result = loop.run_once(db=_Db())
    assert result["examined"] == 0
    assert "0" in result["skipped"]


def test_already_ran_today_short_circuits_before_any_lookup():
    """The marker is read (and spending prevented) before the first provider
    call, so a redeploy mid-day cannot re-spend the cap."""
    today = loop.date.today().isoformat()
    db = _Db(cursor=_Cur(one={"value": today}))
    result = loop.run_once(db=db)
    assert result["skipped"] == "already ran today"
    assert result["examined"] == 0
    # Only the marker read ran -- no SELECT batch, no provider.
    statements = " ".join(sql for sql, _ in db._cur.executed)
    assert "FROM leads" not in statements


def test_force_bypasses_the_daily_marker(monkeypatch):
    """The owner asking by name (the Copilot's enrich_leads tool) must not be
    refused because the nightly pass already ran. force buys timing, not
    credits: the batch is still capped."""
    monkeypatch.delenv("DISABLE_LEAD_ENRICH", raising=False)
    today = loop.date.today().isoformat()
    db = _Db(cursor=_Cur(one={"value": today}, rows=[]))
    result = loop.run_once(db=db, force=True)
    assert result["skipped"] == ""
    statements = " ".join(sql for sql, _ in db._cur.executed)
    assert "FROM leads" in statements


def test_limit_overrides_the_daily_cap_and_clamps(monkeypatch):
    """A model-supplied 1000 must not become a 1000-credit bill; 0 must not
    mean 'skip the batch cursor entirely' either."""
    monkeypatch.delenv("DISABLE_LEAD_ENRICH", raising=False)
    db = _Db(cursor=_Cur(rows=[]))
    loop.run_once(db=db, force=True, limit=1000)
    # The batch query, not just any statement that reads leads: the ZIP backfill
    # also selects FROM leads, and matching it would assert on the wrong cap.
    selects = [p for sql, p in db._cur.executed
               if "FROM leads" in sql and "ORDER BY id DESC LIMIT" in sql]
    assert selects and selects[0][-1] == 25

    db = _Db(cursor=_Cur(rows=[]))
    loop.run_once(db=db, force=True, limit=0)
    selects = [p for sql, p in db._cur.executed
               if "FROM leads" in sql and "ORDER BY id DESC LIMIT" in sql]
    assert selects and selects[0][-1] == 1


def test_select_batch_never_queries_at_zero(monkeypatch):
    class _BoomDb(_Db):
        def cursor(self):
            raise AssertionError("limit 0 must not open a cursor")

    assert loop.select_batch(_BoomDb(), 0) == []


def test_select_batch_orders_newest_first_and_filters_unreachable():
    db = _Db(cursor=_Cur(rows=[]))
    loop.select_batch(db, 5)
    sql, params = db._cur.executed[0]
    assert "ORDER BY id DESC" in sql
    assert "@lead.local" in sql
    assert "LIMIT %s" in sql
    assert params[-1] == 5
    dead = ("cancelled", "canceled", "closed", "lost", "won", "archived")
    social = ()
    assert params[:-1] == dead + social


def test_select_email_ready_only_takes_unemailed_contacts():
    """The free lane: a real email, no staged draft, and no prior outbound
    email to that address. The NOT EXISTS clause is what keeps the first-touch
    copy honest instead of re-mailing the one cold email a lead already got."""
    db = _Db(cursor=_Cur(rows=[]))
    loop.select_email_ready(db, 5)
    sql, params = db._cur.executed[0]
    assert "@lead.local" in sql
    assert "NOT EXISTS" in sql
    assert "cl.channel = 'email'" in sql
    assert "draft_reply" in sql
    assert params[-1] == 5


def test_zero_credit_pass_still_sends_a_lead_that_already_has_an_email(monkeypatch):
    """Tracerfy 402 must not hold back outreach we can already address.

    A lead with a valid email is staged and fired before the paid waterfall is
    touched. Once the first lookup reports an empty balance, every later lookup
    in that pass is skipped -- but the email-ready lead has already gone out.
    """
    monkeypatch.setenv("DISABLE_LEAD_ENRICH", "false")
    monkeypatch.setenv("LEAD_AUTO_SEND", "1")
    monkeypatch.delenv("LEAD_ENRICH_MAX", raising=False)

    ready = {
        "id": 901, "name": "Ready Lead", "email": "ready@example.com",
        "phone": "", "address": "1 READY RD, Norfolk, VA 23510",
        "source": "permit_finder", "status": "new", "draft_reply": None,
    }
    stale = [
        {"id": 902, "name": "Stale One", "email": "", "phone": "",
         "address": "2 STALE RD, Norfolk, VA 23510",
         "source": "permit_finder", "status": "new", "draft_reply": None},
        {"id": 903, "name": "Stale Two", "email": "", "phone": "",
         "address": "3 STALE RD, Norfolk, VA 23510",
         "source": "permit_finder", "status": "new", "draft_reply": None},
    ]

    class _SmartCur:
        def __init__(self):
            self.rows = []
            self.rowcount = 1

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            self.rowcount = 1
            if "CREATE TABLE IF NOT EXISTS app_settings" in sql:
                self.rows = []
            elif "SELECT value FROM app_settings" in sql:
                self.rows = [{"value": None}]
            elif "cl.channel = 'email'" in sql and "NOT EXISTS" in sql:
                self.rows = [ready]
            elif "FROM leads" in sql and "ORDER BY id DESC LIMIT" in sql:
                self.rows = stale
            else:
                self.rows = []

        def fetchall(self):
            return self.rows

        def fetchone(self):
            return self.rows[0] if self.rows else None

    class _SmartDb:
        def __init__(self):
            self._cur = _SmartCur()

        def cursor(self):
            return self._cur

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    import skiptrace_service
    monkeypatch.setattr(skiptrace_service, "backfill_lead_zips",
                        lambda *a, **k: {"resolved": 0, "examined": 0})

    lookups = []

    def _quota(*a, **k):
        lookups.append(a[1] if len(a) > 1 else "?")
        return {"name": "", "email": "", "phone": "",
                "steps": ["skip_sherpa: Tracerfy is out of lookup credits (402)."]}

    monkeypatch.setattr(loop.data_enrichment, "lookup_address", _quota)
    monkeypatch.setattr(loop, "record_health", lambda *a, **k: None)

    fired = []

    def _fire(db, company_key, lead_id):
        fired.append(lead_id)
        return {"sent": True}

    monkeypatch.setattr(loop.auto_reply, "_review_mode", lambda: False)
    monkeypatch.setattr(loop.auto_reply, "fire_lead_draft", _fire)

    result = loop.run_once(db=_SmartDb(), force=True)

    assert result["ready"] == 1, "the email-ready lead is examined without a lookup"
    assert result["drafts"] == 1
    assert result["sent"] == 1
    assert fired == [901], "the existing-email lead is sent despite 0 credits"
    # One lookup hits the 402; the second address is skipped instead of paying
    # for the same known failure again.
    assert len(lookups) == 1
    assert result["lookups_skipped"] == 1
    assert "out of credits" in result["skipped"]



# --- the waterfall ----------------------------------------------------------

def test_waterfall_never_bills_sherpa_without_a_zip(monkeypatch):
    """One credit, possibly on a neighbour's door. Refusal is the only answer."""
    calls = []

    def _boom(*a, **kw):
        calls.append(a)
        return {"found": True}

    monkeypatch.setattr(data_enrichment.skip_sherpa_service, "configured", lambda: True)
    monkeypatch.setattr(data_enrichment.skip_sherpa_service, "trace", _boom)
    monkeypatch.setattr(data_enrichment.skiptrace_service, "lookup",
                        lambda *a, **kw: {})
    # The free ZIP resolver is down too, so no ZIP can be resolved.
    import zip_lookup
    monkeypatch.setattr(zip_lookup, "lookup_zip",
                        lambda *a, **kw: (_ for _ in ()).throw(zip_lookup.ZipLookupError("offline")))

    out = data_enrichment.lookup_address(_Db(), "123 Main Street, Norfolk, VA", None)
    assert not calls, "Skip Sherpa must not be reached without a ZIP"
    assert any(s.startswith("skip_sherpa: skipped") for s in out["steps"])


def test_waterfall_uses_the_resolved_zip_key(monkeypatch):
    """parse_address returns 'zipcode'. The old code read 'zip'/'zip_code' and
    always sent an empty ZIP -- this pins the real key end to end."""
    seen = {}

    def _trace(street, city, state, zipcode):
        seen["zipcode"] = zipcode
        return {"found": True, "emails": ["a@b.com"], "preferred_phone": "+17575551212"}

    monkeypatch.setattr(data_enrichment.skip_sherpa_service, "configured", lambda: True)
    monkeypatch.setattr(data_enrichment.skip_sherpa_service, "trace", _trace)
    monkeypatch.setattr(data_enrichment.skiptrace_service, "lookup",
                        lambda *a, **kw: {})

    out = data_enrichment.lookup_address(
        _Db(), "123 Main Street, Norfolk, VA 23510", None)
    assert seen["zipcode"] == "23510"
    assert out["email"] == "a@b.com"
    assert out["phone"] == "+17575551212"


def test_pdl_is_out_of_the_waterfall():
    assert "pdl" not in data_enrichment.providers()
    assert not hasattr(data_enrichment, "enrichment")


# --- audit regressions ------------------------------------------------------

def test_select_batch_sql_has_no_empty_not_in_clause():
    db = _Db(cursor=_Cur(rows=[]))
    loop.select_batch(db, 5)
    sql, _ = db._cur.executed[0]
    assert "NOT IN ()" not in sql
    assert sql.count("NOT IN") == 1


def test_run_once_connection_failure_returns_summary_instead_of_raising(monkeypatch):
    monkeypatch.setenv("DISABLE_LEAD_ENRICH", "false")
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused/unused")

    def _boom(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(loop.psycopg, "connect", _boom)
    result = loop.run_once()
    assert result["examined"] == 0
    assert "run failed" in result["skipped"]
    assert "RuntimeError" in result["skipped"]


def test_run_once_accepts_plain_tuple_rows(monkeypatch):
    monkeypatch.setenv("DISABLE_LEAD_ENRICH", "false")

    class _TupleCur:
        def __init__(self):
            self.rows = []
            self.rowcount = 1

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            self.rowcount = 1
            if "SELECT value FROM app_settings" in sql:
                self.rows = [(None,)]
            elif "NOT EXISTS" in sql:
                self.rows = [(901, "Ready Lead", "ready@example.com", "",
                              "1 READY RD, Norfolk, VA 23510", "permit_finder",
                              "new", None)]
            elif "FROM leads" in sql and "ORDER BY id DESC LIMIT" in sql:
                self.rows = [(902, "Stale Lead", "", "",
                              "2 STALE RD, Norfolk, VA 23510", "permit_finder",
                              "new", None)]
            else:
                self.rows = []

        def fetchall(self):
            return list(self.rows)

        def fetchone(self):
            return self.rows[0] if self.rows else None

    class _TupleDb:
        def __init__(self):
            self._cur = _TupleCur()

        def cursor(self):
            return self._cur

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    import skiptrace_service
    monkeypatch.setattr(skiptrace_service, "backfill_lead_zips",
                        lambda *a, **k: {"resolved": 0, "examined": 0})
    monkeypatch.setattr(loop.data_enrichment, "lookup_address",
                        lambda *a, **k: {"name": "", "email": "", "phone": "",
                                         "steps": []})
    monkeypatch.setattr(loop, "record_health", lambda *a, **k: None)
    monkeypatch.setattr(loop.auto_reply, "_review_mode", lambda: True)

    result = loop.run_once(db=_TupleDb(), force=True)

    assert result["ready"] == 1
    assert result["examined"] == 1
    assert result["drafts"] == 1
    assert result["unchanged"] == 1
    assert result["skipped"] == ""


def test_run_once_counts_only_real_sherpa_lookups(monkeypatch):
    monkeypatch.setenv("DISABLE_LEAD_ENRICH", "false")
    monkeypatch.delenv("LEAD_ENRICH_MAX", raising=False)

    lead = {"id": 5, "name": "Test Lead", "email": "", "phone": "",
            "address": "123 Main St, Norfolk, VA", "source": "permit_finder",
            "status": "new", "draft_reply": None}

    class _Cur:
        def __init__(self):
            self.rows = []
            self.rowcount = 1

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            if "SELECT value FROM app_settings" in sql:
                self.rows = [{"value": None}]
            elif "NOT EXISTS" in sql:
                self.rows = []
            elif "FROM leads" in sql and "ORDER BY id DESC LIMIT" in sql:
                self.rows = [lead]
            else:
                self.rows = []

        def fetchall(self):
            return list(self.rows)

        def fetchone(self):
            return self.rows[0] if self.rows else None

    class _Db2(_Db):
        def __init__(self):
            super().__init__(cursor=_Cur())

    import skiptrace_service
    monkeypatch.setattr(skiptrace_service, "backfill_lead_zips",
                        lambda *a, **k: {"resolved": 0, "examined": 0})
    monkeypatch.setattr(loop, "record_health", lambda *a, **k: None)
    monkeypatch.setattr(loop.data_enrichment, "lookup_address",
                        lambda *a, **k: {"name": "", "email": "", "phone": "",
                                         "steps": ["skip_sherpa: skipped (no ZIP — never bill a guess)"]})
    skipped = loop.run_once(db=_Db2(), force=True)
    assert skipped["examined"] == 1
    assert skipped["sherpa_lookups"] == 0

    monkeypatch.setattr(loop.data_enrichment, "lookup_address",
                        lambda *a, **k: {"name": "", "email": "", "phone": "",
                                         "steps": ["skip_sherpa: no owner (not found)"],
                                         "sherpa_lookup": True})
    counted = loop.run_once(db=_Db2(), force=True)
    assert counted["sherpa_lookups"] == 1


def test_lookup_address_tolerates_empty_or_failing_trace(monkeypatch):
    monkeypatch.setattr(data_enrichment.skip_sherpa_service, "configured", lambda: True)
    monkeypatch.setattr(data_enrichment.skiptrace_service, "lookup",
                        lambda *a, **kw: {})
    monkeypatch.setattr(data_enrichment.skip_sherpa_service, "trace",
                        lambda *a, **kw: None)
    out = data_enrichment.lookup_address(
        _Db(), "123 Main Street, Norfolk, VA 23510", None)
    assert not out.get("sherpa_lookup")
    assert any("empty provider response" in s for s in out["steps"])

    def _raise(*a, **kw):
        raise RuntimeError("provider down")

    monkeypatch.setattr(data_enrichment.skip_sherpa_service, "trace", _raise)
    out = data_enrichment.lookup_address(
        _Db(), "123 Main Street, Norfolk, VA 23510", None)
    assert not out.get("sherpa_lookup")
    assert any("provider down" in s for s in out["steps"])


def test_dry_run_report_never_calls_paid_sherpa(monkeypatch):
    calls = []

    def _trace(*args, **kwargs):
        calls.append(args)
        return {"found": True, "emails": ["owner@example.com"]}

    monkeypatch.setattr(data_enrichment.skip_sherpa_service, "configured", lambda: True)
    monkeypatch.setattr(data_enrichment.skip_sherpa_service, "trace", _trace)
    monkeypatch.setattr(data_enrichment.skiptrace_service, "lookup",
                        lambda *a, **kw: {})
    lead = {
        "id": 1, "name": "Test Customer", "email": "", "phone": "",
        "address": "123 Main Street, Norfolk, VA 23510",
        "source": "permit_finder", "status": "new",
    }
    assert data_enrichment.report([lead], _Db(), commit=False) == 0
    assert calls == []

    out = data_enrichment.lookup_address(
        _Db(), "123 Main Street, Norfolk, VA 23510", None, allow_paid=False)
    assert calls == []
    assert any("dry run" in s for s in out["steps"])


def test_report_accepts_tuple_candidate_rows(monkeypatch):
    monkeypatch.setattr(data_enrichment, "lookup_address",
                        lambda db, addr, cur, allow_paid=True: {
                            "name": "", "email": "", "phone": "", "steps": []})
    row = (1, "Test Customer", "", "", "123 Main St, Norfolk, VA 23510",
           "permit_finder", "new")
    assert data_enrichment.report([row], _Db(), commit=False) == 0


# --- drafting, not sending --------------------------------------------------

def test_first_touch_draft_carries_the_business_line_only():
    subject, body = loop.first_touch_draft("Test Customer", "123 Main St")
    assert subject == loop.SUBJECT
    assert "Hi Test," in body
    assert "846-9275" in body
    # The personal mobile belongs to lending material only.
    assert "252-665-5891" not in body
    assert "2526655891" not in body
    # Sent unattended now, so it must say why we are writing and how to stop.
    assert "permit" in body.lower()
    assert "STOP" in body
    assert "Buildstack" not in body, "registered spelling is BuildStack"


def test_stage_is_an_update_that_cannot_overwrite_a_draft(handlers=None):
    """run_once only stages into an empty draft_reply. Pin the SQL guard.

    Sending: on 2026-10-29 the owner reversed the review-gated design ("the bot
    runs the show"). The loop may now send, but ONLY through
    auto_reply.fire_lead_draft -- which re-checks caps, contact policy, the
    federal block and suppression at send time -- and only outside review
    mode. It must never call a transport directly.
    """
    import inspect
    src = inspect.getsource(loop.run_once)
    assert "draft_reply IS NULL OR TRIM(draft_reply) = ''" in src
    assert "fire_lead_draft" in src, "sends go through the guardrailed fire path"
    assert "_review_mode()" in src, "review mode (LEAD_AUTO_SEND unset) must still only stage"
    assert "send_email(" not in src and "send_sms(" not in src, "never a raw transport"
