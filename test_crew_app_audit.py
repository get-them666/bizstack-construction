"""Regression tests for the Crew PWA / construction route audit fixes.

These run without PostgreSQL by overriding the FastAPI DB dependency with a
small scripted connection and monkeypatching auth/session helpers.
"""
from __future__ import annotations

import asyncio
import re
from datetime import date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import construction_main as main


ROOT = Path(__file__).resolve().parent


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        compact = " ".join(str(sql).split())
        self.db.queries.append((compact, params))
        result = []
        for matcher, value in self.db.handlers:
            matched = matcher(compact, params) if callable(matcher) else matcher in compact
            if matched:
                result = value(compact, params) if callable(value) else value
                break
        if result is None:
            self._rows = []
        elif isinstance(result, dict):
            self._rows = [result]
        else:
            self._rows = list(result)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeDB:
    def __init__(self, handlers=None):
        self.handlers = list(handlers or [])
        self.queries = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def sql(self):
        return "\n".join(sql for sql, _ in self.queries)


@pytest.fixture
def client():
    return TestClient(main.app)


@pytest.fixture
def use_db():
    def install(db):
        main.app.dependency_overrides[main.get_db] = lambda: db
        return db

    yield install
    main.app.dependency_overrides.pop(main.get_db, None)


@pytest.fixture(autouse=True)
def neutral_actor(monkeypatch):
    monkeypatch.setattr(main, "current_actor", lambda request: None)
    monkeypatch.setenv("SESSION_COOKIE_SECRET", "test-session-secret")


def _install_worker(monkeypatch, worker=None):
    worker = worker or {"id": 7, "name": "Test Worker", "role": "worker"}
    monkeypatch.setattr(main, "require_worker", lambda request, db=None: worker)
    return worker


def _install_throttle(monkeypatch, *, locked=0):
    calls = {"locked": [], "fail": [], "clear": []}

    def fake_locked(db, *keys):
        calls["locked"].append(keys)
        return locked

    def fake_fail(db, *keys):
        calls["fail"].append(keys)
        return 0

    def fake_clear(db, *keys):
        calls["clear"].append(keys)

    monkeypatch.setattr(main.login_throttle, "locked", fake_locked)
    monkeypatch.setattr(main.login_throttle, "fail", fake_fail)
    monkeypatch.setattr(main.login_throttle, "clear", fake_clear)
    return calls


@pytest.mark.parametrize("path", ["/api/crew/app/photos", "/api/crew/app/photos?project_id=5"])
def test_crew_app_photos_uses_uploaded_at_column(monkeypatch, client, use_db, path):
    _install_worker(monkeypatch)
    monkeypatch.setattr(main, "_require_crew_feature", lambda db, feature: None)
    row = {
        "id": 1,
        "project_id": 5,
        "project_name": "Test Project",
        "crew_id": 7,
        "crew_name": "Test Worker",
        "caption": "Progress",
        "is_punchlist": False,
        "filename": "crew/key.jpg",
        "created_at": None,
    }
    db = use_db(FakeDB([("FROM job_photos jp", [row])]))

    response = client.get(path)

    assert response.status_code == 200, response.text
    assert response.json()["photos"][0]["url"] == "/media/crew/key.jpg"
    assert response.json()["photos"][0]["created_at"] is None
    sql = db.sql()
    assert "jp.uploaded_at AS created_at" in sql
    assert "jp.created_at" not in sql
    assert "ORDER BY jp.uploaded_at DESC" in sql


def test_crew_job_detail_404s_missing_and_unassigned_jobs(monkeypatch, client, use_db):
    job = {"id": 9, "name": "Test Job", "status": "active", "address": "123 Main St"}
    monkeypatch.setattr(main, "current_worker", lambda request: {"id": 7, "name": "Test Worker"})

    missing_db = use_db(FakeDB([
        ("SELECT is_active FROM crew WHERE id", {"is_active": True}),
        ("SELECT * FROM projects WHERE id", []),
    ]))
    response = client.get("/crew/jobs/999")
    assert response.status_code == 404
    assert "SELECT * FROM projects" in missing_db.sql()

    unassigned_db = use_db(FakeDB([
        ("SELECT is_active FROM crew WHERE id", {"is_active": True}),
        ("SELECT * FROM projects WHERE id", job),
        ("SELECT 1 FROM project_assignments", []),
    ]))
    response = client.get("/crew/jobs/9")
    assert response.status_code == 404
    assert "SELECT 1 FROM project_assignments" in unassigned_db.sql()
    assert "job_photos" not in unassigned_db.sql()


