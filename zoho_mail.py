"""Send mail through the Zoho Mail REST API (HTTPS), not SMTP.

Zoho's SMTP ports time out from cloud-host egress on 25/465/587 -- that is why
EMAIL_TRANSPORT=legacy left the business with no outbound mail. The REST API
is plain HTTPS and works from anywhere. It needs the ZohoMail.messages.CREATE
and ZohoMail.accounts.READ scopes, granted by the Connect Zoho button.

The sending account is resolved once from /api/accounts: the account whose
primary or alias address matches SMTP_FROM, else the first account.
Attachments are uploaded first and referenced by the ids Zoho returns.
"""
from __future__ import annotations

import base64
import html as _html
import os
import time
from typing import Optional

try:
    import zoho_client
    import zoho_oauth
except Exception:  # pragma: no cover
    zoho_client = zoho_oauth = None  # type: ignore

DC = (os.getenv("ZOHO_DC_SUFFIX") or "com").strip()
MAIL_BASE = f"https://mail.zoho.{DC}/api"

_account_cache: dict = {"id": "", "address": "", "at": 0.0}


def available() -> bool:
    """Connected with mail scopes, per the stored scope string. No network."""
    try:
        return bool(zoho_oauth and zoho_oauth.status().get("mail"))
    except Exception:
        return False


def _account(sender: str) -> tuple[str, str]:
    now = time.time()
    if _account_cache["id"] and now - _account_cache["at"] < 3600:
        return _account_cache["id"], _account_cache["address"]
    resp = zoho_client.api_request("GET", f"{MAIL_BASE}/accounts")
    if resp is None or resp.status_code != 200:
        raise RuntimeError(f"Zoho Mail accounts lookup failed: {getattr(resp, 'status_code', '?')} "
                           f"{getattr(resp, 'text', '')[:160]}")
    accounts = resp.json().get("data") or []
    want = (sender or "").strip().lower()
    chosen = None
    for acc in accounts:
        addrs = {str(acc.get("primaryEmailAddress") or "").lower()}
        for alias in acc.get("emailAddress") or []:
            addrs.add(str(alias.get("mailId") or "").lower())
        addrs.discard("")
        if want and want in addrs:
            chosen = acc
            break
    if chosen is None and accounts:
        chosen = accounts[0]
    if not chosen:
        raise RuntimeError("no Zoho Mail account on this login")
    _account_cache.update({"id": str(chosen.get("accountId")), "address": str(chosen.get("primaryEmailAddress") or want),
                           "at": now})
    return _account_cache["id"], _account_cache["address"]


def account(sender: str = "") -> tuple:
    """Public (account_id, address) for the connected mailbox.

    `_account` is the resolver; this exists so callers outside this module do
    not reach into a private name just to learn which account they are reading.
    """
    return _account(sender or os.getenv("SMTP_FROM") or "")


