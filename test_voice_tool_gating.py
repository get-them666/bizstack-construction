"""Voice tool authorization + Vapi LLM endpoint regression tests.

The phone/voice path is reachable by strangers. Back-office tools (accounting,
lead list, outbound SMS/email/calls, crew, inventory) must stay off both the
SWML/SWAIG and Vapi custom-LLM tool lists unless VOICE_OWNER_TOOLS_ENABLED is
set. The Vapi LLM endpoint must also require its shared key whenever one is
configured.
"""

import asyncio
import json

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

import construction_main as main
import vapi_service


OWNER_ONLY = [
    "send_sms_message",
    "send_email_message",
    "create_deposit_link",
    "list_leads",
    "update_lead_status",
    "list_crew",
    "lookup_crew_timesheets",
    "get_accounting_summary",
    "get_business_summary",
    "make_outbound_call",
    "get_inventory",
    "update_inventory",
    "reorder_report",
    "find_people",
]

GUEST_TOOLS = [
    "register_lead",
    "lookup_leads",
    "estimate_materials",
    "get_material_price",
    "search_materials",
    "lookup_permits",
    "lookup_property",
    "quote_project",
    "navigation_guide",
]


def _request(path="/api/voice/tool", body=b"{}", headers=None):
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode())
                    for k, v in (headers or {"content-type": "application/json"}).items()],
        "client": ("127.0.0.1", 12345),
    }
    return Request(scope, receive)


def _swml_function_names(monkeypatch):
    monkeypatch.setenv("INBOUND_WEBHOOK_SECRET", "test-secret")
    monkeypatch.setenv("APP_BASE_URL", "https://construction.example.test")
    swml = main._build_voice_swml("test prompt")
    return {
        f["function"]
        for f in swml["sections"]["main"][1]["ai"]["SWAIG"]["functions"]
    }


def test_guest_voice_tool_list_excludes_back_office_tools(monkeypatch):
    monkeypatch.delenv("VOICE_OWNER_TOOLS_ENABLED", raising=False)
    allowlist = main._voice_tool_allowlist()
    assert allowlist == set(GUEST_TOOLS)
    for name in OWNER_ONLY:
        assert name in main.VOICE_ALLOWED_TOOLS
        assert name not in allowlist


def test_owner_voice_tools_are_opt_in(monkeypatch):
    for value in ("1", "true", "yes", "on"):
        monkeypatch.setenv("VOICE_OWNER_TOOLS_ENABLED", value)
        assert main._voice_tool_allowlist() == set(main.VOICE_ALLOWED_TOOLS)
    for value in ("0", "false", "no", "off", ""):
        monkeypatch.setenv("VOICE_OWNER_TOOLS_ENABLED", value)
        assert main._voice_tool_allowlist() == set(GUEST_TOOLS)


def test_swml_and_openai_tools_only_offer_guest_tools_by_default(monkeypatch):
    monkeypatch.delenv("VOICE_OWNER_TOOLS_ENABLED", raising=False)
    names = _swml_function_names(monkeypatch)
    assert set(GUEST_TOOLS) <= names
    assert not (set(OWNER_ONLY) & names)
    openai_names = {
        t["function"]["name"] for t in main._voice_openai_tools()
    }
    assert openai_names == set(GUEST_TOOLS)


def test_swml_and_openai_tools_offer_owner_tools_when_enabled(monkeypatch):
    monkeypatch.setenv("VOICE_OWNER_TOOLS_ENABLED", "1")
    names = _swml_function_names(monkeypatch)
    assert set(OWNER_ONLY) <= names
    openai_names = {
        t["function"]["name"] for t in main._voice_openai_tools()
    }
    assert openai_names == set(main.VOICE_ALLOWED_TOOLS)


def test_voice_dispatch_refuses_owner_tool_by_default(monkeypatch):
    monkeypatch.delenv("VOICE_OWNER_TOOLS_ENABLED", raising=False)

    def must_not_build(*args, **kwargs):
        pytest.fail("restricted tool handler must not be built or invoked")

    monkeypatch.setattr(main, "build_tool_handlers", must_not_build)
    reply = main._voice_tool_dispatch(object(), "get_accounting_summary", {})
    assert "isn't something I can do" in reply