def test_crew_job_detail_renders_media_url_for_stored_photo_key(monkeypatch, client, use_db):
    monkeypatch.setattr(main, "current_worker", lambda request: {"id": 7, "name": "Test Worker"})
    job = {"id": 9, "name": "Test Job", "status": "active", "address": "123 Main St"}
    photo = {
        "id": 4,
        "filename": "uploads/key.jpg",
        "caption": "Progress",
        "is_punchlist": True,
        "uploaded_at": datetime(2026, 1, 2, 8, 30),
    }
    db = use_db(FakeDB([
        ("SELECT is_active FROM crew WHERE id", {"is_active": True}),
        ("SELECT * FROM projects WHERE id", job),
        ("SELECT 1 FROM project_assignments", {"ok": 1}),
        ("SELECT c.* FROM project_assignments", [{"name": "Test Worker"}]),
        ("SELECT * FROM job_photos", [photo]),
        ("SELECT * FROM clock_events", []),
    ]))

    response = client.get("/crew/jobs/9")

    assert response.status_code == 200, response.text
    assert 'src="/media/uploads/key.jpg"' in response.text
    assert "/uploads/uploads/key.jpg" not in response.text
    assert "SELECT * FROM job_photos" in db.sql()


def test_crew_admin_delete_confirm_does_not_interpolate_names_in_js(monkeypatch, client, use_db):
    names = ["Test O'Brien", "');alert(1)//"]
    crew = [
        {
            "id": 1,
            "name": name,
            "phone": "+15555550100",
            "email": "worker@example.com",
            "role": "laborer",
            "pay_type": "hourly",
            "pay_rate": 20,
            "is_active": True,
            "bank_status": "none",
        }
        for name in names
    ]
    monkeypatch.setattr(main, "require_admin", lambda request: None)
    monkeypatch.setattr(main, "require_auth", lambda request: (True, "owner@example.com"))
    use_db(FakeDB([("SELECT * FROM crew ORDER BY", crew)]))

    response = client.get("/crew/admin")

    assert response.status_code == 200, response.text
    assert 'data-delete-crew' in response.text
    assert "onsubmit=" not in response.text
    assert "');alert(1)//" not in response.text
    template = (ROOT / "templates" / "construction" / "crew_admin.html").read_text(encoding="utf-8")
    assert "addEventListener('submit'" in template
    assert "data-crew-name" in template


