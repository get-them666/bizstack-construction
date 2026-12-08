from pathlib import Path


def test_books_template_has_entry_actions():
    html = Path("templates/construction/books.html").read_text()
    assert "/books/entry/{{ e.id }}/reverse" in html
    assert "/books/entry/{{ e.id }}/delete" in html
    assert "Reverse" in html
    assert "Delete" in html
    assert "confirm('Reverse this entry?" in html
    assert "confirm('Delete this entry permanently?" in html


def test_books_routes_registered():
    src = Path("construction_main.py").read_text()
    assert '@app.post("/books/entry/{entry_id}/reverse")' in src
    assert '@app.post("/books/entry/{entry_id}/delete")' in src
    assert "ledger.reverse_entry(" in src
    assert "DELETE FROM ledger_lines WHERE entry_id" in src
