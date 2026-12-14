"""Render the unlisted product-tour page and resolve its images.

The tour is a trusted in-repo document (`docs/product-tour/README.md`) plus the
screenshots beside it. Nothing here accepts a path from the request beyond a
flat filename, and the route in `construction_main` is gated by
`TOUR_SHARE_TOKEN`.
"""
from __future__ import annotations

from pathlib import Path
import urllib.parse

import markdown

ROOT = Path(__file__).resolve().parent / "docs" / "product-tour"
README = ROOT / "README.md"
IMAGES = ROOT / "images"

_ALLOWED_SUFFIXES = {".jpg"}


def render(token: str) -> str:
    """README.md as HTML, with images pointed at the token-scoped route."""
    text = README.read_text(encoding="utf-8")
    body = markdown.markdown(
        text,
        extensions=["tables", "fenced_code", "sane_lists", "toc"],
    )

    prefix = f"/tour/{urllib.parse.quote(token, safe='')}/images/"
    body = body.replace('src="images/', f'src="{prefix}')
    body = body.replace("src='images/", f"src='{prefix}")

    # Wrap tables so a wide role matrix scrolls instead of overflowing a phone.
    body = body.replace("<table>", '<div class="table-wrap"><table>')
    body = body.replace("</table>", "</table></div>")
    body = body.replace("<img ", '<img loading="lazy" ')
    return body


def image_path(filename: str) -> Path | None:
    """The file for a flat image name, or None if it is not one of ours."""
    name = (filename or "").strip()
    if not name or name.startswith(".") or "/" in name or "\\" in name:
        return None
    if Path(name).suffix.lower() not in _ALLOWED_SUFFIXES:
        return None

    base = IMAGES.resolve()
    target = (base / name).resolve()
    # Resolve first, then require the result to be a direct child of the image
    # directory. `..`, absolute paths and symlinks all fail this check.
    if target.parent != base or not target.is_file():
        return None
    return target
