"""WhatsApp Business Cloud API transport for BuildStack Construction.

Meta posts every inbound WhatsApp message to one webhook as JSON. This module
verifies that payload, flattens it, and sends replies through the Graph API.
Credentials come from the environment (see .env.example); nothing is
hard-coded.

    WHATSAPP_TOKEN                    Meta permanent access token
    WHATSAPP_PHONE_NUMBER_ID          BuildStack business number id
    WHATSAPP_VERIFY_TOKEN             random string, also entered in Meta's app
    WHATSAPP_APP_SECRET               Meta app secret (signs every webhook)
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re

import requests

GRAPH_BASE = "https://graph.facebook.com"


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def graph_version() -> str:
    return _env("WHATSAPP_GRAPH_VERSION") or "v23.0"


def verify_token() -> str:
    return _env("WHATSAPP_VERIFY_TOKEN")


def app_secret() -> str:
    return _env("WHATSAPP_APP_SECRET")


def access_token() -> str:
    return _env("WHATSAPP_TOKEN")


def phone_number_id() -> str:
    return _env("WHATSAPP_PHONE_NUMBER_ID") or _env("WHATSAPP_PHONE_NUMBER_ID_CONSTRUCTION")


def is_configured() -> bool:
    return bool(access_token() and phone_number_id())


def digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def signature_valid(raw_body: bytes, header: str, secret: str | None = None) -> bool:
    """Check Meta's X-Hub-Signature-256 over the raw body. Fails closed."""
    secret = app_secret() if secret is None else secret
    header = (header or "").strip()
    if not secret or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), raw_body or b"", hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)


def _message_text(msg: dict) -> str:
    kind = str(msg.get("type") or "")
    if kind == "text":
        return str((msg.get("text") or {}).get("body") or "")
    if kind == "button":
        button = msg.get("button") or {}
        return str(button.get("text") or button.get("payload") or "")
    if kind == "interactive":
        interactive = msg.get("interactive") or {}
        reply = interactive.get("button_reply") or interactive.get("list_reply") or {}
        return str(reply.get("title") or "")
    if kind in ("image", "video", "document", "audio", "sticker"):
        media = msg.get(kind) or {}
        caption = str(media.get("caption") or "").strip()
        return caption or f"[{kind} message]"
    if kind == "location":
        loc = msg.get("location") or {}
        return f"[location] {loc.get('latitude')},{loc.get('longitude')}"
    return f"[{kind or 'unsupported'} message]"


def parse_updates(payload: dict) -> list[dict]:
    """Flatten Meta's nested webhook payload into one dict per inbound message."""
    out: list[dict] = []
    for entry in (payload or {}).get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            metadata = value.get("metadata") or {}
            pid = str(metadata.get("phone_number_id") or "")
            names = {}
            for contact in value.get("contacts") or []:
                wa_id = str(contact.get("wa_id") or "")
                profile = contact.get("profile") or {}
                if wa_id:
                    names[wa_id] = str(profile.get("name") or "")
            for msg in value.get("messages") or []:
                sender = str(msg.get("from") or "")
                if not sender:
                    continue
                out.append({
                    "phone_number_id": pid,
                    "from": sender,
                    "name": names.get(sender, ""),
                    "text": _message_text(msg),
                    "message_id": str(msg.get("id") or ""),
                    "type": str(msg.get("type") or ""),
                    "timestamp": str(msg.get("timestamp") or ""),
                })
    return out


def send_message(to: str, body: str, *, reply_to: str = "") -> bool:
    """Send a text message. Returns False rather than raising."""
    token = access_token()
    pid = phone_number_id()
    to_digits = digits(to)
    body = (body or "").strip()
    if not token or not pid or not to_digits or not body:
        return False
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_digits,
        "type": "text",
        "text": {"preview_url": False, "body": body[:4096]},
    }
    if reply_to:
        payload["context"] = {"message_id": reply_to}
    ok = False
    try:
        resp = requests.post(
            f"{GRAPH_BASE}/{graph_version()}/{pid}/messages",
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        ok = bool(resp.ok)
        if not ok:
            print(f"[whatsapp] send failed {resp.status_code}: {resp.text[:300]}", flush=True)
    except requests.RequestException as exc:
        print(f"[whatsapp] send error: {exc}", flush=True)
    return ok
