"""Regressions for the P0 production fixes (2026-11-23 audit).

Covers the four defects that had live user impact:

1. inbound call forwarding reused a closed psycopg cursor, so every call fell
   through to the AI and the dashboard toggle did nothing;
2. a successful card payment raised ``NameError: new_collected`` after the
   money was already recorded;
3. inbound webhooks could only carry the secret in a header, while SignalWire's
   LaML configuration has no custom-header field;
4. project-sourced portal accounts linked the project id as a bid id.

Everything here is offline: fake DB cursors and monkeypatched service calls.
"""

import asyncio
import hashlib
import hmac
import json
import os
import time

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import construction_main as cm
import job_documents
import portal_service


class _ClosedAwareCursor:
    """A cursor that behaves like psycopg's: unusable after its with-block."""

    def __init__(self, rows):
        self.rows = rows
        self.closed = True

    def __enter__(self):
        self.closed = False
        return self

    def __exit__(self, *exc):
        self.closed = True
        return False

    def execute(self, sql, params=()):
        if self.closed:
            raise RuntimeError("the cursor is closed")
        return None

    def fetchone(self):
        if self.closed:
            raise RuntimeError("the cursor is closed")
        return self.rows[0] if self.rows else None


class _FakeDB:
    def __init__(self, mapping):
        self.mapping = mapping

    def cursor(self):
        # Each call returns a fresh cursor, exactly like psycopg.
        return _ClosedAwareCursor(self.mapping)

    def commit(self):
        return None


class _QueryCaptureDB:
    def __init__(self, row):
        self.row = row
        self.queries = []

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=()):
        self.queries.append(query)

    def fetchone(self):
        return self.row

    def commit(self):
        return None


def _request(query: bytes = b"", headers=None, body: bytes = b"",
             path: str = "/comms/sms-webhook", client=None):
    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "query_string": query,
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
    }
    if client is not None:
        scope["client"] = client

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


_TEST_LEAD_WEBHOOK_SECRET = "test-leads-webhook-secret-at-least-32-bytes"


def _signed_lead_request(body: bytes, *, secret=_TEST_LEAD_WEBHOOK_SECRET):
    timestamp = str(int(time.time()))
    digest = hmac.new(
        secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256
    ).hexdigest()
    return _request(
        headers={"X-Lead-Signature": f"t={timestamp},v1={digest}"},
        body=body,
        path="/api/webhooks/leads",
    )


def test_voice_forwarding_uses_a_fresh_cursor_and_dials_the_owner(monkeypatch):
    monkeypatch.setenv("CALL_FORWARDING_ALWAYS", "1")
    monkeypatch.setenv("INBOUND_WEBHOOK_SECRET", "test-secret")

    class _TwoQueryDB:
        def __init__(self):
            self.calls = 0

        def cursor(self):
            self.calls += 1
            if self.calls == 1:
                return _ClosedAwareCursor([{"value": "true"}])
            return _ClosedAwareCursor([{"value": "+12526655891"}])

    response = asyncio.run(cm.voice_swml(
        request=_request(query=b"secret=test-secret"), db=_TwoQueryDB()))
    body = json.loads(response.body)
    dial = body["sections"]["main"][2]["dial"]
    assert dial["number"] == "+12526655891"
    assert "ai" not in body["sections"]["main"][1]


def test_voice_forwarding_falls_back_to_ai_when_disabled(monkeypatch):
    monkeypatch.setenv("CALL_FORWARDING_ALWAYS", "1")
    monkeypatch.setenv("VAPI_INBOUND_SIP_URI", "off")
    monkeypatch.setenv("INBOUND_WEBHOOK_SECRET", "test-secret")
    db = _FakeDB([{"value": "false"}])
    response = asyncio.run(cm.voice_swml(
        request=_request(query=b"secret=test-secret"), db=db))
    body = json.loads(response.body)
    assert "ai" in body["sections"]["main"][1]


def test_apply_card_payment_returns_the_new_collected_total(monkeypatch):
    invoice = {"id": 7, "amount": 1000.0, "collected": 400.0, "status": "partial"}
    calls = {}

    monkeypatch.setattr(cm.portal_service, "record_payment",
                        lambda *a, **k: ({}, True))
    monkeypatch.setattr(cm.bid_costing, "ensure_accounting_schema", lambda db: None)
    monkeypatch.setattr(cm.bid_costing, "list_invoices",
                        lambda db, bid, company: [invoice])

    def _set_status(db, invoice_id, status, company, pay):
        calls.update(invoice_id=invoice_id, status=status, pay=pay)

    monkeypatch.setattr(cm.bid_costing, "set_invoice_status", _set_status)
    monkeypatch.setattr(cm.ledger_sync, "ensure_schema", lambda db: None)
    monkeypatch.setattr(cm.ledger_sync, "sync_invoice_status", lambda *a, **k: None)
    monkeypatch.setattr(cm.zoho_books_sync, "record_payment_in_zoho", lambda *a, **k: None)
    monkeypatch.setattr(cm.portal_service, "mark_zoho_pushed", lambda *a, **k: None)

    out = cm._apply_card_payment(
        object(), bid_id=42, invoice_id=7, payment_id="pay_1",
        amount_cents=60000, payments_session_id="sess_1", raw="")

    assert out == {"ok": True, "duplicate": False, "paid": 600.0,
                   "invoice_status": "paid", "collected": 1000.0}
    # set_invoice_status receives the delta, not the cumulative total.
    assert calls == {"invoice_id": 7, "status": "paid", "pay": 600.0}


