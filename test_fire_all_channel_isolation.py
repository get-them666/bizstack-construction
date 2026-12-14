"""Fire-all must isolate a dead channel instead of aborting the whole sweep.

SignalWire SMS has been down since 2026-10-21 (10DLC campaign pending) while
email works. The old batch loop counted every failure against one shared
"3 consecutive" counter, so three SMS rejections ended the click before the
queued email drafts were attempted. These tests pin one breaker per channel:
transport faults break only their own channel, while policy holds (suppression,
cadence, daily cap) never trip a breaker at all.

No network and no database: transports and cursors are stubs.
"""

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


def _no_gap(monkeypatch):
    monkeypatch.setenv("OUTREACH_MIN_GAP_SECONDS", "0")


def test_three_sms_failures_do_not_stop_queued_email_drafts(monkeypatch):
    """The exact production shape: three dead text drafts, then an email draft.

    The SMS breaker may open, but the email draft must still be attempted and
    sent in the same sweep.
    """
    _no_gap(monkeypatch)
    calls = []

    def fake_fire(db, company_key, lead_id, *, force=False, skip_channels=None):
        calls.append((lead_id, set(skip_channels or ())))
        if lead_id in (1, 2, 3):
            return {"sent": False, "why": "text transport refused",
                    "attempts": [_attempt("text", transport=True,
                                          why="text transport refused")]}
        return {"sent": True, "channel": "email",
                "attempts": [_attempt("email", transport=False, ok=True)]}

    monkeypatch.setattr(auto_reply, "fire_lead_draft", fake_fire)

    result = auto_reply.fire_all_drafts(_Db([1, 2, 3, 4]), "construction")

    assert result["sent"] == 1, "the email draft behind the SMS failures must send"
    assert result["circuit_broken"] == ["text"]
    # Every draft was attempted; the sweep never aborted globally.
    assert [c[0] for c in calls] == [1, 2, 3, 4]
    # From the fourth call on, only the broken channel was withheld.
    assert "text" in calls[3][1]


def test_email_breaker_does_not_stop_text_drafts(monkeypatch):
    """The mirror case: a dead email leg must not silence SMS."""
    _no_gap(monkeypatch)
    calls = []

    def fake_fire(db, company_key, lead_id, *, force=False, skip_channels=None):
        calls.append((lead_id, set(skip_channels or ())))
        if lead_id in (1, 2, 3):
            return {"sent": False, "why": "transport refused",
                    "attempts": [_attempt("email", transport=True,
                                          why="transport refused")]}
        return {"sent": True, "channel": "text",
                "attempts": [_attempt("text", transport=False, ok=True)]}

    monkeypatch.setattr(auto_reply, "fire_lead_draft", fake_fire)

    result = auto_reply.fire_all_drafts(_Db([1, 2, 3, 4]), "construction")

    assert result["sent"] == 1
    assert result["circuit_broken"] == ["email"]
    assert [c[0] for c in calls] == [1, 2, 3, 4]
    assert "email" in calls[3][1]


def test_rescued_email_does_not_hide_a_dead_sms_transport(monkeypatch):
    """A text refusal followed by a successful email fallback is still a text
    failure. Three of them must open the SMS breaker so later drafts stop
    paying the dead-SMS timeout before falling through to email."""
    _no_gap(monkeypatch)
    calls = []

    def fake_fire(db, company_key, lead_id, *, force=False, skip_channels=None):
        skip = set(skip_channels or ())
        calls.append((lead_id, skip))
        attempts = [_attempt("email", transport=False, ok=True)]
        if "text" not in skip:
            attempts.insert(0, _attempt("text", transport=True,
                                        why="text transport refused"))
        return {"sent": True, "channel": "email", "attempts": attempts}

    monkeypatch.setattr(auto_reply, "fire_lead_draft", fake_fire)

    result = auto_reply.fire_all_drafts(_Db([1, 2, 3, 4]), "construction")

    assert result["sent"] == 4, "email fallback delivers every draft"
    assert result["circuit_broken"] == ["text"]
    assert "text" in calls[3][1], "the fourth draft must not touch SMS again"


