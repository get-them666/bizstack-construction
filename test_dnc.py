import dnc


class _Cur:
    def __init__(self, fetchone_results=None):
        self.fetchone_results = list(fetchone_results or [])
        self.executed = []
        self.rowcount = 1
    def execute(self, sql, params=None):
        self.executed.append((sql, params))
    def fetchone(self):
        if self.fetchone_results:
            return self.fetchone_results.pop(0)
        return None
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


class _DB:
    def __init__(self, fetchone_results=None):
        self.cur = _Cur(fetchone_results=fetchone_results)
        self.commits = 0
    def cursor(self):
        return self.cur
    def commit(self):
        self.commits += 1


def test_stop_opt_out_recording(monkeypatch):
    db = _DB()
    monkeypatch.setattr(dnc, "ensure_dnc_schema", lambda db: None)
    ok = dnc.record_stop_opt_out(db, "+1 (757) 555-1212", company_number="+17579087121", reason="STOP")
    assert ok is True
    sql, params = db.cur.executed[-1]
    assert "INSERT INTO dnc_opt_outs" in sql
    assert params[0] == "7575551212"
    assert params[2] == "STOP"
    assert db.commits == 1


def test_inbound_inquiry_allowed_unless_opted_out(monkeypatch):
    # opt-out lookup returns None => not opted out; is_inbound_inquiry=True should allow without DNC list check
    db = _DB(fetchone_results=[None])
    monkeypatch.setattr(dnc, "ensure_dnc_schema", lambda db: None)
    blocked, reason = dnc.is_dnc_blocked(db, "7575551212", is_inbound_inquiry=True)
    assert (blocked, reason) == (False, "")
    # only opt-out table queried
    assert len(db.cur.executed) == 1
    assert "dnc_opt_outs" in db.cur.executed[0][0]


def test_cold_dnc_blocking(monkeypatch):
    # opt-out lookup None, dnc_numbers lookup returns a row => blocked
    db = _DB(fetchone_results=[None, (1,)])
    monkeypatch.setattr(dnc, "ensure_dnc_schema", lambda db: None)
    blocked, reason = dnc.is_dnc_blocked(db, "7575551212", is_inbound_inquiry=False)
    assert (blocked, reason) == (True, "dnc_list")
    assert "dnc_opt_outs" in db.cur.executed[0][0]
    assert "dnc_numbers" in db.cur.executed[1][0]
