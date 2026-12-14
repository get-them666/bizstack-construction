"""The Nextdoor pixel must load on public marketing pages only.

It is a tracking/ads script, not a site feature: it belongs in the public base
template and must stay out of the admin, client portal, crew app and the
unlisted product tour.
"""
from __future__ import annotations

from pathlib import Path

BASE = Path(__file__).resolve().parent / "templates" / "construction" / "base.html"
PIXEL_ID = "0c51b96e-f8dc-4877-a535-81229061950c"


def test_pixel_is_installed_in_the_public_base():
    source = BASE.read_text(encoding="utf-8")
    assert PIXEL_ID in source
    assert "ndp('track','PAGE_VIEW')" in source
    assert "ads.nextdoor.com/public/pixel/ndp.js" in source


def test_pixel_is_scoped_away_from_private_surfaces():
    source = BASE.read_text(encoding="utf-8")
    for prefix in ("/bids", "/projects", "/portal", "/crew", "/admin",
                   "/settings", "/payroll", "/books", "/monitor", "/login",
                   "/tour"):
        assert f"startswith('{prefix}')" in source, prefix