def send(to: str, subject: str, body_text: str, *, sender: str = "", sender_name: str = "",
         cc: str = "", attachment: Optional[bytes] = None, filename: str = "",
         attachments: Optional[list] = None) -> bool:
    """Deliver one message. Returns True only when Zoho accepted it."""
    if not zoho_client or not zoho_client.is_configured():
        return False
    files = [(raw, name) for raw, name in (attachments or []) if raw and name]
    if attachment and filename:
        files.insert(0, (attachment, filename))
    account_id, from_addr = _account(sender)
    from_addr = sender or from_addr
    payload = {
        "fromAddress": f"{sender_name} <{from_addr}>" if sender_name else from_addr,
        "toAddress": to,
        "subject": subject,
        "content": _html.escape(body_text).replace("\n", "<br>") if "<br>" not in body_text and "<" not in body_text else body_text,
        "mailFormat": "html",
        "askReceipt": "no",
    }
    if cc:
        payload["ccAddress"] = cc
    if files:
        up = zoho_client.api_request(
            "POST", f"{MAIL_BASE}/accounts/{account_id}/messages/attachments",
            params={"uploadType": "multipart", "isInline": "false"},
            files=[("attach", (name, raw, "application/octet-stream"))
                   for raw, name in files],
            headers={"Accept": "application/json"})
        if up is None or up.status_code not in (200, 201):
            raise RuntimeError(f"Zoho Mail attachment upload failed: {getattr(up, 'status_code', '?')}")
        info = up.json().get("data") or []
        if isinstance(info, dict):
            info = [info]
        if len(info) != len(files):
            raise RuntimeError(
                f"Zoho Mail accepted {len(info)} of {len(files)} attachments")
        payload["attachments"] = [
            {"storeName": item.get("storeName"),
             "attachmentPath": item.get("attachmentPath"),
             "attachmentName": item.get("attachmentName") or files[i][1]}
            for i, item in enumerate(info)
        ]
    resp = zoho_client.api_request("POST", f"{MAIL_BASE}/accounts/{account_id}/messages", json=payload)
    if resp is None:
        return False
    if resp.status_code not in (200, 201):
        print(f"[zoho-mail] send failed: {resp.status_code} {resp.text[:200]}", flush=True)
        return False
    return True


def reply(account_id: str, message_id: str, to: str, subject: str, body_text: str,
          *, sender: str = "", sender_name: str = "") -> bool:
    """Reply inside the real Zoho conversation.

    The ordinary send endpoint starts a new message with a new Message-ID, which
    is why a reply sent through it arrives as a separate conversation in the
    customer's client. Zoho's reply endpoint (POST /messages/{messageId} with
    action=Reply) keeps the thread headers, so the answer lands under the
    message the owner was reading.
    """
    if not zoho_client or not zoho_client.is_configured():
        return False
    if not (account_id and message_id and to):
        return False
    from_addr = sender or _account(sender)[1]
    content = (_html.escape(body_text).replace("\n", "<br>")
               if "<br>" not in body_text and "<" not in body_text else body_text)
    payload = {
        "fromAddress": f"{sender_name} <{from_addr}>" if sender_name else from_addr,
        "toAddress": to,
        "subject": subject,
        "content": content,
        "mailFormat": "html",
        "askReceipt": "no",
        "action": "Reply",
    }
    resp = zoho_client.api_request(
        "POST", f"{MAIL_BASE}/accounts/{account_id}/messages/{message_id}", json=payload)
    if resp is None:
        return False
    if resp.status_code not in (200, 201):
        print(f"[zoho-mail] reply failed: {resp.status_code} {resp.text[:200]}", flush=True)
        return False
    return True


def attachments(account_id: str, folder_id: str, message_id: str) -> list:
    """Attachments on one message, excluding inline images.

    Inline images are signature logos and tracking pixels; a solicitation's
    plans and paperwork arrive as attachments, so including inline would put
    noise on the bid card. Shape: [{id, name, size, inline}].
    """
    resp = zoho_client.api_request(
        "GET",
        f"{MAIL_BASE}/accounts/{account_id}/folders/{folder_id}/messages/{message_id}/attachmentinfo",
        params={"includeInline": "false"})
    if resp is None or resp.status_code != 200:
        raise RuntimeError(f"Zoho attachment list failed: {getattr(resp, 'status_code', '?')} "
                           f"{getattr(resp, 'text', '')[:160]}")
    data = resp.json().get("data") or {}
    out = []
    for a in data.get("attachments") or []:
        out.append({
            "id": str(a.get("attachmentId") or ""),
            "name": str(a.get("attachmentName") or ""),
            "size": int(a.get("attachmentSize") or 0),
            "inline": False,
        })
    for a in data.get("inline") or []:
        out.append({
            "id": str(a.get("attachmentId") or ""),
            "name": str(a.get("attachmentName") or ""),
            "size": int(a.get("attachmentSize") or 0),
            "inline": True,
        })
    return [a for a in out if a["id"] and a["name"]]


