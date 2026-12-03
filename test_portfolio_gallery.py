"""The portfolio "Recent work" gallery must render real files.

    venv/bin/python -m pytest test_portfolio_gallery.py -v

Why this file exists
--------------------
The gallery is a Jinja loop over filenames, so a typo or a deleted image does
not break the page -- it renders a broken <img> and returns 200. The photos are
copied out of `marketing/nextdoor-2026-12/`, which is not served by the app, so
a rename there would silently empty the grid.

Each image is checked on disk and checked to be a real JPEG, because a 0-byte
or HTML error page saved with a .jpg name also renders as a broken tile.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TEMPLATE = ROOT / "templates" / "construction" / "portfolio.html"
IMAGE_DIR = ROOT / "static" / "listing" / "recent"


def _recent_files() -> list[str]:
    html = TEMPLATE.read_text(encoding="utf-8")
    block = re.search(r"\{%\s*set recent\s*=\s*\[(.*?)\]\s*%\}", html, re.S)
    assert block, "portfolio.html no longer defines the `recent` gallery list"
    return re.findall(r'\(\s*"([^"]+\.jpg)"', block.group(1))


def test_recent_gallery_is_present() -> None:
    html = TEMPLATE.read_text(encoding="utf-8")
    assert "Recent work" in html
    assert "/static/listing/recent/" in html


def test_every_recent_photo_exists_and_is_a_jpeg() -> None:
    files = _recent_files()
    assert len(files) >= 10, f"expected at least 10 gallery photos, found {len(files)}"
    for name in files:
        path = IMAGE_DIR / name
        assert path.exists(), f"{name} is referenced but missing from {IMAGE_DIR}"
        data = path.read_bytes()
        assert len(data) > 10_000, f"{name} is too small to be a usable photo"
        assert data[:2] == b"\xff\xd8", f"{name} is not a JPEG"


def test_gallery_does_not_leak_the_broom_number() -> None:
    html = TEMPLATE.read_text(encoding="utf-8")
    assert "908-7121" not in html
    assert "9087121" not in html


if __name__ == "__main__":
    test_recent_gallery_is_present()
    test_every_recent_photo_exists_and_is_a_jpeg()
    test_gallery_does_not_leak_the_broom_number()
    print("portfolio gallery tests passed")