def test_inbound_webhook_accepts_the_secret_in_the_query_string(monkeypatch):
    monkeypatch.setenv("INBOUND_WEBHOOK_SECRET", "s3cret")
    cm._verify_inbound_webhook(_request(query=b"secret=s3cret"))


def test_inbound_webhook_still_accepts_the_header(monkeypatch):
    monkeypatch.setenv("INBOUND_WEBHOOK_SECRET", "s3cret")
    cm._verify_inbound_webhook(_request(headers={"X-Inbound-Secret": "s3cret"}))


def test_inbound_webhook_rejects_a_wrong_secret(monkeypatch):
    monkeypatch.setenv("INBOUND_WEBHOOK_SECRET", "s3cret")
    with pytest.raises(Exception) as exc:
        cm._verify_inbound_webhook(_request(query=b"secret=wrong"))
    assert getattr(exc.value, "status_code", None) == 403


def test_inbound_webhook_fails_closed_when_secret_is_not_configured(monkeypatch):
    monkeypatch.delenv("INBOUND_WEBHOOK_SECRET", raising=False)
    with pytest.raises(Exception) as exc:
        cm._verify_inbound_webhook(_request())
    assert getattr(exc.value, "status_code", None) == 503


def test_email_webhook_fails_closed_when_secret_is_not_configured(monkeypatch):
    monkeypatch.delenv("INBOUND_EMAIL_SECRET", raising=False)
    response = asyncio.run(cm.email_inbound_webhook(_request(
        body=b'{"type":"email.received","data":{}}',
        path="/api/email/inbound",
    )))
    assert response.status_code == 503


def test_email_webhook_validates_resend_svix_signature(monkeypatch):
    from services.webhook_auth import verify_svix_signature

    secret = "whsec_plJ3nmyCDGBKInavdOK15jsl"
    payload = b'{"event_type":"ping","data":{"success":true}}'
    headers = {
        "svix-id": "msg_loFOjxBNrRLzqYUf",
        "svix-timestamp": "1731705121",
        "svix-signature": "v1,rAvfW3dJ/X/qxhsaXPOyyCGmRKsaKWcsNccKXlIktD0=",
    }
    assert verify_svix_signature(
        secret, payload, headers, now=1731705121)
    assert not verify_svix_signature(
        secret, payload + b" ", headers, now=1731705121)
    assert not verify_svix_signature(
        secret, payload, headers, now=1731705522)


def test_email_webhook_accepts_a_verified_resend_delivery(monkeypatch):
    import services.webhook_auth as webhook_auth

    secret = "whsec_plJ3nmyCDGBKInavdOK15jsl"
    payload = b'{"event_type":"ping","data":{"success":true}}'
    headers = {
        "svix-id": "msg_loFOjxBNrRLzqYUf",
        "svix-timestamp": "1731705121",
        "svix-signature": "v1,rAvfW3dJ/X/qxhsaXPOyyCGmRKsaKWcsNccKXlIktD0=",
    }
    monkeypatch.setenv("INBOUND_EMAIL_SECRET", secret)
    monkeypatch.setattr(webhook_auth.time, "time", lambda: 1731705121)
    monkeypatch.setattr(
        cm.inbound_email, "handle_webhook_payload",
        lambda body, company, sender: {"matched": 0, "inserted": 0},
    )

    response = asyncio.run(cm.email_inbound_webhook(_request(
        headers=headers, body=payload, path="/api/email/inbound")))

    assert response.status_code == 200


@pytest.mark.parametrize(
    "handler",
    [cm.voice_action, cm.voice_transcribe,
     cm.outbound_voice_action, cm.outbound_voice_transcribe],
)
def test_signalwire_voice_callbacks_fail_closed_without_secret(monkeypatch, handler):
    monkeypatch.delenv("INBOUND_WEBHOOK_SECRET", raising=False)
    with pytest.raises(Exception) as exc:
        asyncio.run(handler(_request()))
    assert getattr(exc.value, "status_code", None) == 503


def test_signalwire_callback_url_encodes_configured_secret(monkeypatch):
    monkeypatch.setenv("INBOUND_WEBHOOK_SECRET", "test secret&")
    assert cm._inbound_callback_url("/comms/voice-action") == (
        "/comms/voice-action?secret=test+secret%26"
    )


def test_signalwire_callback_url_requires_a_configured_secret(monkeypatch):
    monkeypatch.delenv("INBOUND_WEBHOOK_SECRET", raising=False)
    with pytest.raises(RuntimeError, match="INBOUND_WEBHOOK_SECRET"):
        cm._inbound_callback_url("/comms/voice-action")