def attachment_bytes(account_id: str, folder_id: str, message_id: str,
                     attachment_id: str) -> bytes:
    """Download one attachment's raw bytes.

    api_request parses JSON, so this uses the session directly: the endpoint
    answers an octet-stream, and json.loads on a plan set would fail.
    """
    if not zoho_client or not zoho_client.is_configured():
        raise RuntimeError("Zoho is not configured")
    url = (f"{MAIL_BASE}/accounts/{account_id}/folders/{folder_id}"
           f"/messages/{message_id}/attachments/{attachment_id}")
    headers = zoho_client.get_headers()
    if not headers:
        raise RuntimeError("No Zoho access token")
    import requests
    resp = requests.get(url, headers={**headers, "Accept": "application/octet-stream"}, timeout=60)
    if resp.status_code != 200:
        raise RuntimeError(f"Zoho attachment download failed: {resp.status_code} {resp.text[:160]}")
    return resp.content


# --- reading the inbox ------------------------------------------------------------
#
# Replies land in Zoho because that is where MX points. IMAP is switched off on
# the account ("You are yet to enable IMAP"), but the Mail REST API reads the
# same inbox with the ZohoMail.messages.READ scope the connection now carries.
# Messages are flattened into the dict shape inbound_email._ingest consumes, so
# matching, STOP handling and the reply bot are shared with every other path.

def _html_to_text(html_body: str) -> str:
    """Zoho serves bodies as HTML. Flatten it so the inbox shows prose.

    A tag-strip regex alone left the contents of `<style>` behind -- the owner
    read a page of `.externalclass{font-family:Arial}` before every message.
    """
    try:
        import html_text
        return html_text.to_text(html_body or "")
    except Exception:
        import re
        text = re.sub(r"(?is)<(style|script|head|title)[^>]*>.*?</\1>", " ", html_body or "")
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"[ \t\r\f\v]+", " ", _html.unescape(text))
        return text.strip()[:8000]


def inbox_status() -> dict:
    """Can the API read mail right now? One accounts call + a one-message list.

    Deliberately no folders call: /folders needs ZohoMail.folders.READ, which
    the grant does not carry, and messages/view works without a folderId --
    every row names its own folderId, which is all the content call needs.
    """
    out = {"ok": False, "reason": "", "mailbox": "", "via": "Zoho Mail API"}
    if not available():
        out["reason"] = "connection lacks the mail scope"
        return out
    try:
        account_id, address = _account(os.getenv("SMTP_FROM") or "")
        resp = zoho_client.api_request("GET", f"{MAIL_BASE}/accounts/{account_id}/messages/view",
                                       params={"limit": 1})
        if resp is None or resp.status_code != 200:
            raise RuntimeError(f"Zoho Mail list failed: {getattr(resp, 'status_code', '?')} "
                               f"{getattr(resp, 'text', '')[:120]}")
        out.update(ok=True, mailbox=address)
    except Exception as exc:
        out["reason"] = str(exc)[:200]
    return out


def list_recent(days: int = 7, limit: int = 30) -> list:
    """Newest messages across folders as [{id, folder_id, from, to, subject, date, received_ms, summary}]."""
    account_id, address = _account(os.getenv("SMTP_FROM") or "")
    resp = zoho_client.api_request(
        "GET", f"{MAIL_BASE}/accounts/{account_id}/messages/view",
        params={"limit": max(1, min(int(limit), 200)), "sortorder": "false"})
    if resp is None or resp.status_code != 200:
        raise RuntimeError(f"Zoho Mail list failed: {getattr(resp, 'status_code', '?')} {getattr(resp, 'text', '')[:160]}")
    cutoff_ms = (time.time() - max(1, days) * 86400) * 1000
    out = []
    for m in resp.json().get("data") or []:
        try:
            received = float(m.get("receivedTime") or 0)
        except (TypeError, ValueError):
            received = 0
        if received and received < cutoff_ms:
            continue
        out.append({
            "id": str(m.get("messageId") or ""),
            "folder_id": str(m.get("folderId") or ""),
            "account_id": account_id,
            "from": str(m.get("fromAddress") or m.get("sender") or ""),
            "reply_to": str(m.get("replyToAddress") or m.get("replyTo") or m.get("reply_to") or ""),
            "to": str(m.get("toAddress") or address),
            "subject": str(m.get("subject") or ""),
            "received_ms": received,
            "date": time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(received / 1000)) if received else "",
            "summary": str(m.get("summary") or ""),
        })
    return out