def test_crew_app_pin_rejects_malformed_json(monkeypatch, client, use_db):
    _install_worker(monkeypatch)
    use_db(FakeDB())
    response = client.post(
        "/api/crew/app/pin",
        content='{"current_pin":',
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 400
    assert response.json()["status"] == "error"


def test_crew_app_pin_throttles_wrong_pin_and_succeeds(monkeypatch, client, use_db):
    _install_worker(monkeypatch)
    calls = _install_throttle(monkeypatch, locked=0)
    db = FakeDB([("SELECT id, pin_hash FROM crew", {"id": 7, "pin_hash": main._hash_pin("1234")})])
    use_db(db)

    wrong = client.post(
        "/api/crew/app/pin",
        json={"current_pin": "0000", "new_pin": "5678", "confirm_pin": "5678"},
    )
    assert wrong.status_code == 403
    assert calls["fail"]
    assert not calls["clear"]

    ok = client.post(
        "/api/crew/app/pin",
        json={"current_pin": "1234", "new_pin": "5678", "confirm_pin": "5678"},
    )
    assert ok.status_code == 200, ok.text
    assert calls["clear"]
    assert "UPDATE crew SET pin_hash" in db.sql()
    assert db.commits == 1

    _install_throttle(monkeypatch, locked=60)
    locked_db = use_db(FakeDB())
    locked = client.post(
        "/api/crew/app/pin",
        json={"current_pin": "1234", "new_pin": "5678", "confirm_pin": "5678"},
    )
    assert locked.status_code == 429
    assert locked_db.queries == []


def test_bank_remove_requires_pin_and_throttle(monkeypatch, client, use_db):
    _install_worker(monkeypatch)
    monkeypatch.setattr(main.direct_deposit, "enabled", lambda: True)
    schema_calls = []
    remove_calls = []
    monkeypatch.setattr(main.direct_deposit, "ensure_schema", lambda db: schema_calls.append(db))
    monkeypatch.setattr(main.direct_deposit, "remove", lambda db, crew_id: remove_calls.append(crew_id))
    calls = _install_throttle(monkeypatch, locked=0)
    db = FakeDB([("SELECT id, name, pin_hash FROM crew", {"id": 7, "name": "Test Worker", "pin_hash": main._hash_pin("1234")})])
    use_db(db)

    bad_json = client.post(
        "/api/crew/app/bank/remove",
        content="not json",
        headers={"Content-Type": "application/json"},
    )
    assert bad_json.status_code == 400

    wrong = client.post("/api/crew/app/bank/remove", json={"pin": "0000"})
    assert wrong.status_code == 403
    assert calls["fail"]
    assert remove_calls == []

    ok = client.post("/api/crew/app/bank/remove", json={"pin": "1234"})
    assert ok.status_code == 200, ok.text
    assert calls["clear"]
    assert remove_calls == [7]
    assert schema_calls

    _install_throttle(monkeypatch, locked=60)
    use_db(FakeDB())
    locked = client.post("/api/crew/app/bank/remove", json={"pin": "1234"})
    assert locked.status_code == 429
    assert remove_calls == [7]


@pytest.mark.parametrize("path,feature", [
    ("/api/crew/clock-out", "timeclock"),
    ("/api/crew/hours/12/delete", "hours"),
])
def test_clock_out_and_hours_delete_check_crew_feature(monkeypatch, client, use_db, path, feature):
    _install_worker(monkeypatch)
    use_db(FakeDB())
    checked = []

    def fake_require(db, name):
        checked.append(name)
        raise main.HTTPException(status_code=403, detail="This tool is turned off for your account")

    monkeypatch.setattr(main, "_require_crew_feature", fake_require)

    response = client.post(path)

    assert response.status_code == 403
    assert checked == [feature]


def test_websocket_rejection_accepts_before_closing_1008(monkeypatch):
    events = []

    class FakeWebSocket:
        async def accept(self):
            events.append(("accept",))

        async def close(self, code=1000):
            events.append(("close", code))

    monkeypatch.setattr(main, "_message_actor", lambda websocket: None)
    asyncio.run(main.ws_messages(FakeWebSocket()))
    assert events == [("accept",), ("close", 1008)]


def test_crew_pay_history_uses_paid_badge(monkeypatch, client, use_db):
    monkeypatch.setattr(main, "current_worker", lambda request: {"id": 7, "name": "Test Worker"})
    monkeypatch.setattr(main.direct_deposit, "enabled", lambda: False)
    worker = {
        "id": 7, "name": "Test Worker", "is_active": True,
        "pay_rate": 20, "pay_type": "hourly", "bank_status": "none",
    }
    pay = {
        "period_start": date(2026, 1, 1),
        "period_end": date(2026, 1, 7),
        "run_status": "paid",
        "hours": 40,
        "overtime_hours": 0,
        "gross_cents": 80000,
    }
    use_db(FakeDB([
        ("SELECT * FROM crew WHERE id", worker),
        ("SELECT pr.period_start", [pay]),
    ]))

    response = client.get("/crew/pay")

    assert response.status_code == 200, response.text
    assert "bg-emerald-50 text-emerald-700" in response.text
    assert "bg-amber-50 text-amber-700" not in response.text


def test_crew_hours_page_has_no_dead_manual_form(monkeypatch, client, use_db):
    worker = {
        "id": 7, "name": "Test Worker", "is_active": True,
        "pay_rate": 20, "pay_type": "hourly",
    }
    monkeypatch.setattr(main, "current_worker", lambda request: {"id": 7, "name": "Test Worker"})
    monkeypatch.setattr(main, "require_worker", lambda request, db=None: {"id": 7})
    use_db(FakeDB([
        ("SELECT * FROM crew WHERE id", worker),
        ("SELECT id, name FROM projects", []),
        ("SELECT t.*, p.name AS project_name FROM timesheets", []),
    ]))

    page = client.get("/crew/hours")
    assert page.status_code == 200, page.text
    assert 'action="/api/crew/hours"' not in page.text
    assert "Add manual hours" not in page.text
    assert "Hours come from clocking in and out." in page.text

    db = use_db(FakeDB())
    post = client.post("/api/crew/hours", data={"hours": "2"}, follow_redirects=False)
    assert post.status_code == 303
    assert post.headers["location"].startswith("/crew/hours?error=")
    assert db.queries == []


@pytest.mark.parametrize("method,path,data", [
    ("get", "/crew/training", None),
    ("get", "/crew/training/ppt", None),
    ("post", "/api/crew/app/training/submit", {"test_slug": "construction-safety", "answers": "[]"}),
    ("post", "/api/crew/app/hours", {}),
    ("post", "/crew/account/pin", {"current": "1234", "pin": "5678", "confirm": "5678"}),
])
def test_crew_routes_reject_inactive_worker_via_db_check(monkeypatch, client, use_db, method, path, data):
    monkeypatch.setattr(main, "current_worker", lambda request: {"id": 7, "name": "Test Worker", "role": "worker"})
    use_db(FakeDB([("SELECT is_active FROM crew WHERE id", {"is_active": False})]))

    response = getattr(client, method)(path, data=data) if data is not None else getattr(client, method)(path)

    assert response.status_code == 401, response.text


def test_all_require_worker_calls_pass_db():
    source = (ROOT / "construction_main.py").read_text(encoding="utf-8")
    assert not re.search(r"require_worker\(request\)", source)


def test_crew_app_me_tolerates_null_legacy_dates(monkeypatch, client, use_db):
    _install_worker(monkeypatch)
    monkeypatch.setattr(main, "_crew_features", lambda db: {})
    crew_row = {
        "id": 7, "name": "Test Worker", "phone": "+15555550100", "role": "laborer",
        "pay_type": "hourly", "pay_rate": 20, "is_active": True,
    }
    hour_row = {
        "id": 1, "project_id": None, "project_name": None, "work_date": None,
        "hours": 2, "work_type": "regular", "status": "submitted", "notes": None,
    }
    pay_row = {
        "hours": 2, "overtime_hours": 0, "gross_cents": 4000,
        "period_start": None, "period_end": None, "run_status": "paid",
    }
    use_db(FakeDB([
        ("SELECT id, name, phone, role, pay_type, pay_rate, is_active FROM crew", crew_row),
        ("FROM project_assignments pa", []),
        ("SELECT * FROM clock_events", []),
        ("SELECT COALESCE(SUM(hours),0) AS h FROM timesheets", {"h": 0}),
        ("SELECT t.id, t.project_id, t.work_date", [hour_row]),
        ("SELECT pl.hours, pl.overtime_hours", [pay_row]),
    ]))

    response = client.get("/api/crew/app/me")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["hours"][0]["work_date"] is None
    assert body["pay"][0]["period_start"] is None
    assert body["pay"][0]["period_end"] is None


def test_messages_initial_fetch_surfaces_http_errors():
    source = (ROOT / "templates" / "construction" / "messages.html").read_text(encoding="utf-8")
    assert "fetch('/api/messages?after=0'" in source
    assert "if (!r.ok)" in source
    assert "j.detail || 'Could not load messages.'" in source


def test_team_messages_initial_load_pages_past_invisible_dms(monkeypatch):
    import team_messages as tm

    monkeypatch.setattr(tm, "ensure_schema", lambda conn, force=False: None)

    class BackwardCursor:
        def __init__(self, rows):
            self.rows = rows
            self._rows = []
            self.queries = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params):
            self.queries.append((sql, params))
            ordered = sorted(self.rows, key=lambda r: r["id"], reverse=True)
            if "id < %s" in sql:
                cursor, limit = params
                ordered = [r for r in ordered if r["id"] < cursor][:limit]
            else:
                (limit,) = params
                ordered = ordered[:limit]
            self._rows = ordered

        def fetchall(self):
            return list(self._rows)

    class BackwardConn:
        def __init__(self, rows):
            self.cursor_obj = BackwardCursor(rows)

        def cursor(self):
            return self.cursor_obj

    rows = [
        {"id": i, "kind": "dm", "author_role": "admin", "author_id": 1,
         "author_name": "Shaun", "recipient_role": "crew", "recipient_id": 11,
         "recipient_name": "Carl", "body": f"private {i}", "created_at": None}
        for i in range(3, 203)
    ]
    for i in (1, 2):
        rows.append({"id": i, "kind": "announcement", "author_role": "admin",
                     "author_id": 1, "author_name": "Shaun", "body": f"notice {i}",
                     "created_at": None})
    bob = {"role": "crew", "id": 10, "name": "Bob"}
    conn = BackwardConn(rows)

    got = tm.list_after(conn, 0, bob, limit=2)

    assert [m["id"] for m in got] == [1, 2]
    assert len(conn.cursor_obj.queries) >= 1
