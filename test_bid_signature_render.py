
import io
from PIL import Image

import bid_package_pdf
import bid_proposal
import bid_signing
import build_bid_documents


def _sig_png():
    img = Image.new("RGBA", (200, 80), (255, 255, 255, 0))
    for x in range(20, 160):
        y = 40 + (x % 7)
        img.putpixel((x, y), (20, 20, 20, 255))
        img.putpixel((x, y+1), (20, 20, 20, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _sig():
    return {
        "png": _sig_png(),
        "name": "Shaun David OLeary",
        "date": "December 15, 2026",
        "signed_at": "2026-12-15 18:22 UTC",
        "email": "owner@example.com",
        "title": "Owner",
        "company": "BuildStack Construction LLC",
        "document_sha256": "abcdef1234567890",
        "document_sha256_full": "abcdef1234567890abcdef1234567890",
        "verified": True,
    }


def _bid():
    return {"id": 18715, "name": "ULTA #2131 - Norfolk, VA - Painting", "location": "1217 N Military Hwy, Norfolk, VA 23502",
            "owner": "Rectenwald Brothers Construction, Inc", "bid_amount": 17250, "revision": 0}


def _costs():
    return [{"id": 1, "category": "labor", "description": "Painting labor", "estimated": 10000, "quantity": 1},
            {"id": 2, "category": "materials", "description": "Paint/materials", "estimated": 7250, "quantity": 1}]


def test_describe_includes_full_hash():
    row = {"id": 1, "bid_id": 18715, "signer_name": "Shaun David OLeary", "signer_email": "owner@example.com",
           "signed_at": None, "method": "drawn", "document_sha256": "abcdef1234567890abcdef1234567890", "company": "construction"}
    d = bid_signing.describe(row)
    assert d["signed"] is True
    assert d["document_sha256"] == "abcdef1234567890"
    assert d["document_sha256_full"] == "abcdef1234567890abcdef1234567890"
    assert d["email"] == "owner@example.com"


def _pdf_text(pdf_bytes):
    # Extract readable strings from compressed PDF streams.
    import re, zlib
    text = []
    def _unescape(s):
        try:
            s = s.decode('latin-1', errors='ignore')
        except Exception:
            s = str(s)
        return s.replace('\\(', '(').replace('\\)', ')').replace('\\\\', '\\')
    for m in re.finditer(rb'stream\n(.*?)\nendstream', pdf_bytes, re.S):
        chunk = m.group(1)
        try:
            chunk = zlib.decompress(chunk)
        except Exception:
            pass
        # FPDF text shows up as ( ... ) Tj / TJ; allow escaped parens
        for s in re.findall(rb'\(((?:\\.|[^\\()])*)\)\s*Tj', chunk):
            text.append(_unescape(s))
        for arr in re.findall(rb'\[(.*?)\]\s*TJ', chunk, re.S):
            for s in re.findall(rb'\(((?:\\.|[^\\()])*)\)', arr):
                text.append(_unescape(s))
    try:
        text.append(pdf_bytes.decode('latin-1', errors='ignore'))
    except Exception:
        pass
    return "\n".join(text)


def test_proposal_pdf_renders_signature_block():
    pdf = bid_proposal.generate_proposal_pdf(_bid(), _costs(), {}, 0, signature=_sig())
    assert isinstance(pdf, (bytes, bytearray))
    assert len(pdf) > 1000
    text = _pdf_text(pdf)
    assert "Shaun David OLeary" in text
    assert "BuildStack Construction LLC" in text
    assert "2026-12-15 18:22 UTC" in text
    assert "owner@example.com" in text
    assert "abcdef1234567890abcdef1234567890" in text
    assert "Signed (verified)" in text


def test_package_pdf_renders_signature_block():
    pdf = bid_package_pdf.generate_bid_package_pdf(_bid(), _costs(), 0, signature=_sig())
    text = _pdf_text(pdf)
    assert "Shaun David OLeary" in text
    assert "BuildStack Construction LLC" in text
    assert "2026-12-15 18:22 UTC" in text
    assert "owner@example.com" in text
    assert "Verification hash:" in text
    assert "Signed (verified)" in text


def test_contract_pdf_renders_signature_block():
    pdf = build_bid_documents.build_contract(_bid(), _costs(), [], signature=_sig(), client_signature=None)
    text = _pdf_text(pdf)
    assert "Shaun David OLeary" in text
    assert "BuildStack Construction LLC" in text
    assert "2026-12-15 18:22 UTC" in text
    assert "owner@example.com" in text
    assert "abcdef1234567890abcdef1234567890" in text
    assert "Signed (verified)" in text
