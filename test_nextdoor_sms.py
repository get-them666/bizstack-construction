import dnc


class _Cur:
    def __init__(self):
        self.executed = []
        self.rowcount = 1
        self._fetchone = {"id": 123}
    def execute(self, sql, params=None):
        self.executed.append((sql, params))
    def fetchone(self):
        return self._fetchone
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


class _DB:
    def __init__(self):
        self.cur = _Cur()
        self.commits = 0
    def cursor(self):
        return self.cur
    def commit(self):
        self.commits += 1


def test_nextdoor_fave_is_ignored_and_no_sms_reply():
    db = _DB()
    res = dnc.handle_nextdoor_sms_notification(db, "+18884059299", "You have a new Fave on Nextdoor!", "construction")
    assert res["handled"] is True
    assert res["action"] == "ignored_fave"
    assert db.cur.executed == []  # no lead inserted, no outbound


def test_nextdoor_mention_url_saved_as_pending_review_lead():
    db = _DB()
    body = "Shaun, you have a new mention: https://nextdoor.com/p/ABC123?view=detail"
    res = dnc.handle_nextdoor_sms_notification(db, "+18884059299", body, "construction")
    assert res["handled"] is True
    assert res["action"] == "saved_mention"
    sql, params = db.cur.executed[-1]
    assert "INSERT INTO leads" in sql
    assert params[5] == "https://nextdoor.com/p/ABC123?view=detail" or "nextdoor.com/p/ABC123" in params[5]
    assert params[6] == "pending_review"
    assert params[8] == "nextdoor_mention"
    assert dnc.is_notification_sender("+18884059299") is True