def test_voice_tool_route_refuses_owner_tool_from_live_call(monkeypatch):
    monkeypatch.delenv("VOICE_OWNER_TOOLS_ENABLED", raising=False)
    monkeypatch.setattr(main, "_verify_inbound_webhook", lambda request: None)
    monkeypatch.setattr(main, "_voice_tool_authorized", lambda request, payload: True)

    def must_not_build(*args, **kwargs):
        pytest.fail("restricted tool handler must not be built or invoked")

    monkeypatch.setattr(main, "build_tool_handlers", must_not_build)
    payload = {"function": "update_inventory", "argument": {"parsed": [{"item_name": "x"}]}}
    request = _request(body=json.dumps(payload).encode())
    response = asyncio.run(main.voice_tool(request, _webhook_auth=None, db=object()))
    body = json.loads(response.body)
    assert "isn't something I can do" in body["response"]


def test_vapi_llm_requires_configured_secret(monkeypatch):
    monkeypatch.setenv("VAPI_WEBHOOK_SECRET", "test-vapi-llm-secret")
    monkeypatch.delenv("VAPI_LLM_SECRET", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.delenv("VOICE_BASE_URL", raising=False)
    monkeypatch.setattr(main, "_vapi_assistant_text", lambda *a, **k: "hello")
    main.app.dependency_overrides[main.get_db] = lambda: object()
    try:
        client = TestClient(main.app, raise_server_exceptions=True)
        payload = {"messages": [{"role": "user", "content": "Hi"}]}

        assert client.post("/vapi/llm", json=payload).status_code == 401
        assert client.post("/vapi/llm", json=payload,
                           params={"key": "wrong"}).status_code == 401
        ok = client.post("/vapi/llm", json=payload,
                         params={"key": "test-vapi-llm-secret"})
        assert ok.status_code == 200
        assert ok.json()["choices"][0]["message"]["content"] == "hello"
        ok_header = client.post("/vapi/llm/chat/completions", json=payload,
                                headers={"x-vapi-secret": "test-vapi-llm-secret"})
        assert ok_header.status_code == 200
    finally:
        main.app.dependency_overrides.pop(main.get_db, None)


def test_vapi_llm_secret_prefers_dedicated_variable(monkeypatch):
    monkeypatch.setenv("VAPI_WEBHOOK_SECRET", "webhook-secret")
    monkeypatch.setenv("VAPI_LLM_SECRET", "dedicated-secret")
    assert main._vapi_llm_secret() == "dedicated-secret"
    request = _request(path="/vapi/llm", body=b"{}",
                       headers={"content-type": "application/json",
                                "x-vapi-secret": "webhook-secret"})
    with pytest.raises(HTTPException) as exc:
        main._verify_vapi_llm(request)
    assert exc.value.status_code == 401


def test_vapi_service_llm_url_carries_secret_and_logs_redact_it(monkeypatch):
    monkeypatch.setenv("VAPI_LLM_SECRET", "dedicated-secret")
    service = vapi_service.VapiService(default_base="https://construction.example.test")
    url = service._llm_url()
    assert url.startswith("https://construction.example.test/vapi/llm?")
    assert "key=dedicated-secret" in url
    assert "dedicated-secret" not in service._display_url(url)
    assert "***" in service._display_url(url)


def test_vapi_service_sync_patches_assistant_with_authenticated_url(monkeypatch):
    monkeypatch.setenv("VAPI_API_KEY", "key")
    monkeypatch.setenv("VAPI_LLM_SECRET", "dedicated-secret")
    service = vapi_service.VapiService(default_base="https://construction.example.test")
    calls = []
    seen = {}

    def fake_request(method, path, body=None):
        calls.append((method, path, body))
        if method == "GET":
            return {"id": "asst-1", "model": {
                "provider": "custom-llm", "model": "voice-agent",
                "url": "https://construction.example.test/vapi/llm",
            }}
        seen["body"] = body
        return {}

    monkeypatch.setattr(service, "_request", fake_request)
    service._sync_assistant_url("asst-1")
    assert [c[0] for c in calls] == ["GET", "PATCH"]
    url = seen["body"]["model"]["url"]
    assert url == "https://construction.example.test/vapi/llm?key=dedicated-secret"