def test_policy_holds_never_trip_a_transport_breaker(monkeypatch):
    """A cadence hold ("contacted 3x with no reply") is not a transport fault.

    It must be reported and skipped, and the sweep must keep going for every
    remaining draft. Counting it would let exhausted leads silence healthy mail.
    """
    _no_gap(monkeypatch)
    calls = []

    def fake_fire(db, company_key, lead_id, *, force=False, skip_channels=None):
        calls.append(lead_id)
        return {"sent": False, "why": "contacted 3x with no reply — never again without a response",
                "attempts": [_attempt("email", transport=False,
                                      why="contacted 3x with no reply")]}

    monkeypatch.setattr(auto_reply, "fire_lead_draft", fake_fire)

    result = auto_reply.fire_all_drafts(_Db([1, 2, 3, 4]), "construction")

    assert result["sent"] == 0
    assert result["circuit_broken"] == []
    assert len(calls) == 4, "policy holds must not abort the sweep"
    assert any("contacted 3x" in reason for reason in result["reasons"])


def test_sweep_records_both_breakers_independently(monkeypatch):
    """Each transport fails three times; both break, and later drafts are still
    visited (then skipped inside fire_lead_draft with no healthy channel)."""
    _no_gap(monkeypatch)
    calls = []

    def fake_fire(db, company_key, lead_id, *, force=False, skip_channels=None):
        calls.append(set(skip_channels or ()))
        if lead_id <= 3:
            return {"sent": False, "why": "text transport refused",
                    "attempts": [_attempt("text", transport=True, why="refused")]}
        if lead_id <= 6:
            return {"sent": False, "why": "email transport refused",
                    "attempts": [_attempt("email", transport=True, why="refused")]}
        return {"sent": False, "why": "every draft channel is circuit-broken for this sweep",
                "attempts": []}

    monkeypatch.setattr(auto_reply, "fire_lead_draft", fake_fire)

    result = auto_reply.fire_all_drafts(_Db([1, 2, 3, 4, 5, 6, 7]), "construction")

    assert result["circuit_broken"] == ["email", "text"]
    assert len(calls) == 7
    assert {"text", "email"} <= calls[-1]


def test_fire_all_accepts_plain_tuple_rows(monkeypatch):
    """CLI callers connect without dict_row; the sweep must not die on tuples."""
    _no_gap(monkeypatch)

    class _TupleCur(_Cur):
        def execute(self, sql, params=None):
            self.rows = [(7,), (8,)] if "SELECT id FROM leads" in sql else []

    db = _Db([])
    db._cur = _TupleCur([])
    seen = []

    def fake_fire(db, company_key, lead_id, *, force=False, skip_channels=None):
        seen.append(lead_id)
        return {"sent": True, "channel": "email",
                "attempts": [_attempt("email", transport=False, ok=True)]}

    monkeypatch.setattr(auto_reply, "fire_lead_draft", fake_fire)

    result = auto_reply.fire_all_drafts(db, "construction")

    assert seen == [7, 8]
    assert result["sent"] == 2


