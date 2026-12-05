"""Fire-all releases the whole queue from one click, one email at a time.

The owner's button used to send at most FIRE_ALL_MAX (10) drafts inline, which
made a 200-lead queue a 20-click job and held the HTTP request open for every
transport timeout. The click now starts a background sweep: one draft at a
time, FIRE_ALL_GAP_SECONDS (20s) apart, until the queue is empty.

No network and no database: transports and cursors are stubs.
"""

import time

import pytest

import auto_reply


class _Cur:
    def __init__(self, ids):
        self.ids = ids
        self.rows = []
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        if "SELECT id FROM leads" in sql:
            self.rows = [{"id": i} for i in self.ids]
        else:
            self.rows = []

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return None


class _Db:
    def __init__(self, ids):
        self._cur = _Cur(ids)

    def cursor(self):
        return self._cur

    def commit(self):
        pass

    def rollback(self):
        pass


def _attempt(channel, *, transport, ok=False, why=""):
    return {"channel": channel, "ok": ok, "transport": transport, "why": why}


def _sent_email(lead_id):
    return {"sent": True, "channel": "email",
            "attempts": [_attempt("email", transport=False, ok=True)]}


@pytest.fixture(autouse=True)
def _fast_gap_and_clean_state(monkeypatch):
    """No real sleeping, and no sweep state leaking between tests."""
    monkeypatch.setenv("FIRE_ALL_GAP_SECONDS", "0")
    with auto_reply._FIRE_ALL_LOCK:
        auto_reply._FIRE_ALL_STATE.update({
            "running": False, "company": None, "started_at": None,
            "finished_at": None, "pending": 0, "attempted": 0, "sent": 0,
            "skipped": 0, "reasons": {}, "error": "", "result": None,
        })
    yield
    # Let any sweep started by the test finish before the next one runs.
    deadline = time.time() + 5
    while time.time() < deadline:
        with auto_reply._FIRE_ALL_LOCK:
            if not auto_reply._FIRE_ALL_STATE["running"]:
                break
        time.sleep(0.01)


def test_uncapped_sweep_attempts_the_whole_queue(monkeypatch):
    """The click must drain the queue, not stop at FIRE_ALL_MAX."""
    attempted = []

    def fake_fire(db, company_key, lead_id, *, force=False, skip_channels=None):
        attempted.append(lead_id)
        return _sent_email(lead_id)

    monkeypatch.setattr(auto_reply, "fire_lead_draft", fake_fire)
    ids = list(range(1, 31))

    result = auto_reply.fire_all_drafts(_Db(ids), "construction", limit=0)

    assert result["pending"] == 30
    assert result["attempted"] == 30, "one click must reach every queued draft"
    assert result["sent"] == 30
    assert result["capped"] is False


def test_default_limit_still_caps_a_bare_call(monkeypatch):
    """Existing callers keep the per-click cap unless they ask for the queue."""
    monkeypatch.setenv("FIRE_ALL_MAX", "10")
    monkeypatch.setattr(auto_reply, "fire_lead_draft",
                        lambda db, ck, lid, **kw: _sent_email(lid))

    result = auto_reply.fire_all_drafts(_Db(list(range(1, 31))), "construction")

    assert result["attempted"] == 10
    assert result["capped"] is True


def test_gap_defaults_to_the_configured_pace(monkeypatch):
    monkeypatch.setenv("FIRE_ALL_GAP_SECONDS", "20")
    assert auto_reply._fire_all_gap() == 20

    monkeypatch.setenv("FIRE_ALL_GAP_SECONDS", "nonsense")
    monkeypatch.setenv("OUTREACH_MIN_GAP_SECONDS", "2")
    assert auto_reply._fire_all_gap() == 2, "a bad value falls back, never unbounded"


