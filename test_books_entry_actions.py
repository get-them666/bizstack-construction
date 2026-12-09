from pathlib import Path


def test_books_template_has_entry_actions():
    html = Path("templates/construction/books.html").read_text()
    assert 'href="/books/entry/new"' in html
    assert "/books/entry/{{ e.id }}/edit" in html
    assert "/books/entry/{{ e.id }}/reverse" in html
    assert "/books/entry/{{ e.id }}/delete" in html
    assert ">Edit<" in html
    assert ">Reverse<" in html
    assert ">Delete<" in html
    assert "confirm('Reverse this entry?" in html
    assert "confirm('Delete this entry permanently?" in html
    # Phones must get the card list; the wide table is desktop-only, otherwise
    # the row buttons sit off the right edge of a 390px screen.
    assert 'class="hidden md:block overflow-x-auto"' in html
    assert 'class="md:hidden space-y-3"' in html


def test_entry_form_has_add_and_edit_controls():
    html = Path("templates/construction/book_entry_form.html").read_text()
    assert 'name="entry_date"' in html
    assert 'name="account"' in html
    assert 'name="debit"' in html
    assert 'name="credit"' in html
    assert 'id="addLine"' in html
    assert "Save entry" in html
    assert "/books/entry/{{ entry.id }}/delete" in html
    # The line editor is a responsive grid, not a fixed-width table: at 390px
    # the old table pushed the debit/credit inputs off-screen.
    assert 'id="lineRows" class="space-y-3 md:space-y-0"' in html
    assert "<table" not in html
    assert "md:hidden block text-[11px] font-semibold text-slate-500 mb-1" in html


def test_books_routes_registered():
    src = Path("construction_main.py").read_text()
    assert '@app.get("/books/entry/new"' in src
    assert '@app.post("/books/entry/new")' in src
    assert '@app.get("/books/entry/{entry_id}/edit"' in src
    assert '@app.post("/books/entry/{entry_id}/edit")' in src
    assert '@app.post("/books/entry/{entry_id}/reverse")' in src
    assert '@app.post("/books/entry/{entry_id}/delete")' in src
    assert "ledger.update_entry(" in src
    assert "ledger.reverse_entry(" in src
    assert "DELETE FROM ledger_lines WHERE entry_id" in src


def test_tax_export_routes_registered():
    src = Path("construction_main.py").read_text()
    assert '@app.get("/books/tax-export.zip")' in src
    assert '@app.get("/books/tax-export.csv")' in src
    assert '@app.get("/books/tax-export.pdf")' in src
    assert "tax_export.package_zip(" in src