def test_inbound_voice_webhook_signs_followup_callback_urls(monkeypatch):
    monkeypatch.setenv("INBOUND_WEBHOOK_SECRET", "test-secret")
    monkeypatch.setattr(cm, "_notify_owner_call", lambda *args: None)
    request = _request(
        query=b"secret=test-secret",
        body=b"CallSid=test-call&From=%2B15555550100&To=%2B15555550101",
        headers={"content-type": "application/x-www-form-urlencoded"},
        path="/comms/voice-webhook",
    )
    response = asyncio.run(cm.voice_webhook(request, db=_FakeDB([])))
    assert 'action="/comms/voice-action?secret=test-secret"' in response.body.decode()
    assert 'transcribeCallback="/comms/voice-transcribe?secret=test-secret"' in response.body.decode()


def test_outbound_voice_webhook_signs_followup_callback_urls(monkeypatch):
    monkeypatch.setenv("INBOUND_WEBHOOK_SECRET", "test-secret")
    monkeypatch.setattr(cm, "_bot_lead_for_call", lambda db, phone: None)
    request = _request(
        query=b"secret=test-secret",
        body=b"CallSid=test-call&To=%2B15555550100",
        headers={"content-type": "application/x-www-form-urlencoded"},
        path="/comms/outbound-voice-webhook",
    )
    response = asyncio.run(cm.outbound_voice_webhook(request, db=_FakeDB([])))
    assert 'action="/comms/outbound-voice-action?secret=test-secret"' in response.body.decode()
    assert 'transcribeCallback="/comms/outbound-voice-transcribe?secret=test-secret"' in response.body.decode()


def test_vapi_webhook_fails_closed_when_no_secret_is_configured(monkeypatch):
    monkeypatch.delenv("VAPI_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("INBOUND_WEBHOOK_SECRET", raising=False)
    with pytest.raises(Exception) as exc:
        asyncio.run(cm.vapi_events(_request()))
    assert getattr(exc.value, "status_code", None) == 503


def test_review_requests_is_a_module_global():
    # The old local import inside the review-loop setup made the module-level
    # _run_review_requests() raise NameError on every pass.
    assert cm.review_requests is not None
    assert hasattr(cm.review_requests, "ensure_schema")


def test_debug_active_lead_logging_only_emits_a_count(monkeypatch, capsys):
    queries = []

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql):
            queries.append(sql)

        def fetchone(self):
            return {"active_leads": 2}

    class _Connection:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def cursor(self):
            return _Cursor()

    monkeypatch.setattr(cm.psycopg, "connect", lambda *args, **kwargs: _Connection())

    cm._log_debug_active_lead_count("postgresql://test")

    assert "COUNT(*)" in queries[0]
    assert "name" not in queries[0].lower()
    assert "phone" not in queries[0].lower()
    assert "email" not in queries[0].lower()
    assert capsys.readouterr().out == "[debug-active] active_leads=2\n"


def test_otp_delivery_failure_never_logs_codes_or_email_addresses(monkeypatch, capsys, caplog):
    email = "customer@example.com"
    code = "123456"
    monkeypatch.setattr(cm, "_smtp_cfg", lambda: {"from": "", "name": "BuildStack"})
    caplog.set_level("WARNING")

    asyncio.run(cm._deliver_otp(email, code, {"name": "Test Customer"}))
    asyncio.run(cm._deliver_portal_code({"email": email, "name": "Test Customer"}, code))
    asyncio.run(cm._deliver_crew_code({"email": email, "name": "Test Customer"}, code))

    logs = capsys.readouterr().out + caplog.text
    assert email not in logs
    assert code not in logs


def test_crew_reset_reports_failed_email_delivery(monkeypatch, caplog):
    async def _not_delivered(*args, **kwargs):
        return False

    monkeypatch.setattr(cm, "_smtp_cfg", lambda: {"from": "sender@example.com", "name": "BuildStack"})
    monkeypatch.setattr(cm.documents_service, "send_email", _not_delivered)
    caplog.set_level("WARNING")

    delivered, error = asyncio.run(cm._deliver_crew_code(
        {"email": "crew@example.com", "name": "Test Customer"}, "123456"))

    assert delivered is False
    assert "could not send" in error.lower()
    assert "crew@example.com" not in caplog.text
    assert "123456" not in caplog.text


def test_signed_contract_email_reports_transport_refusal(monkeypatch, caplog):
    async def _not_delivered(*args, **kwargs):
        return False

    monkeypatch.setattr(cm.build_bid_documents, "build_contract", lambda *a, **k: b"pdf")
    monkeypatch.setattr(cm.bid_costing, "cost_lines", lambda *a, **k: [])
    monkeypatch.setattr(cm, "_project_photo_paths", lambda *a: [])
    monkeypatch.setattr(cm, "_package_signature", lambda *a: None)
    monkeypatch.setattr(cm, "_client_signature", lambda *a: None)
    monkeypatch.setattr(cm.documents_service, "smtp_config_from_env", lambda: {})
    monkeypatch.setattr(cm.documents_service, "send_email", _not_delivered)
    monkeypatch.setattr(cm, "admin_email", lambda: "owner@example.com")
    monkeypatch.setattr(cm, "company", lambda: {"domain": "example.com"})

    result = asyncio.run(cm._email_signed_contract(
        object(), {"id": 42, "name": "Test project"},
        {"project_id": 7, "invoice_id": 9, "portal_email": "client@example.com"},
        signer_name="Test Customer", signer_email="customer@example.com"))

    assert result is False
    assert "delivery returned False for bid 42" in caplog.text


