"""The bank name on client payment instructions comes from /settings, never from a hardcoded bank.

    python -m pytest test_bank_name_settings.py -v
"""
import pathlib

from cryptography.fernet import Fernet

import deposit_instructions as di
import settings_status as ss

ROOT = pathlib.Path(__file__).parent


def _store(monkeypatch):
    monkeypatch.setenv("BANK_ENCRYPTION_KEY", Fernet.generate_key().decode())
    data = {}
    return data, (lambda k: data.get(k, "")), (lambda k, v: data.__setitem__(k, v))


def test_bank_name_is_saved_and_printed_when_set(monkeypatch):
    _, get, put = _store(monkeypatch)
    di.save(put, "pay@example.com", "051000017", "000123456789", bank="Example Bank")
    assert di.details(get)["bank_name"] == "Example Bank"
    joined = " ".join(di.payment_lines("BuildStack Construction LLC", get,
                                       reference="invoice 1042", include_ach=True))
    assert "Example Bank, routing 051000017" in joined
    assert "PNC" not in joined


def test_ach_line_names_no_bank_when_unset(monkeypatch):
    _, get, put = _store(monkeypatch)
    di.save(put, "", "051000017", "000123456789")
    joined = " ".join(di.payment_lines("BuildStack Construction LLC", get,
                                       reference="invoice 1042", include_ach=True))
    assert "ACH credit to BuildStack Construction LLC: routing 051000017" in joined
    assert "PNC" not in joined


def test_bank_name_is_trimmed_and_capped(monkeypatch):
    _, get, put = _store(monkeypatch)
    di.save(put, "", "051000017", "000123456789", bank="   Example    Bank  " + "x" * 80)
    name = di.details(get)["bank_name"]
    assert len(name) == 60
    assert "  " not in name


def test_banking_status_names_the_bank_only_from_settings(monkeypatch):
    monkeypatch.delenv("PNC_BANK_NAME", raising=False)
    assert ss.banking_status([], True, {})["bank"] == "bank name not set"
    b = ss.banking_status([], True, {"bank_name": "Example Bank"})
    assert b["bank"] == "Example Bank" and b["bank_name"] == "Example Bank"


def test_deposit_page_has_no_hardcoded_bank_name():
    html = (ROOT / "templates" / "construction" / "deposit_pay.html").read_text(encoding="utf-8")
    assert "PNC Bank" not in html


def test_settings_form_collects_the_bank_name():
    html = (ROOT / "templates" / "construction" / "settings.html").read_text(encoding="utf-8")
    assert 'name="bank_name"' in html
    assert "PNC business checking" not in html
    assert "PNC's Zelle" not in html


def test_banking_save_route_passes_the_bank_name_through():
    src = (ROOT / "construction_main.py").read_text(encoding="utf-8")
    assert 'bank_name: str = Form("")' in src
    assert "account, bank=bank_name)" in src
