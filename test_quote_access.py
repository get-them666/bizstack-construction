import pytest

from services.quote_access import (
    create_quote_access_token,
    quote_id_from_access_token,
    verify_quote_access_token,
)


def test_quote_access_token_is_scoped_and_expires(monkeypatch):
    monkeypatch.setenv("QUOTE_ACCESS_SECRET", "test-quote-access-secret-at-least-32-bytes")
    token = create_quote_access_token(42, now=1000, ttl_seconds=60)

    assert verify_quote_access_token(token, 42, now=1059)
    assert quote_id_from_access_token(token, now=1059) == 42
    assert not verify_quote_access_token(token, 42, now=1060)
    assert quote_id_from_access_token(token, now=1060) is None
    assert not verify_quote_access_token(token, 43, now=1059)
    assert not verify_quote_access_token(token + "x", 42, now=1059)


def test_quote_access_token_fails_closed_without_a_strong_secret(monkeypatch):
    monkeypatch.delenv("QUOTE_ACCESS_SECRET", raising=False)
    with pytest.raises(ValueError):
        create_quote_access_token(42)
    assert not verify_quote_access_token("invalid", 42)
