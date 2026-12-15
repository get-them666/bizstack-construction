from pathlib import Path


ROOT = Path(__file__).parent


def test_cleaning_quote_add_ons_match_the_repeated_form_field():
    template = (ROOT / "templates" / "quote_form.html").read_text(encoding="utf-8")
    backend = (ROOT / "main.py").read_text(encoding="utf-8")

    assert 'name="add_ons" value="inside_oven"' in template
    assert 'name="add_ons" value="inside_fridge"' in template
    assert 'name="add_ons" value="inside_microwave"' in template
    assert 'name="add_ons" value="interior_windows"' in template
    assert "add_ons: Optional[List[str]] = Form(None)" in backend
