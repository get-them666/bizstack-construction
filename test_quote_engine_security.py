import hashlib
import hmac
import importlib
import json
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from models import Base


@pytest.fixture
def quote_engine(tmp_path, monkeypatch):
    database_url = f"sqlite:///{tmp_path / 'quote-engine-test.db'}"
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("QUOTE_ACCESS_SECRET", "test-quote-access-secret-at-least-32-bytes")
    monkeypatch.setenv("QUOTE_ENGINE_ADMIN_USERNAME", "test-admin")
    monkeypatch.setenv("QUOTE_ENGINE_ADMIN_PASSWORD", "test-admin-password")
    sys.modules.pop("main", None)
    main = importlib.import_module("main")

    engine = create_engine(
        database_url,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    test_sessions = sessionmaker(bind=engine)

    def override_get_db():
        db = test_sessions()
        try:
            yield db
        finally:
            db.close()

    main.app.dependency_overrides[main.get_db] = override_get_db
    client = TestClient(main.app)
    yield main, client, test_sessions
    main.app.dependency_overrides.clear()
    engine.dispose()
    sys.modules.pop("main", None)


def _create_quote(client):
    response = client.post(
        "/api/quote/submit",
        data={
            "customer_name": "Test Customer",
            "customer_email": "customer@example.com",
            "customer_phone": "+15555550100",
            "property_address": "123 Main St",
            "zip_code": "12345",
            "square_footage": "1200",
            "brand": "construction",
            "project_type": "drywall_paint",
            "finish_tier": "standard",
        },
    )
    assert response.status_code == 200
    return response.json()


def test_quote_creation_returns_scoped_access_and_private_routes_require_it(
    quote_engine, monkeypatch
):
    main, client, test_sessions = quote_engine
    created = _create_quote(client)
    quote_id = created["quote_id"]
    token = created["access_token"]

    assert main.verify_quote_access_token(token, quote_id)
    assert client.post(f"/api/quote/{quote_id}/analyze").status_code == 403
    assert client.get("/schedule").status_code == 400
    assert client.get(f"/schedule?quote_id={quote_id}").status_code == 403
    assert client.get(f"/deposit-instructions/{quote_id}").status_code == 403
    assert client.post(f"/api/quotes/{quote_id}/accept").status_code == 403

    assert client.get(
        f"/schedule?quote_id={quote_id}&access_token={token}"
    ).status_code == 409
    with test_sessions() as db:
        quote = db.query(main.Quote).filter_by(id=quote_id).one()
        quote.final_price = 500
        db.commit()
    assert client.get(
        f"/schedule?quote_id={quote_id}&access_token={token}"
    ).status_code == 200
    assert client.get(
        f"/deposit-instructions/{quote_id}?access_token={token}"
    ).status_code == 200

    async def send_deposit_instructions(**kwargs):
        return True

    monkeypatch.setattr(main.email_service, "send_deposit_instructions", send_deposit_instructions)
    accepted = client.post(
        f"/api/quotes/{quote_id}/accept",
        headers={"X-Quote-Access-Token": token},
    )
    assert accepted.status_code == 200
    assert f"/deposit-instructions/{quote_id}?access_token=" in accepted.json()["redirect_url"]


def test_quote_admin_and_pii_routes_require_basic_auth(quote_engine):
    _, client, _ = quote_engine
    created = _create_quote(client)
    quote_id = created["quote_id"]

    assert client.get("/admin/quotes").status_code == 401
    assert client.get(f"/api/quote/{quote_id}/detail").status_code == 401
    assert client.get("/api/photo/1").status_code == 401
    assert client.get("/admin/quotes", auth=("test-admin", "test-admin-password")).status_code == 200
    assert client.get(
        f"/api/quote/{quote_id}/detail",
        auth=("test-admin", "test-admin-password"),
    ).json()["quote"]["customer_email"] == "customer@example.com"


def test_quote_and_cal_webhooks_fail_closed_when_auth_is_missing_or_invalid(
    quote_engine,
):
    main, client, _ = quote_engine
    main.CALCOM_WEBHOOK_SECRET = ""
    assert client.post("/webhooks/cal", content=b"{}").status_code == 503

    main.CALCOM_WEBHOOK_SECRET = "test-cal-webhook-secret"
    assert client.post("/webhooks/cal", content=b"{}").status_code == 401


def test_cal_booking_webhook_accepts_signed_cal_payload_and_is_idempotent(quote_engine):
    main, client, test_sessions = quote_engine
    created = _create_quote(client)
    quote_id = created["quote_id"]
    secret = "test-cal-webhook-secret"
    main.CALCOM_WEBHOOK_SECRET = secret
    body = json.dumps({
        "triggerEvent": "BOOKING_CREATED",
        "payload": {
            "title": "Consultation",
            "startTime": "2026-01-02T10:00:00Z",
            "endTime": "2026-01-02T11:00:00Z",
            "length": 60,
            "uid": "booking-test-1",
            "attendees": [{"name": "Test Customer", "email": "customer@example.com"}],
            "responses": {
                "attendeePhoneNumber": {"value": "+15555550100"},
                "notes": {"value": f"QREF:{created['access_token']}"},
            },
            "location": "On site",
        },
    }, separators=(",", ":")).encode()
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    first = client.post(
        "/webhooks/cal",
        content=body,
        headers={"X-Cal-Signature-256": signature},
    )
    duplicate = client.post(
        "/webhooks/cal",
        content=body,
        headers={"X-Cal-Signature-256": signature},
    )

    assert first.status_code == 200
    assert duplicate.json() == {"status": "duplicate"}
    with test_sessions() as db:
        quote = db.query(main.Quote).filter_by(id=quote_id).one()
        appointment = db.query(main.ScheduledAppointment).one()
        assert quote.status == main.QuoteStatus.BOOKED
        assert appointment.customer_name == "Test Customer"
        assert appointment.customer_phone == "+15555550100"
        assert appointment.address == "123 Main St"


def test_quote_submission_rejects_invalid_fields(quote_engine):
    _, client, _ = quote_engine
    valid = {
        "customer_name": "Test Customer",
        "customer_email": "customer@example.com",
        "customer_phone": "+15555550100",
        "property_address": "123 Main St",
        "zip_code": "12345",
        "square_footage": "1200",
        "brand": "construction",
        "project_type": "drywall_paint",
        "finish_tier": "standard",
    }
    assert client.post("/api/quote/submit", data=valid).status_code == 200
    bad_overrides = [
        {"brand": "evil"},
        {"customer_email": "not-an-email"},
        {"zip_code": "abc"},
        {"square_footage": "0"},
        {"square_footage": "-10"},
        {"customer_phone": "123"},
        {"customer_name": "   "},
    ]
    for override in bad_overrides:
        response = client.post("/api/quote/submit", data={**valid, **override})
        assert response.status_code == 400, override


def test_quote_photo_upload_rejects_non_images_and_oversized_files(quote_engine, monkeypatch):
    main, client, test_sessions = quote_engine
    created = _create_quote(client)
    quote_id = created["quote_id"]
    headers = {"X-Quote-Access-Token": created["access_token"]}

    bad_type = client.post(
        f"/api/quote/{quote_id}/photos",
        headers=headers,
        files={"photos": ("evil.html", b"<script>alert(1)</script>", "text/html")},
    )
    assert bad_type.status_code == 400

    monkeypatch.setattr(main, "MAX_PHOTO_BYTES", 10)
    too_big = client.post(
        f"/api/quote/{quote_id}/photos",
        headers=headers,
        files={"photos": ("photo.jpg", b"x" * 50, "image/jpeg")},
    )
    assert too_big.status_code == 413

    monkeypatch.setattr(main, "MAX_PHOTO_BYTES", 100)
    ok = client.post(
        f"/api/quote/{quote_id}/photos",
        headers=headers,
        files={"photos": ("photo.jpg", b"x" * 50, "image/jpeg")},
    )
    assert ok.status_code == 200
    with test_sessions() as db:
        assert db.query(main.Photo).filter_by(quote_id=quote_id).count() == 1
    leftover = list((main.UPLOAD_DIR / str(quote_id)).glob("*"))
    assert len(leftover) == 1


def test_review_submission_validates_rating_brand_and_survives_email_failure(
    quote_engine, monkeypatch
):
    main, client, test_sessions = quote_engine
    valid = {
        "customer_name": "Test Customer",
        "customer_email": "customer@example.com",
        "rating": "2",
        "feedback": "Test feedback",
        "brand": "construction",
    }
    assert client.post("/api/reviews/submit", data={**valid, "rating": "6"}).status_code == 400
    assert client.post("/api/reviews/submit", data={**valid, "rating": "0"}).status_code == 400
    assert client.post("/api/reviews/submit", data={**valid, "brand": "evil"}).status_code == 400
    assert client.post("/api/reviews/submit", data={**valid, "customer_email": "nope"}).status_code == 400

    async def boom(**kwargs):
        raise RuntimeError("smtp down")

    monkeypatch.setattr(main.email_service, "send_negative_feedback_alert", boom)
    response = client.post("/api/reviews/submit", data=valid)
    assert response.status_code == 200
    with test_sessions() as db:
        assert db.query(main.CustomerReview).count() == 1
