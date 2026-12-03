"""The unlisted product-tour share route.

A valid token renders the in-repo README with its images rewritten under the
token; everything else is a 404. The route must stay unindexed and must never
serve a file outside docs/product-tour/images.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import construction_main
import tour_share

TOKEN = "tour-test-token-abc123"


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("TOUR_SHARE_TOKEN", TOKEN)
    return TestClient(construction_main.app)


def test_valid_token_renders_the_tour(client):
    response = client.get(f"/tour/{TOKEN}")
    assert response.status_code == 200
    body = response.text
    assert "BuildStack Construction + Broom Service" in body
    assert "<h1" in body
    assert "noindex, nofollow" in body
    # Images are rewritten under the token-scoped route.
    assert f'src="/tour/{TOKEN}/images/construction-public-home.jpg"' in body
    assert 'src="images/' not in body
    assert response.headers["x-robots-tag"] == "noindex, nofollow"


def test_traversal_looking_filename_on_the_page_route_is_404(client):
    assert client.get(f"/tour/{TOKEN}/../README.md").status_code == 404


def test_wrong_token_is_404(client):
    assert client.get("/tour/not-the-token").status_code == 404
    assert client.get("/tour/").status_code == 404


def test_unset_token_disables_the_route(monkeypatch):
    monkeypatch.delenv("TOUR_SHARE_TOKEN", raising=False)
    client = TestClient(construction_main.app)
    assert client.get(f"/tour/{TOKEN}").status_code == 404
    assert client.get(f"/tour/{TOKEN}/images/construction-public-home.jpg").status_code == 404


def test_image_is_served_with_noindex(client):
    response = client.get(f"/tour/{TOKEN}/images/construction-public-home.jpg")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/jpeg")
    assert response.headers["x-robots-tag"] == "noindex, nofollow"
    assert len(response.content) > 1000


@pytest.mark.parametrize("filename", [
    "..%2F..%2Fconstruction_main.py",
    "%2Fetc%2Fpasswd",
    "..%5Cconstruction_main.py",
    "README.md",
    "construction_main.py",
    ".hidden.jpg",
    "missing-image.jpg",
])
def test_image_traversal_and_non_images_are_404(client, filename):
    assert client.get(f"/tour/{TOKEN}/images/{filename}").status_code == 404


def test_image_path_resolver_rejects_escapes():
    assert tour_share.image_path("../README.md") is None
    assert tour_share.image_path("../../construction_main.py") is None
    assert tour_share.image_path("/etc/passwd") is None
    assert tour_share.image_path("README.md") is None
    assert tour_share.image_path("construction-public-home.jpg") is not None


def test_the_tour_is_not_in_robots_or_the_sitemap(client):
    robots = client.get("/robots.txt").text
    assert "Disallow: /tour/" in robots
    sitemap = client.get("/sitemap.xml").text
    assert "/tour" not in sitemap


def test_no_template_links_to_the_tour():
    root = Path(__file__).resolve().parent / "templates" / "construction"
    for path in root.rglob("*.html"):
        assert "/tour/" not in path.read_text(encoding="utf-8"), path
