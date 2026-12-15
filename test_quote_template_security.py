from pathlib import Path


TEMPLATE = Path(__file__).parent / "templates" / "admin" / "quotes.html"
MATERIALS_TEMPLATE = (
    Path(__file__).parent / "templates" / "construction" / "materials_picker.html"
)


def test_quote_detail_escapes_untrusted_values_before_inner_html():
    source = TEMPLATE.read_text(encoding="utf-8")

    for field in (
        "q.customer_name",
        "q.customer_email",
        "q.customer_phone",
        "q.property_address",
        "q.zip_code",
        "q.brand",
        "q.project_type",
        "q.finish_tier",
        "q.bedrooms",
        "q.bathrooms",
        "photo.filename",
    ):
        assert f"escapeHtml({field})" in source

    assert "escapeHtml(JSON.stringify(va.extracted_data, null, 2))" in source
    assert "escapeHtml(va.red_flags.join(', '))" in source


def test_materials_picker_escapes_catalog_and_local_storage_values():
    source = MATERIALS_TEMPLATE.read_text(encoding="utf-8")

    assert "function esc(s)" in source
    assert "esc(it.description || it.item_number)" in source
    assert "esc(it.qty || 1)" in source