def test_property_lookup_returns_sanitized_gateway_error(monkeypatch, caplog):
    import property_service

    def _fail(address):
        raise RuntimeError("private customer@example.com token=not-for-client")

    monkeypatch.setattr(property_service, "lookup_address", _fail)
    caplog.set_level("WARNING")

    response = asyncio.run(cm.property_lookup_api(_request()))

    assert response.status_code == 502
    assert b"Property lookup failed" in response.body
    assert b"customer@example.com" not in response.body
    assert b"not-for-client" not in response.body
    assert "customer@example.com" not in caplog.text
    assert "not-for-client" not in caplog.text


def test_database_dependency_requires_explicit_configuration(monkeypatch):
    monkeypatch.setattr(cm, "db_url", "")
    with pytest.raises(RuntimeError, match="DATABASE_URL is not configured"):
        next(cm.get_db())


def test_session_signing_fails_closed_without_a_configured_secret(monkeypatch):
    for key in ("SESSION_COOKIE_SECRET", "APP_SECRET", "SECRET_KEY"):
        monkeypatch.delenv(key, raising=False)

    with pytest.raises(RuntimeError, match="not configured"):
        cm.auth_service.sign_token({"role": "admin"})
    assert cm.auth_service.verify_token("e30.invalid") is None


def test_auth_cookies_default_to_secure_and_allow_explicit_local_override(monkeypatch):
    monkeypatch.delenv("COOKIE_SECURE", raising=False)
    assert cm._secure_cookies()

    monkeypatch.setenv("COOKIE_SECURE", "false")
    assert not cm._secure_cookies()


def test_admin_login_does_not_accept_the_hardcoded_default_password(monkeypatch):
    monkeypatch.setenv("ADMIN_EMAIL", "owner@example.com")
    monkeypatch.setenv("ADMIN_EMAILS", "")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    assert cm._resolve_credentials(None, "owner@example.com", "password123") is None


def test_admin_login_records_failed_attempts_in_login_throttle(monkeypatch):
    recorded = []
    monkeypatch.setattr(cm.login_throttle, "locked", lambda db, *keys: 0)

    def record_failure(db, *keys):
        recorded.extend(keys)
        return 0

    monkeypatch.setattr(cm.login_throttle, "fail", record_failure)
    monkeypatch.setattr(cm, "_resolve_credentials", lambda *args: None)
    request = _request()
    request.scope["client"] = ("127.0.0.1", 12345)

    response = asyncio.run(cm.api_login(
        "owner@example.com", "wrong", request=request, db=object()))

    assert response.status_code == 303
    assert "admin:owner@example.com" in recorded
    assert "ip:127.0.0.1" in recorded


def test_admin_otp_resend_stops_when_rate_limited(monkeypatch):
    monkeypatch.setattr(
        cm.auth_service, "pending_from_token",
        lambda token: {"role": "admin", "id": 0, "email": "owner@example.com"},
    )
    monkeypatch.setattr(cm.login_throttle, "locked", lambda db, *keys: 120)
    monkeypatch.setattr(
        cm.auth_service, "generate_otp",
        lambda: pytest.fail("A rate-limited resend must not create another code"),
    )
    request = _request(headers={"cookie": "otp_pending=valid-token"})

    response = asyncio.run(cm.api_resend_otp(request, db=object()))

    assert response.status_code == 303
    assert "Too%20many%20codes%20requested" in response.headers["location"]


def test_forgot_password_delivery_failure_does_not_log_email(monkeypatch, caplog):
    monkeypatch.setattr(cm.login_throttle, "locked", lambda db, *keys: 0)
    monkeypatch.setattr(cm.login_throttle, "fail", lambda db, *keys: 0)
    monkeypatch.setattr(
        cm.portal_service, "client_by_email",
        lambda db, email: {"id": 5, "email": email, "name": "Test Customer"},
    )
    monkeypatch.setattr(cm.auth_service, "generate_otp", lambda: "123456")
    monkeypatch.setattr(cm.portal_service, "store_otp", lambda *args: None)

    async def failed_delivery(*args):
        return False, "delivery failed"

    monkeypatch.setattr(cm, "_deliver_portal_code", failed_delivery)
    caplog.set_level("WARNING")

    asyncio.run(cm.portal_forgot_submit(
        _request(), email="customer@example.com", db=object()))

    assert "customer@example.com" not in caplog.text


def test_materials_picker_submit_rejects_malformed_and_oversized_items():
    with pytest.raises(HTTPException) as malformed:
        asyncio.run(cm.materials_picker_submit(_request(), items="{"))
    assert malformed.value.status_code == 400

    with pytest.raises(HTTPException) as oversized:
        asyncio.run(cm.materials_picker_submit(
            _request(), items="x" * 250_001))
    assert oversized.value.status_code == 413


