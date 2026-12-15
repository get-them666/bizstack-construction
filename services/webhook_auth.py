import base64
import binascii
import hashlib
import hmac
import os
import time
import urllib.parse


def add_inbound_webhook_secret(url: str) -> str:
    secret = os.getenv("INBOUND_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise RuntimeError("INBOUND_WEBHOOK_SECRET is not configured")

    parts = urllib.parse.urlsplit(url)
    query = [
        (key, value)
        for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if key != "secret"
    ]
    query.append(("secret", secret))
    return urllib.parse.urlunsplit(
        parts._replace(query=urllib.parse.urlencode(query))
    )


def verify_svix_signature(secret: str, payload: bytes, headers, *,
                          now: float | None = None,
                          tolerance_seconds: int = 300) -> bool:
    """Verify a Resend/Svix webhook using its raw body and signed timestamp."""
    secret = (secret or "").strip()
    if not secret.startswith("whsec_"):
        return False

    message_id = headers.get("svix-id") or headers.get("webhook-id") or ""
    timestamp = headers.get("svix-timestamp") or headers.get("webhook-timestamp") or ""
    signatures = headers.get("svix-signature") or headers.get("webhook-signature") or ""
    if not message_id or not timestamp or not signatures:
        return False

    try:
        timestamp_value = int(timestamp)
        secret_bytes = base64.b64decode(secret.removeprefix("whsec_"), validate=True)
    except (ValueError, binascii.Error):
        return False

    current_time = time.time() if now is None else now
    if abs(current_time - timestamp_value) > tolerance_seconds:
        return False

    signed_content = (
        message_id.encode("utf-8") + b"." + timestamp.encode("ascii") + b"." + payload
    )
    expected = base64.b64encode(
        hmac.new(secret_bytes, signed_content, hashlib.sha256).digest()
    ).decode("ascii")
    return any(
        version == "v1" and hmac.compare_digest(signature, expected)
        for item in signatures.split()
        for version, separator, signature in [item.partition(",")]
        if separator
    )


def verify_hmac_sha256_signature(secret: str, payload: bytes, signature: str) -> bool:
    """Verify a Cal.com-style HMAC-SHA256 hex signature over the raw body."""
    secret = (secret or "").strip()
    signature = (signature or "").strip()
    if not secret or not signature:
        return False
    if signature.startswith("sha256="):
        signature = signature.removeprefix("sha256=")
    expected = hmac.new(
        secret.encode("utf-8"), payload, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(signature.lower(), expected)


def verify_timestamped_hmac_sha256_signature(
    secret: str,
    payload: bytes,
    signature: str,
    *,
    now: float | None = None,
    tolerance_seconds: int = 300,
) -> bool:
    """Verify a replay-bounded `t=...,v1=...` signature over timestamp + body."""
    secret = (secret or "").strip()
    if len(secret.encode("utf-8")) < 32 or not signature:
        return False

    fields = {}
    for item in signature.split(","):
        key, separator, value = item.strip().partition("=")
        if separator and key in ("t", "v1") and value:
            fields.setdefault(key, []).append(value)
    if len(fields.get("t", [])) != 1 or not fields.get("v1"):
        return False

    timestamp = fields["t"][0]
    try:
        timestamp_value = int(timestamp)
    except ValueError:
        return False
    current_time = time.time() if now is None else now
    if abs(current_time - timestamp_value) > tolerance_seconds:
        return False

    signed_content = timestamp.encode("ascii") + b"." + payload
    expected = hmac.new(
        secret.encode("utf-8"), signed_content, hashlib.sha256
    ).hexdigest()
    return any(hmac.compare_digest(candidate, expected) for candidate in fields["v1"])
