"""Regression coverage for estimating, vision and Google Vision audit fixes."""
from __future__ import annotations

import pytest

import estimating_service
import google_vision
import vision_quote


# ─── estimating_service ──────────────────────────────────────────────────────

def test_estimate_accepts_string_manual_sqft():
    est = estimating_service.estimate("whole-home", None, "1500")
    assert est is not None
    assert est["sqft"] == 1500
    assert est["low_est"] > 0
    assert "1,500 interior sq ft" in est["quantifier"]


def test_estimate_tolerates_malformed_property_data():
    est = estimating_service.estimate(
        "whole-home",
        {"year_built": "1950-01-01", "sqft": "1,800", "stories": "2.0"},
    )
    assert est is not None
    assert est["sqft"] == 1800

    roof = estimating_service.estimate(
        "roof", {"sqft": "not-a-number", "stories": "bad"}, "1500")
    assert roof is not None
    assert roof["sqft"] == 1500
    assert roof["roof_squares"] > 0

    fixed = estimating_service.estimate("kitchen", "not-a-dict")
    assert fixed is not None
    assert estimating_service._multipliers("not-a-dict") == (1.0, [])


def test_carpet_rate_is_applied_per_square_yard():
    est = estimating_service.estimate("carpet", None, 900)
    model = estimating_service.MODELS["carpet"]
    assert est["unit"] == "sq yd installed"
    assert est["quantifier"] == "~100 sq yd"
    assert est["low_est"] == round(100 * model["low"])
    assert est["high_est"] == round(100 * model["high"])


def test_auto_quote_flags_assumed_sqft_for_every_area_based_model():
    reverse = {}
    for project_type, model_key in estimating_service.PROJECT_MODEL_MAP.items():
        reverse.setdefault(model_key, project_type)

    for model_key, model in estimating_service.MODELS.items():
        project_type = reverse.get(model_key, model_key)
        est = estimating_service.auto_quote(project_type)
        assert est is not None, model_key
        expected = model["kind"] in ("sqft", "square")
        assert est["assumed_sqft"] is expected, model_key


# ─── vision_quote ────────────────────────────────────────────────────────────

def _vision(objects=(), labels=()):
    return {
        "objects": [{"name": n, "score": s} for n, s in objects],
        "labels": [{"description": n, "score": s} for n, s in labels],
    }


def test_single_low_confidence_label_does_not_pass_threshold():
    scope = vision_quote.detect_scope(_vision(objects=[("Kitchen", 0.05)]))
    assert scope["room"] == "kitchen"
    assert scope["confidence"] == pytest.approx(0.05)
    result = vision_quote.quote_from_vision(_vision(objects=[("Kitchen", 0.05)]))
    assert result["available"] is False

    strong = vision_quote.quote_from_vision(_vision(objects=[("Kitchen", 0.9)]))
    assert strong["available"] is True


def test_condition_cues_use_token_boundaries():
    carpet = vision_quote.detect_scope(_vision(objects=[("Carpet", 0.9)]))
    assert carpet["condition"] == [], "carpet must not trigger the pet cue"
    lighting = vision_quote.detect_scope(_vision(objects=[("Lighting", 0.9)]))
    assert lighting["condition"] == [], "lighting must not trigger the light cue"

    pet = vision_quote.detect_scope(_vision(objects=[("Pet hair", 0.9)]))
    assert [c["cue"] for c in pet["condition"]] == ["pet"]

    stained = vision_quote.detect_scope(_vision(objects=[("Stained carpet", 0.9)]))
    assert [c["cue"] for c in stained["condition"]] == ["stained"]


def test_quote_from_vision_tolerates_malformed_sqft():
    vision = _vision(objects=[("Kitchen", 0.95), ("Oven", 0.85)])
    malformed = vision_quote.quote_from_vision(vision, sqft="not-a-number")
    assert malformed["available"] is True
    assert malformed["quote"]["available"] is True

    valid_string = vision_quote.quote_from_vision(vision, sqft="2400")
    assert valid_string["quote"]["estimate"]["sqft"] == 2400


# ─── google_vision ───────────────────────────────────────────────────────────

class _FakePilImage:
    def __init__(self, qualities):
        self.qualities = qualities
        self.size = (1000, 1000)
        self.width = 1000
        self.height = 1000
        self.mode = "RGB"

    def load(self):
        pass

    def convert(self, mode):
        self.mode = mode
        return self

    def resize(self, size, resample):
        self.width, self.height = size
        self.size = size
        return self

    def save(self, out, format=None, quality=None, optimize=None):
        self.qualities.append(quality)
        out.write(b"x" * (quality * 1000))


def _fake_pil_module(qualities):
    class FakeImageModule:
        class Resampling:
            LANCZOS = 1

        @staticmethod
        def open(stream):
            return _FakePilImage(qualities)

    return FakeImageModule


def test_prepare_image_tries_minimum_quality(monkeypatch):
    qualities = []
    monkeypatch.setattr(google_vision, "_pil_image", lambda: _fake_pil_module(qualities))
    monkeypatch.setattr(google_vision, "MAX_ENCODED_BYTES", 35500)

    encoded, mime = google_vision.prepare_image(b"fake")

    assert mime == "image/jpeg"
    assert len(encoded) == 35000
    assert len(encoded) <= google_vision.MAX_ENCODED_BYTES
    assert google_vision.JPEG_MIN_QUALITY in qualities
    assert qualities[-1] == google_vision.JPEG_MIN_QUALITY


def test_prepare_image_fails_instead_of_returning_oversized_bytes(monkeypatch):
    qualities = []
    monkeypatch.setattr(google_vision, "_pil_image", lambda: _fake_pil_module(qualities))
    monkeypatch.setattr(google_vision, "MAX_ENCODED_BYTES", 1)

    encoded, mime = google_vision.prepare_image(b"fake")

    assert (encoded, mime) == (b"", "image/jpeg")
    assert google_vision.JPEG_MIN_QUALITY in qualities


class _UrlResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body


def test_annotate_fails_soft_on_non_object_json(monkeypatch):
    monkeypatch.setattr(google_vision, "api_key", lambda: "test-key")
    monkeypatch.setattr(google_vision, "prepare_image",
                        lambda data: (b"jpeg", "image/jpeg"))
    for body in (b"null", b"[]"):
        monkeypatch.setattr(google_vision.urllib.request, "urlopen",
                            lambda *a, _body=body, **k: _UrlResponse(_body))
        assert google_vision.annotate(b"raw") is None