def message_text(account_id: str, folder_id: str, message_id: str) -> str:
    resp = zoho_client.api_request(
        "GET", f"{MAIL_BASE}/accounts/{account_id}/folders/{folder_id}/messages/{message_id}/content")
    if resp is None or resp.status_code != 200:
        raise RuntimeError(f"Zoho Mail content failed: {getattr(resp, 'status_code', '?')}")
    data = resp.json().get("data") or {}
    return _html_to_text(str(data.get("content") or ""))


def poll_inbox(db, company_key: str = "construction", mailbox_from: str = "",
               max_results: int = 30, days: int = 7) -> dict:
    """Fetch new inbox messages and hand them to inbound_email._ingest.

    Only messages not already in comms_logs have their body fetched, so a
    15-minute poll costs one list call plus one content call per genuinely
    new message. Our own outbound (sender == mailbox) is skipped.
    """
    import inbound_email
    st = inbox_status()
    if not st["ok"]:
        return {"error": st["reason"] or "Zoho Mail inbox unavailable", "checked": 0}
    try:
        heads = list_recent(days=days, limit=max_results)
    except Exception as exc:
        return {"error": str(exc)[:200], "checked": 0}
    mailbox = (mailbox_from or st.get("mailbox") or "").strip().lower()
    heads = [h for h in heads if h["id"] and h["from"].strip().lower() != mailbox]
    if not heads:
        return {"matched": 0, "inserted": 0, "deduped": 0, "skipped": 0, "unmatched": 0, "checked": 0}
    ids = [f"zoho|{h['id']}" for h in heads]
    seen = set()
    try:
        with db.cursor() as cur:
            cur.execute("SELECT external_id FROM comms_logs WHERE external_id = ANY(%s);", (ids,))
            seen = {r["external_id"] if isinstance(r, dict) else r[0] for r in cur.fetchall()}
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    msgs = []
    for h in heads:
        ext = f"zoho|{h['id']}"
        if ext in seen:
            continue
        try:
            text = message_text(h["account_id"], h["folder_id"], h["id"])
        except Exception as exc:
            print(f"[zoho-mail] content fetch failed for {h['id']}: {exc}", flush=True)
            text = h.get("summary") or ""
        reply_to = (h.get("reply_to") or "").strip()
        if not reply_to:
            try:
                # Best-effort: some Zoho views omit replyTo; details endpoint may include it.
                resp = zoho_client.api_request(
                    "GET",
                    f"{MAIL_BASE}/accounts/{h['account_id']}/folders/{h['folder_id']}/messages/{h['id']}/details")
                if resp is not None and resp.status_code == 200:
                    data = resp.json().get("data") or {}
                    reply_to = str(data.get("replyToAddress") or data.get("replyTo") or "").strip()
            except Exception:
                pass
        msgs.append({"from": h["from"], "to": h["to"], "reply_to": reply_to,
                     "subject": h["subject"], "date": h["date"],
                     "text": text, "external_id": ext,
                     "account_id": h["account_id"], "folder_id": h["folder_id"],
                     "message_id": h["id"]})
    if not msgs:
        return {"matched": 0, "inserted": 0, "deduped": len(heads), "skipped": 0, "unmatched": 0, "checked": len(heads)}
    result = inbound_email._ingest(db, company_key, msgs, mailbox or "hello@bizstackperks.com")
    result["checked"] = len(heads)
    return result
