"""Unit tests for the BuildStack WhatsApp transport (no database needed)."""
import hashlib
import hmac
import json

import pytest

import whatsapp_service


def _signed(raw: bytes, secret: str = "test-app-secret") -> str:
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def _payload(text: str = "I need a roof estimate") -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "waba-1",
            "changes": [{
                "field": "messages",
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"display_phone_number": "17578469275", "phone_number_id": "222222"},
                    "contacts": [{"profile": {"name": "Test Customer"}, "wa_id": "15555550100"}],
                    "messages": [{
                        "from": "15555550100",
                        "id": "wamid.test.1",
                        "timestamp": "1700000000",
                        "type": "text",
                        "text": {"body": text},
                    }],
                },
            }],
        }],
    }


class TestParsing:
    def test_flattens_text_message(self):
        [msg] = whatsapp_service.parse_updates(_payload())
        assert msg["from"] == "15555550100"
        assert msg["name"] == "Test Customer"
        assert msg["text"] == "I need a roof estimate"
        assert msg["message_id"] == "wamid.test.1"

    def test_status_updates_are_ignored(self):
        payload = {"entry": [{"changes": [{"value": {"statuses": [{"id": "x", "status": "read"}]}}]}]}
        assert whatsapp_service.parse_updates(payload) == []

    def test_interactive_reply_uses_the_title(self):
        payload = _payload()
        msg = payload["entry"][0]["changes"][0]["value"]["messages"][0]
        msg.pop("text")
        msg["type"] = "interactive"
        msg["interactive"] = {"button_reply": {"id": "b1", "title": "Get an estimate"}}
        assert whatsapp_service.parse_updates(payload)[0]["text"] == "Get an estimate"


class TestSignature:
    def test_accepts_meta_hmac(self):
        raw = b'{"hello": "world"}'
        assert whatsapp_service.signature_valid(raw, _signed(raw), secret="test-app-secret") is True

    def test_rejects_tampered_body(self):
        raw = b'{"hello": "world"}'
        assert whatsapp_service.signature_valid(raw + b"x", _signed(raw), secret="test-app-secret") is False

    def test_fails_closed_without_secret(self):
        raw = b"{}"
        assert whatsapp_service.signature_valid(raw, _signed(raw), secret="") is False


class TestSend:
    def test_sends_to_the_configured_number(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_TOKEN", "tok")
        monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "222222")
        calls = []

        class Resp:
            ok = True
            status_code = 200
            text = ""

        def fake_post(url, json=None, headers=None, timeout=None):
            calls.append((url, json, headers))
            return Resp()

        monkeypatch.setattr(whatsapp_service.requests, "post", fake_post)
        assert whatsapp_service.send_message("+1 (555) 555-0100", "Hello") is True
        url, payload, headers = calls[0]
        assert url.endswith("/222222/messages")
        assert payload["to"] == "15555550100"
        assert payload["text"]["body"] == "Hello"
        assert headers["Authorization"] == "Bearer tok"

    def test_no_credentials_means_no_request(self, monkeypatch):
        monkeypatch.delenv("WHATSAPP_TOKEN", raising=False)
        monkeypatch.delenv("WHATSAPP_PHONE_NUMBER_ID", raising=False)
        assert whatsapp_service.send_message("+15555550100", "Hello") is False

    def test_graph_error_is_reported_as_false(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_TOKEN", "tok")
        monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "222222")

        class Resp:
            ok = False
            status_code = 401
            text = "bad token"

        monkeypatch.setattr(whatsapp_service.requests, "post", lambda *a, **k: Resp())
        assert whatsapp_service.send_message("+15555550100", "Hello") is False


class _FakeCursor:
    def __init__(self, db):
        self.db = db
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.db.queries.append((" ".join(str(sql).split()), params))
        if "FROM leads" in str(sql):
            self._rows = []
        else:
            self._rows = []

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakeDB:
    def __init__(self):
        self.queries = []
        self.commits = 0

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


class TestWebhookWiring:
    def test_signed_message_is_logged_and_answered(self, monkeypatch):
        from fastapi.testclient import TestClient

        import construction_main as main

        monkeypatch.setenv("WHATSAPP_APP_SECRET", "test-app-secret")
        monkeypatch.setenv("WHATSAPP_TOKEN", "tok")
        monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "222222")
        db = _FakeDB()
        main.app.dependency_overrides[main.get_db] = lambda: db
        try:
            monkeypatch.setattr(main.suppression, "check_outbound", lambda *a, **k: (True, ""))
            monkeypatch.setattr(main, "build_tool_handlers", lambda db, stripe: {})

            class Agent:
                def __init__(self, **kwargs):
                    pass

                def process_inbound_text(self, context):
                    return "Happy to help with the estimate."

            monkeypatch.setattr(main, "BusinessAIAgent", Agent)
            sent = []
            monkeypatch.setattr(main.whatsapp_service, "send_message",
                                lambda to, body, **kw: sent.append((to, body)) or True)
            raw = json.dumps(_payload()).encode()
            resp = TestClient(main.app).post(
                "/comms/whatsapp-webhook", content=raw,
                headers={"content-type": "application/json",
                         "x-hub-signature-256": _signed(raw, "test-app-secret")})
            assert resp.status_code == 200, resp.text
            sql = "\n".join(s for s, _ in db.queries)
            assert "INSERT INTO comms_logs" in sql
            assert sent == [("+15555550100", "Happy to help with the estimate.")]
        finally:
            main.app.dependency_overrides.pop(main.get_db, None)

    def test_unsigned_message_is_rejected(self, monkeypatch):
        from fastapi.testclient import TestClient

        import construction_main as main

        monkeypatch.setenv("WHATSAPP_APP_SECRET", "test-app-secret")
        db = _FakeDB()
        main.app.dependency_overrides[main.get_db] = lambda: db
        try:
            resp = TestClient(main.app).post(
                "/comms/whatsapp-webhook", content=json.dumps(_payload()),
                headers={"content-type": "application/json"})
            assert resp.status_code == 403
            assert db.queries == []
        finally:
            main.app.dependency_overrides.pop(main.get_db, None)