def test_materials_picker_price_rejects_non_object_items():
    with pytest.raises(HTTPException) as invalid:
        asyncio.run(cm.materials_picker_price(_request(), items='["not-an-object"]'))
    assert invalid.value.status_code == 400


def test_materials_picker_submit_requires_a_reachable_contact(monkeypatch):
    monkeypatch.setattr(cm.material_picker, "price_list", lambda items: {
        "lines": [{"qty": 1}], "subtotal": 0, "count": 1,
    })
    with pytest.raises(HTTPException) as invalid:
        asyncio.run(cm.materials_picker_submit(
            _request(), name="Test Customer", email="", phone="", items='[{}]',
            db=object()))
    assert invalid.value.status_code == 400


def test_materials_picker_submit_does_not_claim_success_when_lead_write_fails(
        monkeypatch, caplog):
    monkeypatch.setattr(cm.material_picker, "price_list", lambda items: {
        "lines": [{"qty": 1, "extended": 100}], "subtotal": 100, "count": 1,
    })
    monkeypatch.setattr(cm.material_picker, "submission_creates_lead", lambda: True)

    def fail_intake(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(cm.lead_intake, "intake_lead", fail_intake)
    with pytest.raises(HTTPException) as failed:
        asyncio.run(cm.materials_picker_submit(
            _request(), email="customer@example.com", phone="", items='[{}]',
            db=object()))
    assert failed.value.status_code == 503
    assert "Could not save your list" in failed.value.detail
    assert "database down" not in caplog.text


def test_materials_picker_submit_reports_disabled_lead_capture(monkeypatch):
    monkeypatch.setattr(cm.material_picker, "price_list", lambda items: {
        "lines": [{"qty": 1}], "subtotal": 0, "count": 1,
    })
    monkeypatch.setattr(cm.material_picker, "submission_creates_lead", lambda: False)
    with pytest.raises(HTTPException) as disabled:
        asyncio.run(cm.materials_picker_submit(
            _request(), email="customer@example.com", phone="", items='[{}]',
            db=object()))
    assert disabled.value.status_code == 503


def test_material_picker_rejects_nonfinite_and_excessive_quantities(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    for quantity in ("1e309", 10001):
        with pytest.raises(ValueError, match="quantity"):
            cm.material_picker.price_list([
                {"item_number": "SKU-1", "qty": quantity},
            ])


def test_vision_quote_upload_reads_only_the_configured_limit(monkeypatch):
    import vision_quote

    monkeypatch.setattr(vision_quote, "is_enabled", lambda: True)
    monkeypatch.setattr(cm, "_vision_quote_throttled", lambda ip: False)

    class OversizedPhoto:
        async def read(self, size):
            assert size == cm.VISION_QUOTE_MAX_UPLOAD_BYTES + 1
            return b"x" * size

    with pytest.raises(HTTPException) as oversized:
        asyncio.run(cm.vision_quote_endpoint(
            _request(), photo=OversizedPhoto(), sqft=None))
    assert oversized.value.status_code == 413


def test_client_ip_ignores_forwarded_headers_from_untrusted_peers(monkeypatch):
    monkeypatch.delenv("TRUSTED_PROXY_CIDRS", raising=False)
    cm._trusted_proxy_networks.cache_clear()
    request = _request(
        headers={
            "cf-connecting-ip": "198.51.100.10",
            "x-forwarded-for": "192.0.2.1",
        },
        client=("203.0.113.8", 443),
    )
    assert cm._client_ip(request) == "203.0.113.8"


def test_client_ip_uses_forwarded_chain_only_from_trusted_proxies(monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_CIDRS", "127.0.0.1/32,10.0.0.3/32")
    cm._trusted_proxy_networks.cache_clear()
    request = _request(
        headers={"x-forwarded-for": "198.51.100.10, 10.0.0.3"},
        client=("127.0.0.1", 443),
    )
    try:
        assert cm._client_ip(request) == "198.51.100.10"
    finally:
        cm._trusted_proxy_networks.cache_clear()


def test_vision_quote_cache_includes_square_footage(monkeypatch):
    import google_vision
    import vision_quote

    monkeypatch.setattr(vision_quote, "is_enabled", lambda: True)
    monkeypatch.setattr(cm, "_vision_quote_throttled", lambda ip: False)
    monkeypatch.setattr(google_vision, "image_fingerprint", lambda data: "same-photo")
    monkeypatch.setattr(google_vision, "annotate", lambda data: {"labels": []})
    monkeypatch.setattr(
        vision_quote, "quote_from_vision",
        lambda analysis, sqft: {"available": True, "sqft": sqft},
    )
    monkeypatch.setattr(cm, "_vision_quote_cache", {})

    class Photo:
        async def read(self, size):
            return b"photo"

    first = asyncio.run(cm.vision_quote_endpoint(
        _request(), photo=Photo(), sqft=1000))
    second = asyncio.run(cm.vision_quote_endpoint(
        _request(), photo=Photo(), sqft=2000))
    assert json.loads(first.body)["sqft"] == 1000
    assert json.loads(second.body)["sqft"] == 2000


def test_materials_address_estimate_is_rate_limited_before_property_lookup(monkeypatch):
    monkeypatch.setattr(cm.material_picker, "price_list", lambda items: {
        "lines": [], "subtotal": 0, "count": 0,
    })
    monkeypatch.setattr(cm, "_materials_quote_throttled", lambda ip: True)

    def fail_lookup(address):
        raise AssertionError("paid lookup must not run")

    monkeypatch.setattr(cm.property_service, "lookup_address", fail_lookup)
    with pytest.raises(HTTPException) as limited:
        asyncio.run(cm.materials_picker_quote(
            _request(), items="[]", address="123 Main St, City, VA 23456",
            project_type="Roofing", sqft="", db=object()))
    assert limited.value.status_code == 429


def test_embed_quote_rejects_invalid_email_before_property_lookup(monkeypatch):
    def fail_lookup(address):
        raise AssertionError("invalid contact details must not trigger lookups")

    monkeypatch.setattr(cm.property_service, "lookup_address", fail_lookup)
    response = asyncio.run(cm.embed_quote_submit(
        _request(path="/embed/quote"), name="Test Customer", phone="",
        email="not-an-email", address="123 Main St, City, VA 23456",
        project_type="Roofing", sqft="", company_website="",
        db=object()))
    assert response.status_code == 422


def test_admin_otp_verification_locks_the_code_row(monkeypatch):
    monkeypatch.setattr(
        cm.auth_service, "pending_from_token",
        lambda token: {"role": "admin", "id": 0, "email": "owner@example.com"},
    )
    monkeypatch.setattr(cm.auth_service, "verify_otp", lambda *args: True)
    monkeypatch.setenv("APP_SECRET", "test-session-secret")
    db = _QueryCaptureDB({
        "id": 7, "expires_at": None, "attempts": 0, "code_hash": "test-hash",
    })

    response = asyncio.run(cm.api_verify_otp(_request(), "123456", db=db))

    assert response.status_code == 303
    select = next(query for query in db.queries if "SELECT * FROM login_otps" in query)
    assert "FOR UPDATE" in select.upper()


def test_crew_reset_otp_verification_locks_the_code_row(monkeypatch):
    monkeypatch.setattr(cm.auth_service, "verify_otp", lambda *args: True)
    db = _QueryCaptureDB({
        "id": 9, "expires_at": None, "attempts": 0, "code_hash": "test-hash",
    })

    ok, _ = cm._crew_verify_otp(db, 3, "123456")

    assert ok
    select = next(query for query in db.queries if "SELECT * FROM login_otps" in query)
    assert "FOR UPDATE" in select.upper()


def test_google_oauth_callback_rejects_state_mismatch_and_clears_state(monkeypatch):
    monkeypatch.setattr(
        cm.google_oauth, "handle_google_callback",
        lambda *args: pytest.fail("OAuth code must not be exchanged"),
    )
    request = _request(headers={
        "cookie": "google_oauth_state=expected; google_oauth_service=construction",
    })

    response = asyncio.run(cm.google_oauth_callback(
        request, code="authorization-code", state="attacker-controlled",
    ))

    assert response.status_code == 303
    assert "Google%20sign-in%20could%20not%20be%20verified" in response.headers["location"]
    assert any("google_oauth_state" in value for value in response.headers.getlist("set-cookie"))


def test_google_oauth_callback_rejects_tampered_service_cookie(monkeypatch):
    monkeypatch.setattr(
        cm.google_oauth, "handle_google_callback",
        lambda *args: pytest.fail("OAuth code must not be exchanged"),
    )
    request = _request(headers={
        "cookie": "google_oauth_state=expected; google_oauth_service=hosts",
    })

    response = asyncio.run(cm.google_oauth_callback(
        request, code="authorization-code", state="expected",
    ))

    assert response.status_code == 303
    assert "Invalid%20Google%20OAuth%20service" in response.headers["location"]


def test_google_oauth_rejects_unverified_email_before_saving_tokens(monkeypatch):
    saved = []
    monkeypatch.setattr(
        cm.google_oauth, "exchange_code_for_tokens",
        lambda *args: {"access_token": "test-access-token", "expires_in": 3600},
    )
    monkeypatch.setattr(
        cm.google_oauth, "get_user_info",
        lambda *args: {"email": "customer@example.com", "email_verified": False},
    )
    monkeypatch.setattr(
        cm.google_oauth, "save_google_tokens",
        lambda **kwargs: saved.append(kwargs),
    )

    with pytest.raises(ValueError, match="not verified"):
        cm.google_oauth.handle_google_callback("construction", "code", "state")
    assert saved == []


def test_google_token_refresh_failure_does_not_log_email(monkeypatch, capsys):
    monkeypatch.setattr(
        cm.google_oauth, "get_google_tokens",
        lambda *args: {
            "expires_at": 0,
            "refresh_token": "test-refresh-token",
            "access_token": "expired-token",
        },
    )
    monkeypatch.setattr(
        cm.google_oauth, "refresh_access_token",
        lambda *args: (_ for _ in ()).throw(RuntimeError("provider failure")),
    )

    assert cm.google_oauth.get_valid_access_token(
        "construction", "customer@example.com"
    ) is None
    assert "customer@example.com" not in capsys.readouterr().out


def test_legacy_tidy_webhook_is_retired_but_token_route_remains():
    paths = {getattr(route, "path", None) for route in cm.app.routes}
    assert "/api/webhooks/tidy" not in paths
    assert "/api/webhooks/tidy/{token}" in paths


def test_tokenized_tidy_webhook_does_not_log_customer_payload(monkeypatch, capsys):
    import tidy_webhook

    payload = {
        "name": "job.completed",
        "data": {"object": {"customer_email": "customer@example.com",
                            "customer_phone": "+15555550100"}},
    }
    monkeypatch.setenv("TIDY_WEBHOOK_TOKEN", "test-token")
    monkeypatch.setattr(tidy_webhook, "record", lambda db, value: {"ok": True})

    response = asyncio.run(cm.tidy_webhook_receiver(
        "test-token",
        _request(body=json.dumps(payload).encode("utf-8"),
                 path="/api/webhooks/tidy/test-token"),
        object(),
    ))

    captured = capsys.readouterr().out
    assert "event stored" in captured
    assert "customer@example.com" not in captured
    assert "+15555550100" not in captured
    assert response.status_code == 200


def test_tidy_webhook_rejects_malformed_payloads(monkeypatch):
    monkeypatch.setenv("TIDY_WEBHOOK_TOKEN", "test-token")

    invalid_json = asyncio.run(cm.tidy_webhook_receiver(
        "test-token",
        _request(body=b"{", path="/api/webhooks/tidy/test-token"),
        object(),
    ))
    non_object = asyncio.run(cm.tidy_webhook_receiver(
        "test-token",
        _request(body=b"[]", path="/api/webhooks/tidy/test-token"),
        object(),
    ))

    assert invalid_json.status_code == 400
    assert non_object.status_code == 400


def test_tidy_webhook_returns_server_error_when_storage_fails(monkeypatch):
    import tidy_webhook

    monkeypatch.setenv("TIDY_WEBHOOK_TOKEN", "test-token")

    def _fail(*args, **kwargs):
        raise RuntimeError("private payload data")

    monkeypatch.setattr(tidy_webhook, "record", _fail)
    response = asyncio.run(cm.tidy_webhook_receiver(
        "test-token",
        _request(body=b'{"name":"job.completed"}',
                 path="/api/webhooks/tidy/test-token"),
        object(),
    ))

    assert response.status_code == 500
    assert b"private payload data" not in response.body


def test_website_lead_webhook_requires_json_object(monkeypatch):
    monkeypatch.setenv("LEADS_WEBHOOK_SECRET", _TEST_LEAD_WEBHOOK_SECRET)
    request = _signed_lead_request(b"[]")
    with pytest.raises(Exception) as exc:
        asyncio.run(cm.website_lead_webhook(
            request, object()))
    assert getattr(exc.value, "status_code", None) == 400


def test_website_lead_webhook_rejects_non_string_fields(monkeypatch):
    monkeypatch.setenv("LEADS_WEBHOOK_SECRET", _TEST_LEAD_WEBHOOK_SECRET)
    body = b'{"name":["Test Customer"]}'
    with pytest.raises(Exception) as exc:
        asyncio.run(cm.website_lead_webhook(
            _signed_lead_request(body), object()))
    assert getattr(exc.value, "status_code", None) == 400


def test_website_lead_webhook_does_not_forward_arbitrary_payload_fields(monkeypatch):
    monkeypatch.setenv("LEADS_WEBHOOK_SECRET", _TEST_LEAD_WEBHOOK_SECRET)
    captured = {}

    def _intake(db, **kwargs):
        captured.update(kwargs)
        return {"lead_id": 123, "created": False}

    monkeypatch.setattr(cm.lead_intake, "intake_lead", _intake)
    payload = {
        "name": "Test Customer",
        "phone": "+15555550100",
        "company": "broom",
        "status": "won",
        "id": 99,
        "do_not_contact": False,
        "budget": "1000",
        "timeline": "soon",
    }

    response = asyncio.run(cm.website_lead_webhook(
        _signed_lead_request(json.dumps(payload).encode()), object()))

    assert response.status_code == 200
    assert captured["company"] == "construction"
    assert captured["source"] == "website_webhook"
    assert captured["extra"] == {"budget": "1000", "timeline": "soon"}


def test_website_lead_webhook_fails_closed_without_a_secret(monkeypatch):
    monkeypatch.delenv("LEADS_WEBHOOK_SECRET", raising=False)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(cm.website_lead_webhook(
            _request(body=b"{}", path="/api/webhooks/leads"), object()))
    assert exc.value.status_code == 503


def test_website_lead_webhook_rejects_bad_signatures(monkeypatch):
    monkeypatch.setenv("LEADS_WEBHOOK_SECRET", _TEST_LEAD_WEBHOOK_SECRET)
    request = _request(
        headers={"X-Lead-Signature": "t=1,v1=invalid"},
        body=b"{}",
        path="/api/webhooks/leads",
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(cm.website_lead_webhook(request, object()))
    assert exc.value.status_code == 401


def test_lead_intake_extra_fields_cannot_override_identity_or_policy(monkeypatch):
    from bizstack_leads import intake as lead_intake, lifecycle

    captured = {}
    monkeypatch.setattr(lead_intake.store, "find_duplicate", lambda *a, **k: None)
    monkeypatch.setattr(
        lead_intake.store, "insert_lead",
        lambda db, fields: captured.update(fields) or 42,
    )
    monkeypatch.setattr(
        lead_intake.store, "recompute",
        lambda db, lead_id: {"next_action": "first_touch"},
    )
    monkeypatch.setattr(lead_intake, "_sync_to_zoho_comprehensive", lambda *a, **k: None)

    lead_intake.intake_lead(
        object(), company="construction", source="website",
        name="Test Customer", phone="+15555550100",
        extra={
            "id": 7, "company": "broom", "source": "attacker",
            "status": "won", "do_not_contact": False, "budget": "1000",
        },
    )

    assert captured["company"] == "construction"
    assert captured["source"] == "website"
    assert captured["status"] == lifecycle.NEW
    assert "id" not in captured
    assert "do_not_contact" not in captured
    assert captured["budget"] == "1000"


def test_bid_webhook_rejects_non_object_payload(monkeypatch):
    import bid_opportunities

    secret = "test-bid-secret"
    raw = b"[]"
    monkeypatch.setenv("BIDS_WEBHOOK_SECRET", secret)
    with pytest.raises(Exception) as exc:
        asyncio.run(cm.bids_webhook(_request(
            body=raw,
            headers={"X-Bids-Signature": bid_opportunities.sign_payload(raw.decode(), secret)},
            path="/api/webhooks/bids",
        ), object()))
    assert getattr(exc.value, "status_code", None) == 400


def test_bid_webhook_returns_retryable_status_for_row_errors(monkeypatch):
    import bid_opportunities

    secret = "test-bid-secret"
    raw = b'{"bids":[{"name":"Test Bid"}]}'
    monkeypatch.setenv("BIDS_WEBHOOK_SECRET", secret)
    monkeypatch.setattr(
        bid_opportunities, "upsert_from_webhook",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("private data")),
    )

    class _RollbackDB:
        def __init__(self):
            self.rollbacks = 0

        def rollback(self):
            self.rollbacks += 1

    db = _RollbackDB()
    response = asyncio.run(cm.bids_webhook(_request(
        body=raw,
        headers={"X-Bids-Signature": bid_opportunities.sign_payload(raw.decode(), secret)},
        path="/api/webhooks/bids",
    ), db))

    assert response.status_code == 500
    assert b"private data" not in response.body
    assert db.rollbacks == 1


def test_bid_webhook_upsert_includes_external_url(monkeypatch):
    import bid_opportunities

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, query, params):
            self.query, self.params = query, params

        def fetchone(self):
            return {"id": 11, "inserted": True}

    class _DB:
        def __init__(self):
            self.cur = _Cursor()

        def cursor(self):
            return self.cur

        def commit(self):
            return None

    db = _DB()
    bid_opportunities.upsert_from_webhook(
        db, {"name": "Test Bid", "external_url": "https://example.com/bid"})

    assert "external_url" in db.cur.query
    assert "https://example.com/bid" in db.cur.params


def test_zoho_webhook_reports_unimplemented_processing():
    with pytest.raises(Exception) as exc:
        asyncio.run(cm.zoho_webhook())
    assert getattr(exc.value, "status_code", None) == 501


class _PortalDB:
    def __init__(self, value):
        self.value = value
        self.linked = []

    def cursor(self):
        outer = self

        class _Cur:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=()):
                assert "app_settings" in sql
                assert params == ("project_35_bid_id",)

            def fetchone(self):
                return {"value": outer.value} if outer.value is not None else None

        return _Cur()


def test_project_portal_links_the_synthetic_bid_not_the_project(monkeypatch):
    db = _PortalDB("999")
    monkeypatch.setattr(
        portal_service, "ensure_client_for_bid",
        lambda conn, bid: {"client_id": 5, "email": "client@example.com",
                           "created": True, "password": "pw"})
    monkeypatch.setattr(
        portal_service, "link_bid",
        lambda conn, client_id, bid_id: db.linked.append((client_id, bid_id)))

    result = job_documents.provision_portal_account(db, {
        "id": 35, "source": "project", "contact_email": "client@example.com",
        "contact_name": "Test Client", "name": "Kitchen and Bath",
    })

    assert result["email"] == "client@example.com"
    assert db.linked == [(5, 999)]


def test_project_portal_refuses_when_there_is_no_signing_request(monkeypatch):
    db = _PortalDB(None)
    monkeypatch.setattr(
        portal_service, "link_bid",
        lambda conn, client_id, bid_id: db.linked.append((client_id, bid_id)))

    result = job_documents.provision_portal_account(db, {
        "id": 35, "source": "project", "contact_email": "client@example.com",
        "contact_name": "Test Client", "name": "Kitchen and Bath",
    })

    assert result["created"] is False
    assert "signing request" in result["error"]
    assert db.linked == []
