import hashlib
import hmac

from services.webhook_auth import (
    verify_hmac_sha256_signature,
    verify_timestamped_hmac_sha256_signature,
)


def test_hmac_signature_checks_raw_body_and_hex_encoding():
    secret = "test-cal-secret"
    body = b'{"triggerEvent":"BOOKING_CREATED"}'
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    assert verify_hmac_sha256_signature(secret, body, digest)
    assert verify_hmac_sha256_signature(secret, body, f"sha256={digest}")
    assert not verify_hmac_sha256_signature(secret, body + b" ", digest)
    assert not verify_hmac_sha256_signature("", body, digest)


def test_timestamped_signature_rejects_stale_and_malformed_requests():
    secret = "test-leads-webhook-secret-at-least-32-bytes"
    body = b'{"name":"Test Customer"}'
    timestamp = "1731705121"
    digest = hmac.new(
        secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256
    ).hexdigest()
    signature = f"t={timestamp},v1={digest}"

    assert verify_timestamped_hmac_sha256_signature(
        secret, body, signature, now=1731705121
    )
    assert not verify_timestamped_hmac_sha256_signature(
        secret, body, signature, now=1731705522
    )
    assert not verify_timestamped_hmac_sha256_signature(
        secret, body, f"t={timestamp},v1=bad", now=1731705121
    )
    assert not verify_timestamped_hmac_sha256_signature(
        "short", body, signature, now=1731705121
    )
