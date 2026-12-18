"""Regression coverage for the quote-engine audit fixes.

All fixtures use generic placeholder identities (see AGENTS.md §11).
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from models import Base, PricingRule, Quote, QuotePricingRule, QuoteStatus
from schemas import CleaningVisionSchema, PricingRequest, VisionAnalysisRequest


@pytest.fixture
def quote_engine(tmp_path, monkeypatch):
    database_url = f"sqlite:///{tmp_path / 'quote-engine-test.db'}"
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("QUOTE_ACCESS_SECRET", "test-quote-access-secret-at-least-32-bytes")
    monkeypatch.setenv("QUOTE_ENGINE_ADMIN_USERNAME", "test-admin")
    monkeypatch.setenv("QUOTE_ENGINE_ADMIN_PASSWORD", "test-admin-password")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("ZELLE_HANDLE", "pay@example.com")
    monkeypatch.setenv("ACH_ROUTING", "")
    monkeypatch.setenv("ACH_ACCOUNT", "")
    monkeypatch.setenv("SMTP_PASS", "")
    monkeypatch.setenv("SMTP_USER", "")
    sys.modules.pop("main", None)
    main = importlib.import_module("main")

    engine = create_engine(database_url, connect_args={"check_same_thread": False})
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


def _create_construction_quote(client):
    response = client.post(
        "/api/quote/submit",
        data={
            "customer_name": "Test Customer",
            "customer_email": "customer@example.com",
            "customer_phone": "+15555550100",
            "property_address": "123 Main St",
            "zip_code": "23321",
            "square_footage": "200",
            "brand": "construction",
            "project_type": "kitchen",
            "finish_tier": "standard",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


# ─── Sitemap & customer routes ───────────────────────────────────────────────

def test_sitemap_lists_only_routes_that_return_200(quote_engine):
    _, client, _ = quote_engine
    response = client.get("/sitemap.xml")
    assert response.status_code == 200
    locs = [
        line.split("<loc>", 1)[1].split("</loc>", 1)[0]
        for line in response.text.splitlines()
        if "<loc>" in line
    ]
    assert locs
    for loc in locs:
        parts = urlsplit(loc)
        assert parts.path != "/"
        target = parts.path + (f"?{parts.query}" if parts.query else "")
        follow = client.get(target)
        assert follow.status_code == 200, f"{target} returned {follow.status_code}"


def test_submit_validation_rejects_bad_payloads_and_accepts_broom(quote_engine):
    _, client, _ = quote_engine
    base = {
        "customer_name": "Test Customer",
        "customer_email": "customer@example.com",
        "customer_phone": "+15555550100",
        "property_address": "123 Main St",
        "zip_code": "23321",
        "square_footage": "1200",
        "brand": "construction",
        "project_type": "kitchen",
        "finish_tier": "standard",
    }
    invalid_cases = [
        {"brand": "other"},
        {"zip_code": "1234"},
        {"square_footage": "50"},
        {"project_type": "not_a_project"},
        {"finish_tier": "gold"},
    ]
    for override in invalid_cases:
        response = client.post("/api/quote/submit", data={**base, **override})
        assert response.status_code in (400, 422), (override, response.text)

    broom = {
        "customer_name": "Test Customer",
        "customer_email": "customer@example.com",
        "customer_phone": "+15555550100",
        "property_address": "123 Main St",
        "zip_code": "23321",
        "square_footage": "1200",
        "brand": "broom",
        "bedrooms": "2",
        "bathrooms": "2",
        "service_type": "deep_clean",
        "add_ons": ["inside_oven", "inside_fridge"],
    }
    created = client.post("/api/quote/submit", data=broom)
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["success"] and body["quote_id"] and body["access_token"]


def test_deposit_page_uses_quote_adjustments_and_hides_placeholder_bank_details(
    quote_engine,
):
    main, client, test_sessions = quote_engine
    created = _create_construction_quote(client)
    quote_id = created["quote_id"]
    with test_sessions() as db:
        quote = db.query(main.Quote).filter_by(id=quote_id).one()
        quote.final_price = 4200
        quote.adjustments = [
            {
                "description": "Kitchen labor",
                "quantity": 200,
                "unit_price": 150,
                "line_total": 30000,
            },
            "malformed-legacy-row",
        ]
        db.commit()

    page = client.get(
        f"/deposit-instructions/{quote_id}?access_token={created['access_token']}"
    )
    assert page.status_code == 200
    assert "Kitchen labor" in page.text
    assert "pay@example.com" in page.text
    assert "000000000" not in page.text
    assert "ACH / Bank Transfer" not in page.text


# ─── Vision analysis persistence ─────────────────────────────────────────────

def test_reanalysis_updates_existing_row_and_persists_pricing_adjustments(
    quote_engine, monkeypatch
):
    main, client, test_sessions = quote_engine
    created = _create_construction_quote(client)
    quote_id = created["quote_id"]
    token = created["access_token"]

    with test_sessions() as db:
        db.add(
            main.Photo(
                quote_id=quote_id,
                filename="room.jpg",
                file_path="/tmp/unused-room.jpg",
                file_size=123,
                mime_type="image/jpeg",
            )
        )
        db.commit()

    analysis_payloads = [
        {
            "layout_type": "galley",
            "estimated_cabinet_linear_ft": 10,
            "estimated_countertop_sqft": 20,
            "existing_flooring": "tile",
            "demolition_complexity": "medium",
            "red_flags": ["water_damage"],
            "confidence_score": 0.82,
        },
        {
            "layout_type": "open",
            "estimated_cabinet_linear_ft": 0,
            "estimated_countertop_sqft": 0,
            "existing_flooring": "hardwood",
            "demolition_complexity": "low",
            "red_flags": [],
            "confidence_score": 0.95,
        },
    ]
    providers = [("openai", "gpt-4o-mini"), ("gemini", "gemini-2.0-flash")]
    calls = []

    async def fake_analyze(request, provider="gemini"):
        index = len(calls)
        calls.append((request.quote_id, provider))
        actual_provider, actual_model = providers[index]
        return main.VisionAnalysisResponse(
            success=True,
            quote_id=request.quote_id,
            analysis=analysis_payloads[index],
            raw_response=json.dumps(analysis_payloads[index]),
            confidence_score=analysis_payloads[index]["confidence_score"],
            red_flags=analysis_payloads[index]["red_flags"],
            processing_time_seconds=0.1,
            provider=actual_provider,
            model=actual_model,
        )

    monkeypatch.setattr(main.vision_analyzer, "analyze_photos", fake_analyze)
    headers = {"X-Quote-Access-Token": token}

    first = client.post(
        f"/api/quote/{quote_id}/analyze?provider=gemini", headers=headers
    )
    second = client.post(
        f"/api/quote/{quote_id}/analyze?provider=gemini", headers=headers
    )
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert len(calls) == 2
    assert first.json()["analysis"]["provider"] == "openai"
    assert second.json()["analysis"]["provider"] == "gemini"
    assert second.json()["analysis"]["model"] == "gemini-2.0-flash"
    assert second.json()["pricing"]["adjustments"]

    with test_sessions() as db:
        rows = db.query(main.VisionAnalysis).filter_by(quote_id=quote_id).all()
        assert len(rows) == 1
        assert rows[0].provider == "gemini"
        assert rows[0].model == "gemini-2.0-flash"
        quote = db.query(main.Quote).filter_by(id=quote_id).one()
        assert quote.status == main.QuoteStatus.APPROVED
        assert isinstance(quote.adjustments, list) and quote.adjustments
        assert quote.adjustments[0]["description"]

    detail = client.get(
        f"/api/quote/{quote_id}/detail",
        auth=("test-admin", "test-admin-password"),
    )
    assert detail.status_code == 200
    assert detail.json()["quote"]["adjustments"]


# ─── Admin rules & marketing validation ──────────────────────────────────────

def test_admin_pricing_rule_create_and_update(quote_engine):
    main, client, test_sessions = quote_engine
    auth = ("test-admin", "test-admin-password")

    bad = client.post(
        "/admin/pricing-rules",
        data={"category": "add_on", "name": "Inside Oven", "base_amount": "40"},
        auth=auth,
    )
    assert bad.status_code == 400

    created = client.post(
        "/admin/pricing-rules",
        data={
            "brand": "broom",
            "category": "add_on",
            "name": "Inside Oven",
            "base_amount": "40",
            "project_type": "",
        },
        auth=auth,
    )
    assert created.status_code == 200, created.text
    rule_id = created.json()["rule_id"]
    with test_sessions() as db:
        rule = db.query(main.PricingRule).filter_by(id=rule_id).one()
        assert rule.brand == "broom"
        assert rule.category == "add_on"
        assert rule.base_amount == 40
        assert rule.project_type is None

    updated = client.post(
        "/admin/pricing-rules",
        data={
            "rule_id": str(rule_id),
            "name": "Oven Interior",
            "base_amount": "45",
            "is_active": "false",
        },
        auth=auth,
    )
    assert updated.status_code == 200, updated.text
    with test_sessions() as db:
        rule = db.query(main.PricingRule).filter_by(id=rule_id).one()
        assert rule.name == "Oven Interior"
        assert rule.base_amount == 45
        assert rule.is_active is False


def test_marketing_post_rejects_malformed_json(quote_engine):
    _, client, _ = quote_engine
    auth = ("test-admin", "test-admin-password")
    malformed = client.post(
        "/admin/marketing/post",
        content=b"{",
        headers={"Content-Type": "application/json"},
        auth=auth,
    )
    non_object = client.post(
        "/admin/marketing/post",
        content=b"[]",
        headers={"Content-Type": "application/json"},
        auth=auth,
    )
    assert malformed.status_code == 400
    assert non_object.status_code == 400


# ─── Pricing engine ──────────────────────────────────────────────────────────

def _pricing_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)(), engine


def test_broom_scalar_rules_and_admin_add_on_alias_pricing():
    from services.pricing_engine import calculate_cleaning_price

    db, engine = _pricing_session()
    try:
        db.add_all(
            [
                PricingRule(
                    brand="broom",
                    category="base_rate",
                    name="Base cleaning fee",
                    base_amount=150,
                ),
                PricingRule(
                    brand="broom",
                    category="per_bedroom",
                    name="Per bedroom",
                    base_amount=35,
                ),
                PricingRule(
                    brand="broom",
                    category="per_bathroom",
                    name="Per bathroom",
                    base_amount=45,
                ),
                PricingRule(
                    brand="broom",
                    category="add_on",
                    name="Inside Oven",
                    base_amount=40,
                ),
            ]
        )
        db.commit()
        result = calculate_cleaning_price(
            PricingRequest(
                quote_id=1,
                brand="broom",
                square_footage=1200,
                zip_code="23321",
                bedrooms=2,
                bathrooms=1,
                service_type="turnover",
                add_ons=["inside_oven"],
            ),
            db,
        )
        assert result.final_price == 150 + (2 * 35) + 45 + 40
        assert any("Oven" in item.description for item in result.adjustments)
    finally:
        db.close()
        engine.dispose()


def test_construction_zone_travel_fee_core_vs_extended():
    from services.pricing_engine import calculate_construction_price

    db, engine = _pricing_session()
    try:
        core = calculate_construction_price(
            PricingRequest(
                quote_id=1,
                brand="construction",
                square_footage=100,
                zip_code="23321",
                project_type="kitchen",
                finish_tier="standard",
            ),
            db,
        )
        extended = calculate_construction_price(
            PricingRequest(
                quote_id=2,
                brand="construction",
                square_footage=100,
                zip_code="27927",
                project_type="kitchen",
                finish_tier="standard",
            ),
            db,
        )
        assert extended.final_price - core.final_price == 75.0
        assert any("Travel fee" in item.description for item in extended.adjustments)
        assert not any("Travel fee" in item.description for item in core.adjustments)
    finally:
        db.close()
        engine.dispose()


# ─── Dual-provider vision ────────────────────────────────────────────────────

class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def _install_fake_httpx(monkeypatch, vision_analyzer, responder):
    calls = []

    class FakeAsyncClient:
        def __init__(self, timeout=None):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json=None, params=None, headers=None):
            calls.append(
                {"url": url, "json": json, "params": params, "headers": headers}
            )
            return _FakeResponse(responder(url, json))

    monkeypatch.setattr(vision_analyzer.httpx, "AsyncClient", FakeAsyncClient)
    return calls


def test_vision_analyzer_reads_env_keys_and_reports_fallback_provider(
    tmp_path, monkeypatch
):
    from services import vision_analyzer

    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    monkeypatch.setenv("GEMINI_MODEL", "test-gemini-model")
    monkeypatch.setenv("OPENAI_MODEL", "test-openai-model")
    photo = tmp_path / "room.jpg"
    photo.write_bytes(b"fake-image-bytes")

    analysis_json = json.dumps(
        {
            "layout_type": "open",
            "estimated_cabinet_linear_ft": 0,
            "estimated_countertop_sqft": 0,
            "existing_flooring": "tile",
            "demolition_complexity": "low",
            "red_flags": [],
            "confidence_score": 0.9,
        }
    )

    def openai_only(url, payload):
        if "generativelanguage.googleapis.com" in url:
            return {}  # no candidates -> triggers fallback
        return {"choices": [{"message": {"content": analysis_json}}]}

    calls = _install_fake_httpx(monkeypatch, vision_analyzer, openai_only)
    result = __import__("asyncio").run(
        vision_analyzer.analyze_photos(
            VisionAnalysisRequest(
                quote_id=7,
                brand="construction",
                photo_paths=[str(photo)],
            ),
            provider="gemini",
        )
    )
    assert result.success is True
    assert result.provider == "openai"
    assert result.model == "test-openai-model"
    assert len(calls) == 2
    assert calls[0]["params"]["key"] == "test-gemini-key"
    assert "test-gemini-model" in calls[0]["url"]
    assert calls[1]["headers"]["Authorization"] == "Bearer test-openai-key"
    assert calls[1]["json"]["model"] == "test-openai-model"


def test_vision_analyzer_gemini_success_uses_live_env_key(tmp_path, monkeypatch):
    from services import vision_analyzer

    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key-live")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("GEMINI_MODEL", "test-gemini-model-live")
    photo = tmp_path / "room.jpg"
    photo.write_bytes(b"fake-image-bytes")
    analysis_json = json.dumps(
        {
            "layout_type": "galley",
            "estimated_cabinet_linear_ft": 12,
            "estimated_countertop_sqft": 0,
            "existing_flooring": "vinyl",
            "demolition_complexity": "low",
            "red_flags": [],
            "confidence_score": 0.88,
        }
    )

    def gemini_ok(url, payload):
        return {"candidates": [{"content": {"parts": [{"text": analysis_json}]}}]}

    calls = _install_fake_httpx(monkeypatch, vision_analyzer, gemini_ok)
    result = __import__("asyncio").run(
        vision_analyzer.analyze_photos(
            VisionAnalysisRequest(
                quote_id=8,
                brand="construction",
                photo_paths=[str(photo)],
            ),
            provider="gemini",
        )
    )
    assert result.success is True
    assert result.provider == "gemini"
    assert result.model == "test-gemini-model-live"
    assert len(calls) == 1
    assert calls[0]["params"]["key"] == "test-gemini-key-live"
    assert "test-gemini-model-live" in calls[0]["url"]


def test_deposit_email_omits_placeholder_bank_details():
    from services import email_service

    html = email_service.build_deposit_email_html(
        customer_name="Test Customer",
        quote_id=1,
        brand="construction",
        scope_description="Kitchen",
        deposit_amount=300,
        final_price=1000,
        schedule_url="https://example.com/schedule",
        zelle_handle="pay@example.com",
        ach_routing="000000000",
        ach_account="000000000000",
    )
    assert "000000000" not in html
    assert "ACH / Bank Transfer" not in html
    assert "pay@example.com" in html


def test_deposit_email_renders_configured_bank_details_and_escapes_values():
    from services import email_service

    html = email_service.build_deposit_email_html(
        customer_name="Test <Customer>",
        quote_id=1,
        brand="construction",
        scope_description="Kitchen <script>",
        deposit_amount=300,
        final_price=1000,
        schedule_url="https://example.com/schedule?a=1&b=2",
        zelle_handle="pay@example.com",
        ach_routing="123456789",
        ach_account="9876543210",
        bank_name="Test <Bank>",
    )
    assert "ACH / Bank Transfer" in html
    assert "123456789" in html
    assert "9876543210" in html
    assert "Test &lt;Bank&gt;" in html
    assert "Test &lt;Customer&gt;" in html
    assert "&lt;script&gt;" in html


def test_analyze_failure_returns_503_when_provider_unconfigured_and_502_on_error(
    quote_engine, monkeypatch
):
    main, client, test_sessions = quote_engine
    created = _create_construction_quote(client)
    quote_id = created["quote_id"]
    token = created["access_token"]
    with test_sessions() as db:
        db.add(
            main.Photo(
                quote_id=quote_id,
                filename="room.jpg",
                file_path="/tmp/unused-room.jpg",
                file_size=123,
                mime_type="image/jpeg",
            )
        )
        db.commit()

    state = {"message": "Gemini API key not configured"}

    async def fake_fail(request, provider="gemini"):
        return main.VisionAnalysisResponse(
            success=False,
            quote_id=request.quote_id,
            error_message=state["message"],
        )

    monkeypatch.setattr(main.vision_analyzer, "analyze_photos", fake_fail)
    headers = {"X-Quote-Access-Token": token}

    unconfigured = client.post(
        f"/api/quote/{quote_id}/analyze?provider=gemini", headers=headers
    )
    assert unconfigured.status_code == 503
    assert unconfigured.json()["success"] is False

    state["message"] = "OpenAI API error: 500 - upstream unavailable"
    provider_error = client.post(
        f"/api/quote/{quote_id}/analyze?provider=openai", headers=headers
    )
    assert provider_error.status_code == 502
    assert provider_error.json()["success"] is False


def test_photo_upload_rejects_non_images_and_accepts_image_batches(quote_engine):
    main, client, test_sessions = quote_engine
    created = _create_construction_quote(client)
    quote_id = created["quote_id"]
    headers = {"X-Quote-Access-Token": created["access_token"]}

    rejected = client.post(
        f"/api/quote/{quote_id}/photos",
        headers=headers,
        files=[("photos", ("notes.txt", b"not an image", "text/plain"))],
    )
    assert rejected.status_code == 400
    empty = client.post(
        f"/api/quote/{quote_id}/photos",
        headers=headers,
        files=[("photos", ("empty.jpg", b"", "image/jpeg"))],
    )
    assert empty.status_code == 400

    accepted = client.post(
        f"/api/quote/{quote_id}/photos",
        headers=headers,
        files=[
            ("photos", ("room.jpg", b"fake-jpeg", "image/jpeg")),
            ("photos", ("kitchen.png", b"fake-png", "image/png")),
        ],
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["photos_uploaded"] == 2
    with test_sessions() as db:
        assert db.query(main.Photo).filter_by(quote_id=quote_id).count() == 2


def test_marketing_platform_post_is_saved_as_draft_not_claimed_published(
    quote_engine,
):
    main, client, test_sessions = quote_engine
    auth = ("test-admin", "test-admin-password")
    response = client.post(
        "/admin/marketing/post",
        json={"brand": "broom", "caption": "Test caption", "platform": "google"},
        auth=auth,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is False
    assert body["published"] is False
    assert "not configured" in body["error"]
    with test_sessions() as db:
        post = db.query(main.MarketingPost).filter_by(id=body["post_id"]).one()
        assert post.status == "draft"
        assert post.google_posted is False
        assert post.facebook_posted is False


def test_save_quote_pricing_rules_skips_line_items_without_rule_ids():
    from services.pricing_engine import save_quote_pricing_rules
    from schemas import PricingLineItem

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        quote = Quote(
            brand="construction",
            status=QuoteStatus.DRAFT,
            customer_name="Test Customer",
            customer_email="customer@example.com",
            customer_phone="+15555550100",
            property_address="123 Main St",
            zip_code="23321",
            square_footage=200,
            project_type="kitchen",
            finish_tier="standard",
        )
        rule = PricingRule(
            brand="construction",
            category="base_rate",
            name="Kitchen base rate",
            base_amount=150,
            project_type="kitchen",
        )
        session.add_all([quote, rule])
        session.commit()

        added = save_quote_pricing_rules(
            session,
            quote.id,
            [
                PricingLineItem(
                    description="Base labor",
                    quantity=200,
                    unit_price=150,
                    line_total=30000,
                    justification="Base",
                ),
                PricingLineItem(
                    description="Rule-backed line",
                    quantity=1,
                    unit_price=50,
                    line_total=50,
                    pricing_rule_id=rule.id,
                    justification="Matched rule",
                ),
            ],
        )
        assert added == 1
        rows = session.query(QuotePricingRule).filter_by(quote_id=quote.id).all()
        assert len(rows) == 1
        assert rows[0].pricing_rule_id == rule.id
    finally:
        session.close()
        engine.dispose()


def test_quote_templates_use_live_cal_embed_and_escape_result_fields():
    root = Path(__file__).parent / "templates"
    schedule = (root / "schedule.html").read_text(encoding="utf-8")
    assert 'Cal("init"' in schedule
    assert 'Cal("inline"' in schedule
    assert "Cal.ns.inline" not in schedule
    assert "calcom_prefill" in schedule

    quote_form = (root / "quote_form.html").read_text(encoding="utf-8")
    assert "escapeHtml(item.description)" in quote_form
    assert "escapeHtml(flag.replace" in quote_form
    assert "pricing.adjustments || []" in quote_form


# ─── Broom pricing audit regressions ─────────────────────────────────────────

def test_broom_studio_zero_bedrooms_is_not_charged_as_one():
    from services.pricing_engine import calculate_cleaning_price

    db, engine = _pricing_session()
    try:
        result = calculate_cleaning_price(
            PricingRequest(
                quote_id=1,
                brand="broom",
                square_footage=1200,
                zip_code="23321",
                bedrooms=0,
                bathrooms=1,
                service_type="turnover",
            ),
            db,
        )
        assert result.final_price == pytest.approx(195.0)
        assert any("0 BR / 1 BA" in item.description for item in result.adjustments)
    finally:
        db.close()
        engine.dispose()


def test_deep_clean_vision_soil_does_not_double_charge_upgrade():
    from services.pricing_engine import calculate_cleaning_price

    db, engine = _pricing_session()
    try:
        vision = CleaningVisionSchema(
            soil_and_clutter_level=4,
            glass_shower_doors=0,
            pet_hair_detected=False,
            recommended_deep_clean_upgrade=True,
            confidence_score=0.9,
        )
        result = calculate_cleaning_price(
            PricingRequest(
                quote_id=1,
                brand="broom",
                square_footage=1200,
                zip_code="23321",
                bedrooms=1,
                bathrooms=1,
                service_type="deep_clean",
                cleaning_vision_analysis=vision,
            ),
            db,
        )
        base = 150.0 + 35.0 + 45.0
        assert result.final_price == pytest.approx(base * 1.3)
        descriptions = [item.description for item in result.adjustments]
        assert any("Deep clean upgrade" in d for d in descriptions)
        assert not any("AI-detected deep clean required" in d for d in descriptions)
    finally:
        db.close()
        engine.dispose()


def test_sub_dollar_fixed_add_on_is_not_treated_as_percentage():
    from services.pricing_engine import calculate_cleaning_price

    db, engine = _pricing_session()
    try:
        db.add_all(
            [
                PricingRule(brand="broom", category="base_rate",
                            name="Base cleaning fee", base_amount=100),
                PricingRule(brand="broom", category="per_bedroom",
                            name="Per bedroom", base_amount=0),
                PricingRule(brand="broom", category="per_bathroom",
                            name="Per bathroom", base_amount=0),
                PricingRule(brand="broom", category="add_on",
                            name="small_fee", base_amount=0.50),
            ]
        )
        db.commit()

        fixed = calculate_cleaning_price(
            PricingRequest(
                quote_id=1, brand="broom", square_footage=1200,
                zip_code="23321", bedrooms=0, bathrooms=1,
                service_type="turnover", add_ons=["small_fee"],
            ),
            db,
        )
        assert fixed.final_price == pytest.approx(100.50)

        percent = calculate_cleaning_price(
            PricingRequest(
                quote_id=2, brand="broom", square_footage=1200,
                zip_code="23321", bedrooms=0, bathrooms=1,
                service_type="turnover", add_ons=["heavy_pet_hair"],
            ),
            db,
        )
        assert percent.final_price == pytest.approx(120.0)
    finally:
        db.close()
        engine.dispose()