def test_skip_channels_drops_only_the_named_leg(monkeypatch):
    """An email draft with the SMS leg broken still sends by email.

    This is the per-call half of the isolation: the draft's primary channel is
    healthy, and the skipped leg is never contacted.
    """
    lead = {
        "id": 7,
        "name": "Test Customer",
        "email": "owner@example.com",
        "phone": "+17575551212",
        "draft_reply": "Hello from BuildStack Construction\nHi Test, quick note.",
    }

    class _LeadCur(_Cur):
        def __init__(self):
            super().__init__([])

        def execute(self, sql, params=None):
            if "SELECT * FROM leads WHERE id" in sql:
                self.rows = [lead]
            else:
                self.rows = []

        def fetchone(self):
            return self.rows[0] if self.rows else None

    class _LeadDb(_Db):
        def __init__(self):
            self._cur = _LeadCur()

    sent = {}
    sms_calls = []

    async def _send_email(cfg, to, subject, body, **_kw):
        sent.update({"to": to, "subject": subject, "body": body})
        return True

    class _SignalWire:
        def is_configured(self):
            return True

        def send_sms(self, to, body):
            sms_calls.append(to)
            return True

    monkeypatch.setattr(auto_reply, "_ensure_draft_column", lambda db: None)
    monkeypatch.setattr(auto_reply, "_suppression_gate", lambda *a, **k: (True, ""))
    monkeypatch.setattr(auto_reply, "_fire_sent_effect", lambda *a, **k: True)
    monkeypatch.setattr(auto_reply.documents_service, "smtp_config_from_env", lambda: {})
    monkeypatch.setattr(auto_reply.documents_service, "smtp_configured", lambda cfg: True)
    monkeypatch.setattr(auto_reply.documents_service, "send_email", _send_email)
    monkeypatch.setattr("signalwire_service.SignalWireService", _SignalWire)

    result = auto_reply.fire_lead_draft(
        _LeadDb(), "construction", 7, force=True, skip_channels={"text"})

    assert result["sent"] is True
    assert result["channel"] == "email"
    assert sent["to"] == "owner@example.com"
    assert sms_calls == [], "a skipped channel must never reach the transport"
    assert result["attempts"] == [
        {"channel": "email", "ok": True, "transport": False, "why": ""}
    ]


def test_text_draft_with_no_email_and_sms_skipped_explains_itself(monkeypatch):
    """After the SMS breaker opens, a text-only draft has nothing left to try.
    It must come back with a human reason, not a blank 'unknown'."""
    lead = {
        "id": 9,
        "name": "Test Customer",
        "email": "",
        "phone": "+17575551212",
        "draft_reply": "[BOT DRAFT REPLY – text, not sent] To: +17575551212\nHi Test.",
    }

    class _LeadCur(_Cur):
        def __init__(self):
            super().__init__([])

        def execute(self, sql, params=None):
            if "SELECT * FROM leads WHERE id" in sql:
                self.rows = [lead]
            else:
                self.rows = []

        def fetchone(self):
            return self.rows[0] if self.rows else None

    class _LeadDb(_Db):
        def __init__(self):
            self._cur = _LeadCur()

    monkeypatch.setattr(auto_reply, "_ensure_draft_column", lambda db: None)

    result = auto_reply.fire_lead_draft(
        _LeadDb(), "construction", 9, force=True, skip_channels={"text"})

    assert result["sent"] is False
    assert result["attempts"] == []
    assert result["why"], "a skip must explain itself"


def test_every_channel_broken_returns_a_clean_skip(monkeypatch):
    lead = {
        "id": 8,
        "name": "Test Customer",
        "email": "owner@example.com",
        "phone": "+17575551212",
        "draft_reply": "Hello from BuildStack Construction\nHi Test, quick note.",
    }

    class _LeadCur(_Cur):
        def __init__(self):
            super().__init__([])

        def execute(self, sql, params=None):
            if "SELECT * FROM leads WHERE id" in sql:
                self.rows = [lead]
            else:
                self.rows = []

        def fetchone(self):
            return self.rows[0] if self.rows else None

    class _LeadDb(_Db):
        def __init__(self):
            self._cur = _LeadCur()

    monkeypatch.setattr(auto_reply, "_ensure_draft_column", lambda db: None)

    result = auto_reply.fire_lead_draft(
        _LeadDb(), "construction", 8, force=True,
        skip_channels={"text", "email"})

    assert result["sent"] is False
    assert "circuit-broken" in result["why"]
    assert result["attempts"] == []