def test_sweep_paces_between_sends(monkeypatch):
    """Each send is followed by the configured gap, never a burst."""
    monkeypatch.setenv("FIRE_ALL_GAP_SECONDS", "7")
    sleeps = []
    monkeypatch.setattr(auto_reply.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(auto_reply, "fire_lead_draft",
                        lambda db, ck, lid, **kw: _sent_email(lid))

    auto_reply.fire_all_drafts(_Db([1, 2, 3]), "construction", limit=0)

    assert sleeps == [7.0, 7.0, 7.0], "a 7s pause after every send, not a burst"


def test_progress_callback_cannot_stop_the_sweep(monkeypatch):
    monkeypatch.setattr(auto_reply, "fire_lead_draft",
                        lambda db, ck, lid, **kw: _sent_email(lid))

    def explode(_update):
        raise RuntimeError("reporter blew up")

    result = auto_reply.fire_all_drafts(_Db([1, 2, 3]), "construction",
                                        limit=0, on_progress=explode)

    assert result["sent"] == 3


def test_second_click_is_refused_while_a_sweep_runs(monkeypatch):
    """Two clicks must not put two senders on the same queue."""
    release = {"go": False}

    def slow_fire(db, company_key, lead_id, *, force=False, skip_channels=None):
        while not release["go"]:
            time.sleep(0.01)
        return _sent_email(lead_id)

    monkeypatch.setattr(auto_reply, "fire_lead_draft", slow_fire)

    started, status = auto_reply.start_fire_all("construction", lambda: _Db([1, 2]))
    assert started is True
    assert status["running"] is True

    started_again, again = auto_reply.start_fire_all("construction", lambda: _Db([1, 2]))
    assert started_again is False
    assert again["running"] is True

    release["go"] = True
    deadline = time.time() + 5
    while time.time() < deadline:
        if not auto_reply.fire_all_status()["running"]:
            break
        time.sleep(0.01)

    final = auto_reply.fire_all_status()
    assert final["running"] is False
    assert final["sent"] == 2
    assert final["finished_at"]


def test_sweep_survives_a_dead_connection_factory(monkeypatch):
    """A failed sweep must clear the running flag and report the error."""
    def no_db():
        raise RuntimeError("db down")

    started, _ = auto_reply.start_fire_all("construction", no_db)
    assert started is True

    deadline = time.time() + 5
    while time.time() < deadline:
        status = auto_reply.fire_all_status()
        if not status["running"]:
            break
        time.sleep(0.01)

    status = auto_reply.fire_all_status()
    assert status["running"] is False
    assert "db down" in status["error"]


def test_background_sweep_reports_progress(monkeypatch):
    seen = []

    def fake_fire(db, company_key, lead_id, *, force=False, skip_channels=None):
        return _sent_email(lead_id)

    monkeypatch.setattr(auto_reply, "fire_lead_draft", fake_fire)
    original = auto_reply.fire_all_status

    auto_reply.start_fire_all("construction", lambda: _Db([1, 2, 3]))

    deadline = time.time() + 5
    while time.time() < deadline:
        status = auto_reply.fire_all_status()
        seen.append(status)
        if not status["running"]:
            break
        time.sleep(0.01)

    assert original()["sent"] == 3
    assert any(s["attempted"] >= 1 for s in seen), "progress must be visible while it runs"


def test_review_header_never_becomes_the_subject():
    """_stage_draft writes a review header as line 1; line 1 is the subject.

    Before the fix the marker -- including the recipient's address -- shipped
    as the subject line of the email.
    """
    raw = ("[BOT DRAFT REPLY – email, not sent] To: customer@example.com\n"
           "Hello from BuildStack Construction\n\nHi Test,")
    cleaned = auto_reply._strip_draft_header(raw)

    assert cleaned.splitlines()[0] == "Hello from BuildStack Construction"
    assert "customer@example.com" not in cleaned


def test_text_review_header_is_stripped_too():
    raw = "[BOT DRAFT REPLY – text, not sent] To: +15555550100\nHi Test, quick note"
    assert auto_reply._strip_draft_header(raw).startswith("Hi Test")


def test_plain_draft_is_left_alone():
    raw = "Hello from BuildStack Construction\n\nHi Test,"
    assert auto_reply._strip_draft_header(raw) == raw
