import base64
import hashlib
import hmac
import json
import os
import time


QUOTE_ACCESS_TOKEN_TTL_SECONDS = 30 * 24 * 60 * 60


def _secret() -> bytes:
    secret = os.getenv("QUOTE_ACCESS_SECRET", "").strip().encode("utf-8")
    if len(secret) < 32:
        raise ValueError("QUOTE_ACCESS_SECRET must contain at least 32 bytes")
    return secret


def quote_access_secret_configured() -> bool:
    try:
        _secret()
        return True
    except ValueError:
        return False


def create_quote_access_token(
    quote_id: int,
    *,
    now: int | None = None,
    ttl_seconds: int = QUOTE_ACCESS_TOKEN_TTL_SECONDS,
) -> str:
    if quote_id < 1:
        raise ValueError("quote_id must be positive")
    payload = json.dumps(
        {
            "exp": (int(time.time()) if now is None else now) + ttl_seconds,
            "quote_id": quote_id,
            "scope": "customer_quote",
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    encoded = base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")
    signature = hmac.new(_secret(), encoded.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{encoded}.{signature}"


def quote_id_from_access_token(
    token: str,
    *,
    now: int | None = None,
) -> int | None:
    if not token:
        return None
    try:
        encoded, supplied_signature = token.split(".", 1)
        expected_signature = hmac.new(
            _secret(), encoded.encode("ascii"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(supplied_signature, expected_signature):
            return None
        payload_bytes = base64.urlsafe_b64decode(
            encoded + "=" * (-len(encoded) % 4)
        )
        payload = json.loads(payload_bytes)
        current_time = int(time.time()) if now is None else now
        quote_id = payload.get("quote_id")
        if (
            type(quote_id) is int
            and quote_id > 0
            and payload.get("scope") == "customer_quote"
            and type(payload.get("exp")) is int
            and payload["exp"] > current_time
        ):
            return quote_id
        return None
    except (ValueError, TypeError, UnicodeError, json.JSONDecodeError):
        return None


def verify_quote_access_token(
    token: str,
    quote_id: int,
    *,
    now: int | None = None,
) -> bool:
    return quote_id_from_access_token(token, now=now) == quote_id
