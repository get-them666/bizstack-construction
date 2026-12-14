"""BuildStack Construction LLC — FastAPI web app.

Broom Service is an in-house division of BuildStack Construction LLC (short-term
rental operations). This site is a
licensed general contractor's marketing + lead engine:

- Public marketing site with services, portfolio, about, and a free-estimate form
- Lead pipeline (new -> contacted -> quoted -> deposit -> in_progress -> completed)
- Stripe project deposits (reserve a project / book a site survey)
- 24/7 AI phone & SMS assistant that captures leads (SignalWire + OpenAI)
- Admin dashboard, appearance/theme controls, and an owner copilot

Same stack and conventions as the Broom Service app, in its own repo + deploy.
"""

import os
import io
import csv
import html
import json
import logging
import re
import uuid
import hmac
import hashlib
import secrets
import threading
import time
import urllib.parse
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from datetime import datetime, date, timedelta, timezone
from zoneinfo import ZoneInfo
from contextlib import asynccontextmanager

import asyncio
import psycopg
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
try:
    from psycopg_pool import ConnectionPool
except ImportError:  # psycopg_pool is optional; falls back to per-request connections
    ConnectionPool = None
from fastapi import FastAPI, Request, Form, UploadFile, File, Query, Response, Depends, HTTPException, status, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, Response, StreamingResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
import aiosmtplib
from email.message import EmailMessage

from con_ai_agent import BusinessAIAgent, ModelUnavailable, ToolBudgetExhausted
import con_ai_agent
from loan_outreach import start_outreach_tasks
import brand
import documents_service
import team_messages
import review_requests
import settings_status
import today
import followups
import call_list
import zoho_oauth
import zoho_campaigns
import copilot_memory
import lead_pipeline
import outreach_queue
import copilot_tasks
import copilot_ops
from stripe_service import StripeService
import permit_enricher
import permit_stats
import email_fetcher
import bid_costing
import bid_scope_skeleton
import bid_takeoff
import job_documents
import lead_documents
import bid_contact
import bid_notes
import direct_deposit
import letter_batches
import deposit_instructions
import login_throttle
import bid_deposit
import bid_signing
import bid_package_pdf
import build_bid_documents
import auth0_service
import auth0_login
import material_picker
import takeoff
import supplier_prices
import ledger
import ledger_sync
import ledger_bridge
import tax_export
import funding_referrals
import bid_opportunities
import bid_sources
import bid_housekeeping
import bid_outcome_detect
import bid_followup
import tour_share
from signalwire_service import SignalWireService, e164 as _e164_number
import vapi_service
import zoho_sync
import zoho_books_sync
import property_service
import estimating_service
import auto_reply
import permit_service
import site_theme
import auth_service
import portal_service
import contract_signing
import zoho_payments
import change_orders
import job_costing
import construction_radar
import materials_service
import supplier_adapters
import training_service
import lead_sources
import scrap_io
import inbound_email
import google_oauth
import google_maps
import photo_store
import autodesk_oauth
import skiptrace_service
import skip_sherpa_service
import pnc_importer
import pdl_contact_service
import resimply_service
import leads_db
import tidy_service
# Lead pipeline (lifecycle, intake, work queue, store). Vendored in this repo at
# bizstack_leads/ -- it is this company's own code, not a dependency on another
# repository. See the lead routes below for the cutover.
from bizstack_leads import lifecycle as lead_lifecycle
from bizstack_leads import intake as lead_intake
from bizstack_leads import queue as lead_queue
from bizstack_leads import store as lead_store
import accurate_append
import abc_supply
import lowes_api
import materials_service
import quoting
import quote_documents
import suppression
import transport_health
logger = logging.getLogger("construction")

db_url = os.getenv("DATABASE_URL", "postgresql://shaun:secret@localhost:5432/buildstack")
templates = Jinja2Templates(directory="templates/construction")

# Jinja2 filter to convert UTC timestamps to Eastern Time with clean formatting
def format_eastern(dt, fmt="%b %-d, %Y • %-I:%M %p EST"):
    """Convert a datetime (UTC or aware) to Eastern Time and format it."""
    if dt is None:
        return ""
    try:
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        
        # If dt is a string, parse it
        if isinstance(dt, str):
            # Handle ISO format with timezone
            if '+' in dt or 'Z' in dt:
                dt = dt.replace('Z', '+00:00')
                try:
                    dt = datetime.fromisoformat(dt)
                except:
                    return dt
            else:
                try:
                    dt = datetime.fromisoformat(str(dt))
                except:
                    return str(dt)
        
        # If dt is naive (no timezone), assume UTC
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        
        # Convert to Eastern Time
        eastern = ZoneInfo("America/New_York")
        dt_eastern = dt.astimezone(eastern)
        
        # Format with clean human-readable format
        return dt_eastern.strftime(fmt)
    except Exception as e:
        # Fallback: return as-is if conversion fails
        return str(dt) if dt else ""

# Register the filter with Jinja2
templates.env.filters["format_eastern"] = format_eastern

stripe_svc = StripeService()
signalwire = SignalWireService()
# The number inbound calls/texts arrive from, i.e. the "recipient" for an inbound
# row. It used to be the literal string 'system', making inbound unattributable.
SIGNALWIRE_NUMBER = os.getenv("SIGNALWIRE_PHONE", "") or "system"
vapi = vapi_service.VapiService(default_base="https://construction.bizstackperks.com")
APP_TZ = ZoneInfo(os.getenv("APP_TIMEZONE", "America/New_York"))

LEAD_STATUSES = ["new", "contacted", "engaged", "quoted", "won", "lost"]
STATUS_LABELS = {
    "new": "New", "contacted": "Contacted", "engaged": "Replied",
    "quoted": "Quoted", "won": "Won", "lost": "Lost",
}
# Back-logged work is recorded after the fact; these legacy stage names drive
# the project status on creation and are not part of the live lead funnel.
BACKLOG_STATUSES = ["completed", "in_progress", "deposit"]

# Permits carry no phone or email, so they can never move through the pipeline
# above. They get their own actions instead: work the address, then record the
# contact you made. "closed" is legacy data from the old permit page and is
# shown as Archived so it stays visible without cluttering the active flow.
PERMIT_STATUSES = ["new", "mailed", "knocked", "contacted", "won", "lost", "closed"]
PERMIT_STATUS_LABELS = {
    "new": "Not worked", "mailed": "Mailed", "knocked": "Knocked",
    "contacted": "Reached them", "won": "Won the job", "lost": "Lost",
    "closed": "Archived",
}
PERMIT_STATUS_COLORS = {
    "new": "amber", "mailed": "sky", "knocked": "violet", "contacted": "blue",
    "won": "emerald", "lost": "slate", "closed": "slate",
}


# --- Lead source visibility ------------------------------------------------
# Scrap.io is the only gated source left. The federal (SAM.gov) scanner was
# removed outright on 2026-10-13 along with its rows -- the operator does not
# pursue government work -- so there is no source here to toggle back on.
def hidden_lead_sources() -> list:
    """Lead `source` values to exclude from owner-facing lists and counts.

    Each source is gated on its own env var, so turning one off hides only its
    own leads. SAM.gov is gone entirely (see lead_sources) -- the operator does
    not pursue government work -- so it is no longer a toggle here.
    """
    hidden = []
    if not scrap_io.enabled():
        hidden.append("scrap-io")
    return hidden


def source_visibility_clause(alias: str = "") -> str:
    """SQL fragment excluding hidden sources. Returns '' when nothing is hidden."""
    hidden = hidden_lead_sources()
    if not hidden:
        return ""
    pfx = f"{alias}." if alias else ""
    return " AND " + " AND ".join(f"COALESCE({pfx}source, '') <> %s" for _ in hidden)


def source_visibility_params() -> list:
    return list(hidden_lead_sources())


# --- contacts we ALREADY hold, keyed to a street address ---------------------
def _known_contacts_for(cur, street, city, state, zip_code) -> list:
    """Contacts already held for one address. [] when there are none.

    The single-address form of contacts_at_addresses(), for the two owner-lookup
    routes. Same filters, same reason: this is our own data, not a vendor's.
    """
    row_id = contacts_at_addresses(cur, [{"id": 0, "address": (
        f"{street or ''}, {city or ''}, {state or ''} {zip_code or ''}").strip()}])
    return [dict(c) for c in (row_id.get(0) or [])]


def _permit_address_parts(row: dict) -> dict:
    """Combine a permit's situs address with city/state/ZIP stored separately."""
    raw = (row.get("address") or "").strip()
    parsed = skiptrace_service.parse_address(raw)
    street = parsed.get("street") if parsed.get("ok") else raw.split(",")[0].strip()
    city = (parsed.get("city") or row.get("city") or "").strip()
    state = (parsed.get("state") or row.get("state") or "").strip().upper()
    zipcode = (parsed.get("zipcode") or row.get("postal_code") or "").strip()
    if city and not parsed.get("city"):
        street = re.sub(
            rf"(?:,\s*|\s+){re.escape(city)}\s*$", "", street or "", flags=re.IGNORECASE
        ).strip(" ,")
    if not street:
        return {"ok": False, "why": "empty street"}
    if not city:
        return {"ok": False, "why": "no city"}
    if len(state) != 2:
        return {"ok": False, "why": "no state"}
    return {
        "ok": True, "street": street, "city": city.upper(),
        "state": state, "zipcode": zipcode,
        "formatted": ", ".join(part for part in [
            street, city.upper(),
            " ".join(value for value in [state, zipcode] if value),
        ] if part),
    }


def contacts_at_addresses(cur, rows, id_key: str = "id",
                          address_key: str = "address") -> dict:
    """Map row id -> contact details already held for that street address.

    WHY THIS EXISTS RATHER THAN A PROVIDER CALL
    The assessor record gives an owner NAME and no way to reach them, which made
    it look like reaching a permit lead required buying a skip-trace vendor.
    But the answer is often already in this table. Lead #1004 is
    "Leonard G Barlow Jr / leonard.barlow@gmail.com" at 8494 LYNN RIVER ROAD --
    the same address the Owner Lookup resolves to "Leonard G Barlow" from
    RentCast. The owner already had the email; nothing on the permit card or the
    lookup page said so, so it was invisible.

    So this reads `leads` rather than calling anyone. No key, no quota, no
    network, and it cannot be rate limited. RentCast is still the right tool for
    the 529 addresses that have NO lead row at all; this is for the ones we have
    already enriched.

    TWO FILTERS ARE LOAD-BEARING
    Placeholder values are excluded: every permit row carries a synthetic
    `@lead.local` tracking address, and treating that as an email would put a
    dead address on the card and make the app look like it had contact data it
    does not. Same for the junk phone tokens ('unknown', 'n/a', '-').

    Hidden sources are excluded too. Scrap.io spends credits and is gated off
    by default, so surfacing its contacts onto permit cards would leak a
    deliberately hidden source through a side door.

    One query for the whole page, not one per row. Contacts are deduped per
    address: the same person can hold several rows at one house.
    """
    wanted = {}
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        parsed = skiptrace_service.parse_address(r.get(address_key) or "")
        if not parsed["ok"]:
            continue
        key = skiptrace_service.normalize_address(
            parsed["street"], parsed["city"], parsed["state"], parsed["zipcode"])
        wanted.setdefault(key, []).append(r.get(id_key))

    if not wanted:
        return {}

    cur.execute(
        "SELECT name, email, phone, status, source, address FROM leads "
        "WHERE address IS NOT NULL AND BTRIM(address) <> '' "
        "  AND ((email IS NOT NULL AND BTRIM(email) <> '' "
        "        AND LOWER(email) NOT LIKE '%%@lead.local') "
        "    OR (phone IS NOT NULL AND BTRIM(phone) <> '' "
        "        AND LOWER(BTRIM(phone)) NOT IN ('unknown','n/a','none','-','none'))) "
        + source_visibility_clause() + ";",
        tuple(source_visibility_params()),
    )

    bucket: dict = {}
    for row in cur.fetchall():
        parsed = skiptrace_service.parse_address(row.get("address") or "")
        if not parsed["ok"]:
            continue
        key = skiptrace_service.normalize_address(
            parsed["street"], parsed["city"], parsed["state"], parsed["zipcode"])
        if key not in wanted:
            continue
        email = (row.get("email") or "").strip().lower()
        if email.endswith("@lead.local"):
            email = ""
        phone = (row.get("phone") or "").strip()
        if phone.lower() in ("unknown", "n/a", "none", "-"):
            phone = ""
        if not email and not phone:
            continue
        # Same person, several rows at one house (permits re-ingested). Key the
        # dedupe on the contact itself so the card shows one line, not three.
        ident = (email, phone)
        if any(c["_ident"] == ident for c in bucket.setdefault(key, [])):
            continue
        bucket[key].append({
            "_ident": ident,
            "name": (row.get("name") or "").strip(),
            "email": email,
            "phone": phone,
            "status": row.get("status") or "",
            "source": row.get("source") or "",
        })

    out = {}
    for key, ids in wanted.items():
        contacts = bucket.get(key)
        if contacts:
            for row_id in ids:
                out[row_id] = contacts
    return out


# --- Company identity (env-driven so both brands stay configurable) ---------
def company() -> dict:
    return {
        # Registered 2026-10-28 as BuildStack Construction LLC (SCC 12097281);
        # brand.py is the single source for the name and entity details.
        "name": brand.name(),
        "short_name": brand.short_name(),
        "entity_id": brand.entity_id(),
        "entity_line": brand.entity_line(),
        "address": brand.mailing_address(),
        "phone": os.getenv("COMPANY_PHONE", "+1 (757) 846-9275"),
        "phone_e164": os.getenv("VAPI_PHONE", "+17578469275"),
        "email": os.getenv("COMPANY_EMAIL", "hello@bizstackperks.com"),
        "domain": os.getenv("COMPANY_DOMAIN", "construction.bizstackperks.com"),
        "license": os.getenv("CONTRACTOR_LICENSE", ""),
        "service_area": os.getenv(
            "SERVICE_AREA",
            "Williamsburg–Hampton Roads, VA · Currituck County & Elizabeth City, NC",
        ),
        # "Founded 2026" contradicted the owner's own copy -- 32 years in the
        # trade, six of them as a federal construction inspector. The company
        # formed recently; the experience did not.
        "founded": "2026",
    }


def _absolute_app_base() -> str:
    """Public https base URL for carrier-fetched SWML and tool callbacks.

    SignalWire fetches these URLs itself, so a relative path (what an empty
    APP_BASE_URL produced) or an http one is unusable: the call connects but
    the carrier has no instructions to run. Fall back to the public company
    domain rather than sending the carrier a URL it cannot reach.
    """
    base = (os.getenv("APP_BASE_URL") or "").strip().rstrip("/")
    if not base.lower().startswith("https://"):
        base = f"https://{company()['domain']}".rstrip("/")
    return base


def _money(value):
    try:
        return f"${float(value or 0) / 100:,.0f}"
    except (TypeError, ValueError):
        return "—"


def _owner_quote_alert(
    *, lead_id: int, name: str = "", phone: str = "", email: str = "",
    service: str = "", address: str = "", source: str = "",
    quote_range: str = "", message: str = "", created_at=None,
) -> dict:
    """Email + SMS the owner about one quote request. Never raises.

    Runs in a daemon thread via ``_notify_owner_quote_bg``. A transport failure
    is logged and returns False; it must never affect the customer's quote
    response or the lead row.
    """
    result = {"email": 0, "email_sent": 0, "sms": False, "error": ""}
    when = (created_at or datetime.now(timezone.utc)).astimezone(APP_TZ)
    when_label = when.strftime("%b %d, %Y %-I:%M %p %Z")
    owner_targets = [
        t.strip() for t in (
            os.getenv("NOTIFY_EMAIL") or os.getenv("ADMIN_EMAIL")
            or company().get("email") or ""
        ).split(",") if t.strip()
    ]
    range_line = quote_range or "see the lead card"

    try:
        cfg = documents_service.smtp_config_from_env()
        if not documents_service.smtp_configured(cfg):
            raise RuntimeError("email transport not configured")
        subject = (
            f"New BuildStack quote #{lead_id} — {name or 'New inquiry'}"
            + (f" — {service}" if service else "")
        )[:180]
        body = "\n".join([
            f"New quote request #{lead_id}",
            f"Submitted: {when_label}",
            f"Name: {name or '—'}",
            f"Phone: {phone or '—'}",
            f"Email: {email or '—'}",
            f"Service: {service or '—'}",
            f"Ballpark: {range_line}",
            f"Address: {address or '—'}",
            f"Source: {source or '—'}",
            "",
            (f"Customer note: {message[:800]}" if message else ""),
            "",
            f"Open the lead: https://{company()['domain']}/leads/{lead_id}",
        ])
        for to in owner_targets:
            result["email"] += 1
            try:
                delivered = auto_reply.run_coro(
                    documents_service.send_email(cfg, to, subject, body)
                )
                if delivered:
                    result["email_sent"] += 1
                    print(f"[quote-alert] emailed {to} for lead #{lead_id}", flush=True)
                else:
                    result["error"] = f"email to {to} not delivered"
                    print(f"⚠️ [quote-alert] email to {to} not delivered for lead #{lead_id}", flush=True)
            except Exception as exc:  # noqa: BLE001
                result["error"] = str(exc)[:200]
                print(f"⚠️ [quote-alert] email to {to} failed for lead #{lead_id}: {exc}", flush=True)
    except Exception as exc:  # noqa: BLE001
        result["error"] = str(exc)[:200]
        print(f"⚠️ [quote-alert] email path failed for lead #{lead_id}: {exc}", flush=True)

    mobile = (os.getenv("OWNER_MOBILE") or "").strip()
    if mobile:
        sms = (
            f"New BuildStack quote #{lead_id}: {name or 'New inquiry'}"
            + (f", {phone}" if phone else "")
            + (f" — {service}" if service else "")
            + (f" — {range_line}" if quote_range else "")
        )[:300]
        try:
            sw = SignalWireService()
            if not sw.is_configured():
                print(f"⚠️ [quote-alert] SMS skipped for lead #{lead_id}: SignalWire not configured", flush=True)
            elif sw.send_sms(mobile, sms):
                result["sms"] = True
                print(f"[quote-alert] SMS sent to owner for lead #{lead_id}", flush=True)
            else:
                print(f"⚠️ [quote-alert] SMS to owner failed for lead #{lead_id}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"⚠️ [quote-alert] SMS path failed for lead #{lead_id}: {exc}", flush=True)
    else:
        print(f"⚠️ [quote-alert] OWNER_MOBILE not set; SMS skipped for lead #{lead_id}", flush=True)
    return result


def _notify_owner_quote_bg(**kwargs) -> None:
    """Start the owner email/SMS alert without blocking the customer response."""
    try:
        threading.Thread(
            target=_owner_quote_alert, kwargs=kwargs, daemon=True,
            name=f"quote-alert-{kwargs.get('lead_id', 'new')}",
        ).start()
    except Exception as exc:  # noqa: BLE001
        print(f"⚠️ [quote-alert] could not start notification thread: {exc}", flush=True)


templates.env.filters["money"] = _money
templates.env.filters["bid_notes"] = bid_notes.format_notes
# Plain-text twin of bid_notes for the raw view: same decode/strip pass, no
# added markup, so the "Raw email text" panel cannot show encoded padding.
templates.env.filters["bid_notes_text"] = bid_notes.sanitize


def _bid_due_filter(bid) -> dict:
    """One due-date answer for both the board and the card."""
    return bid_opportunities.due_state(bid.get("status"), bid.get("due_date"))


templates.env.filters["bid_due"] = _bid_due_filter



def _probe_external_limits() -> None:
    """Poll the two vendor caps that fail silently.

    Both of these produce "nothing happened" rather than an error anyone sees:
    Vapi returns a call id even when the call dies at start on the outbound
    daily limit, and a spent RentCast budget simply makes every lookup return
    no result. The Copilot then reports "the lookup found nothing", which is
    true and useless.
    """
    key = (os.getenv("VAPI_API_KEY") or "").strip()
    if key:
        try:
            import urllib.request as _ur
            req = _ur.Request("https://api.vapi.ai/call?limit=10",
                              headers={"Authorization": f"Bearer {key}",
                                       "User-Agent": "bizstack-voice/1.0"})
            with _ur.urlopen(req, timeout=20) as r:
                calls = json.load(r)
            out = [c for c in (calls or []) if c.get("type") == "outboundPhoneCall"]
            if out:
                why = str(out[0].get("endedReason") or "")
                if "limit" in why.lower():
                    transport_health.record("calls", False, f"Vapi outbound limit: {why}")
                else:
                    transport_health.record("calls", True)
        except Exception as exc:  # noqa: BLE001
            print(f"[transport-health] vapi probe failed: {exc}", flush=True)

    try:
        import property_service
        b = property_service.budget_summary()
        if b.get("configured") and b.get("remaining") is not None:
            if b["remaining"] <= 0:
                transport_health.record(
                    "lookups", False,
                    f"RentCast monthly budget spent ({b.get('spent')}/{b.get('limit')})")
            else:
                transport_health.record("lookups", True)
    except Exception as exc:  # noqa: BLE001
        print(f"[transport-health] rentcast probe failed: {exc}", flush=True)


def _transport_health_loop() -> None:
    """Notice when a transport dies, and say so once.

    SignalWire SMS failed for three weeks with `inactive_campaign` and the only
    trace was a line in the logs: follow-ups were quietly skipped and nobody
    knew. This mails the owner on the transition down and again on recovery --
    deliberately not once per failure.
    """
    import time as _time
    while True:
        try:
            cfg = documents_service.smtp_config_from_env()

            def _notify(channel: str, ok: bool, detail: str) -> None:
                to = (os.getenv("NOTIFY_EMAIL") or os.getenv("ADMIN_EMAIL") or "").strip()
                if not to or not documents_service.smtp_configured(cfg):
                    print(f"[transport-health] {channel} {'up' if ok else 'DOWN'} "
                          f"(no email configured to alert)", flush=True)
                    return
                if ok:
                    subject = f"[BuildStack] {channel} sending recovered"
                    body = f"{channel} is delivering again."
                else:
                    subject = f"[BuildStack] {channel} transport is DOWN"
                    body = (f"{channel} sends are failing:\n\n{detail}\n\n"
                            f"Nothing is going out on this channel until it is fixed.")
                auto_reply.run_coro(documents_service.send_email(
                    cfg, to, subject, body.replace("\n", "<br>")))

            _probe_external_limits()
            try:
                import outbound_watchdog
                outbound_watchdog.check_and_record()
            except Exception as exc:  # noqa: BLE001 - a monitor must never kill the loop
                print(f"[transport-health] outbound watchdog failed: {exc}", flush=True)
            transport_health.maybe_alert(_notify)
        except Exception as exc:  # noqa: BLE001 - a monitor must never kill the app
            print(f"[transport-health] loop error: {exc}", flush=True)
        _time.sleep(600)


def _notification_health_check():
    """Log transport status once daily so silent failures surface.

    This is a simple diagnostic log, not an alert. It runs once at boot and
    then once every 24 hours. The goal is to make it obvious in the logs when
    SMTP/ZeptoMail/Gmail/SignalWire are not configured, so the owner knows
    why notifications are not going out.
    """
    import time as _time
    last_check = getattr(_notification_health_check, '_last', 0)
    if _time.time() - last_check < 86400:
        return
    _notification_health_check._last = _time.time()

    try:
        cfg = documents_service.smtp_config_from_env()
        print(f"[transport-health] SMTP configured: {documents_service.smtp_configured(cfg)}", flush=True)
    except Exception as e:
        print(f"[transport-health] SMTP config check failed: {e}", flush=True)

    print(f"[transport-health] ZEPTOMAIL_TOKEN set: {bool((os.getenv('ZEPTOMAIL_TOKEN','') or '').strip())}", flush=True)
    print(f"[transport-health] EMAIL_TRANSPORT: {(os.getenv('EMAIL_TRANSPORT','') or 'gmail').strip()}", flush=True)
    print(f"[transport-health] SIGNALWIRE_PROJECT_ID set: {bool(os.getenv('SIGNALWIRE_PROJECT_ID'))}", flush=True)
    print(f"[transport-health] SIGNALWIRE_API_TOKEN set: {bool(os.getenv('SIGNALWIRE_API_TOKEN'))}", flush=True)
    print(f"[transport-health] OWNER_MOBILE set: {bool((os.getenv('OWNER_MOBILE','') or '').strip())}", flush=True)
    print(f"[transport-health] NOTIFY_EMAIL: {(os.getenv('NOTIFY_EMAIL','') or '').strip() or '(not set)'}", flush=True)

    # Retry any failed emails from the queue
    try:
        from documents_service import retry_failed_emails
        retried = retry_failed_emails()
        if retried:
            print(f"[transport-health] retried {retried} failed email(s) from queue", flush=True)
    except Exception as e:
        print(f"[transport-health] email retry failed: {e}", flush=True)

    # Deliverability probe: a provider can start refusing mail while every
    # inbound poll still succeeds, which is how the 2026-11-18 Zoho block went
    # unnoticed. One real send a day; if it fails, text the owner immediately.
    try:
        import transport_health
        import zoho_mail
        to = (os.getenv("NOTIFY_EMAIL") or os.getenv("ADMIN_EMAIL")
              or (os.getenv("SMTP_FROM") or "")).strip()
        if to and zoho_mail.available():
            ok = zoho_mail.send(
                to, "BuildStack mail check (automated)",
                "Daily send check — no action needed.",
                sender=os.getenv("SMTP_FROM") or "",
                sender_name=os.getenv("SMTP_NAME") or "")
            transport_health.record("email", bool(ok), "daily Zoho probe")
            print(f"[transport-health] Zoho probe: {'ok' if ok else 'FAILED'}", flush=True)
            if not ok:
                mobile = (os.getenv("OWNER_MOBILE") or "").strip()
                if mobile:
                    signalwire.send_sms(
                        mobile,
                        "BuildStack email is DOWN: Zoho refused the daily send "
                        "check. Replies and invoices are not going out.")
    except Exception as e:
        print(f"[transport-health] Zoho probe failed: {e}", flush=True)


@asynccontextmanager
async def lifecycle(app: FastAPI):
    print("📡 Initing cloud-native table migration layer check...")
    # Warm the pool before the startup DDL block and the background threads, so
    # the first real request isn't the one paying to build a connection.
    _db_pool()
    try:
        with psycopg.connect(db_url) as conn:
            with conn.cursor() as cur:
                cur.execute("""
                CREATE TABLE IF NOT EXISTS leads (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(255) NOT NULL,
                    phone VARCHAR(50) NOT NULL,
                    email VARCHAR(255),
                    project_type VARCHAR(120),
                    address VARCHAR(255),
                    budget VARCHAR(120),
                    timeline VARCHAR(120),
                    description TEXT,
                    source VARCHAR(50) DEFAULT 'website',
                    company VARCHAR(40) DEFAULT 'construction',
                    status VARCHAR(50) DEFAULT 'new',
                    deposit_status VARCHAR(50) DEFAULT 'none',
                    deposit_cents INTEGER,
                    stripe_session_id VARCHAR(255),
                    notes TEXT,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS company VARCHAR(40) DEFAULT 'construction';")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_leads_company ON leads(company);")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS deposit_status VARCHAR(50) DEFAULT 'none';")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS deposit_cents INTEGER;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS stripe_session_id VARCHAR(255);")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS notes TEXT;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS draft_reply TEXT;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS zoho_contact_id VARCHAR(120);")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS payments (
                    id SERIAL PRIMARY KEY,
                    lead_id INTEGER REFERENCES leads(id),
                    stripe_session_id VARCHAR(255),
                    stripe_payment_intent_id VARCHAR(255),
                    amount_cents INTEGER NOT NULL,
                    currency VARCHAR(10) DEFAULT 'usd',
                    company VARCHAR(40) DEFAULT 'construction',
                    status VARCHAR(50) NOT NULL DEFAULT 'paid',
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("ALTER TABLE payments ADD COLUMN IF NOT EXISTS company VARCHAR(40) DEFAULT 'construction';")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS login_otps (
                    id SERIAL PRIMARY KEY,
                    role VARCHAR(50) NOT NULL,
                    actor_id INTEGER,
                    email VARCHAR(255),
                    code_hash VARCHAR(255) NOT NULL,
                    attempts INTEGER DEFAULT 0,
                    consumed BOOLEAN DEFAULT FALSE,
                    expires_at TIMESTAMP WITH TIME ZONE,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS comms_logs (
                    id SERIAL PRIMARY KEY,
                    direction VARCHAR(10) NOT NULL,
                    channel VARCHAR(20) NOT NULL,
                    sender VARCHAR(255) NOT NULL,
                    recipient VARCHAR(255) NOT NULL,
                    message_body TEXT,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                # Attribute each outbound touch to the lead it was made for, not
                # just the address it was sent to. Without this the contact policy
                # can only count per (channel, recipient), so a lead mailed a
                # letter on channel 'mail' starts that channel's counter at zero
                # and could be mailed twice AND emailed twice - four contacts
                # against a once-then-5-days rule. Nullable on purpose: historical
                # rows stay NULL and the policy falls back to recipient counting
                # for them, so this backfills forward instead of resetting.
                #
                # This ALTER has to sit AFTER the CREATE above. It used to run ~40
                # lines earlier, so on an empty database it failed with
                # 'relation "comms_logs" does not exist' -- and because the whole
                # block is one transaction, the rollback also discarded the leads
                # table created before it. The app could not bootstrap a fresh
                # database at all; it only ever worked in production because
                # comms_logs had existed there for months.
                cur.execute("ALTER TABLE comms_logs ADD COLUMN IF NOT EXISTS lead_id INTEGER;")
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS idx_comms_logs_lead
                    ON comms_logs (lead_id, direction, created_at)
                    WHERE lead_id IS NOT NULL;
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS copilot_tool_log (
                    id BIGSERIAL PRIMARY KEY,
                    tool_name VARCHAR(120) NOT NULL,
                    tool_args JSONB NOT NULL DEFAULT '{}',
                    ok BOOLEAN NOT NULL DEFAULT TRUE,
                    error TEXT,
                    called_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS idx_copilot_tool_log_tool ON copilot_tool_log(tool_name, called_at DESC);")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_copilot_tool_log_called ON copilot_tool_log(called_at DESC);")
                inbound_email._ensure_schema(cur)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id SERIAL PRIMARY KEY,
                    email VARCHAR(255) UNIQUE NOT NULL,
                    password_hash VARCHAR(255) NOT NULL,
                    role VARCHAR(50) DEFAULT 'admin',
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS name VARCHAR(255) DEFAULT '';")
                cur.execute("ALTER TABLE users ALTER COLUMN password_hash DROP NOT NULL;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS property_sqft INTEGER;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS estimate_low_cents INTEGER;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS estimate_high_cents INTEGER;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS estimate_json TEXT;")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS supplies_inventory (
                    id SERIAL PRIMARY KEY,
                    company VARCHAR(40) NOT NULL DEFAULT 'construction',
                    item_name VARCHAR(255) NOT NULL,
                    sku VARCHAR(120),
                    category VARCHAR(120),
                    qty_on_hand NUMERIC(12,2) NOT NULL DEFAULT 0,
                    unit VARCHAR(50) DEFAULT 'each',
                    reorder_level NUMERIC(12,2) NOT NULL DEFAULT 0,
                    notes TEXT,
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS idx_supplies_company ON supplies_inventory(company);")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS listing_url VARCHAR(512);")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS campaign VARCHAR(80);")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS referral_code VARCHAR(120);")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS analysis_json TEXT;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS funding_needed BOOLEAN DEFAULT FALSE;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS funding_use TEXT;")
                # The /finance form asks for an amount. This column already exists
                # on the live table but nothing created it on a fresh database,
                # so a new environment would silently drop the field.
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS funding_amount_cents INTEGER;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS partner_id INTEGER;")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS lead_posts (
                    post_id TEXT PRIMARY KEY,
                    subreddit TEXT,
                    created_utc TEXT,
                    lead_id INTEGER
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS lead_source_seen (
                    source VARCHAR(40) NOT NULL,
                    external_id TEXT NOT NULL,
                    lead_id INTEGER,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (source, external_id)
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS crew (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(255) NOT NULL,
                    phone VARCHAR(50) NOT NULL,
                    email VARCHAR(255),
                    role VARCHAR(50) DEFAULT 'crew',
                    pay_type VARCHAR(20) DEFAULT 'hourly',
                    pay_rate NUMERIC(10,2) DEFAULT 0,
                    pin_hash VARCHAR(255),
                    is_active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("ALTER TABLE crew ADD COLUMN IF NOT EXISTS stripe_account_id VARCHAR(255);")
                cur.execute("ALTER TABLE crew ADD COLUMN IF NOT EXISTS bank_status VARCHAR(20) DEFAULT 'none';")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS projects (
                    id SERIAL PRIMARY KEY,
                    lead_id INTEGER REFERENCES leads(id),
                    name VARCHAR(255) NOT NULL,
                    address VARCHAR(255),
                    summary TEXT,
                    start_date DATE,
                    end_date DATE,
                    status VARCHAR(50) DEFAULT 'planned',
                    notes TEXT,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS project_assignments (
                    id SERIAL PRIMARY KEY,
                    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    crew_id INTEGER NOT NULL REFERENCES crew(id) ON DELETE CASCADE,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (project_id, crew_id)
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS clock_events (
                    id SERIAL PRIMARY KEY,
                    crew_id INTEGER NOT NULL REFERENCES crew(id),
                    project_id INTEGER REFERENCES projects(id),
                    punch_in_at TIMESTAMP WITH TIME ZONE,
                    punch_out_at TIMESTAMP WITH TIME ZONE,
                    punch_in_lat NUMERIC(9,6),
                    punch_in_lng NUMERIC(9,6),
                    punch_out_lat NUMERIC(9,6),
                    punch_out_lng NUMERIC(9,6),
                    work_type VARCHAR(20) DEFAULT 'regular',
                    notes TEXT,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS timesheets (
                    id SERIAL PRIMARY KEY,
                    crew_id INTEGER NOT NULL REFERENCES crew(id),
                    project_id INTEGER REFERENCES projects(id),
                    work_date DATE NOT NULL,
                    start_time VARCHAR(10),
                    end_time VARCHAR(10),
                    hours NUMERIC(6,2) NOT NULL,
                    work_type VARCHAR(20) DEFAULT 'regular',
                    source VARCHAR(20) DEFAULT 'manual',
                    status VARCHAR(20) DEFAULT 'submitted',
                    notes TEXT,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                # Assignment locks an approved sheet to one run. It stays
                # approved until PNC confirms settlement; only then is it paid.
                cur.execute("ALTER TABLE timesheets ADD COLUMN IF NOT EXISTS payroll_run_id INTEGER;")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS payroll_runs (
                    id SERIAL PRIMARY KEY,
                    period_start DATE NOT NULL,
                    period_end DATE NOT NULL,
                    status VARCHAR(20) DEFAULT 'open',
                    note TEXT,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS payroll_lines (
                    id SERIAL PRIMARY KEY,
                    run_id INTEGER NOT NULL REFERENCES payroll_runs(id) ON DELETE CASCADE,
                    crew_id INTEGER NOT NULL REFERENCES crew(id),
                    hours NUMERIC(6,2) DEFAULT 0,
                    overtime_hours NUMERIC(6,2) DEFAULT 0,
                    gross_cents INTEGER DEFAULT 0,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (run_id, crew_id)
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS job_photos (
                    id SERIAL PRIMARY KEY,
                    project_id INTEGER REFERENCES projects(id),
                    crew_id INTEGER REFERENCES crew(id),
                    filename VARCHAR(500) NOT NULL,
                    caption VARCHAR(500),
                    is_punchlist BOOLEAN DEFAULT FALSE,
                    uploaded_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("ALTER TABLE job_photos ADD COLUMN IF NOT EXISTS uploaded_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP;")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS job_leads (
                    id SERIAL PRIMARY KEY,
                    permit_number VARCHAR(255),
                    address VARCHAR(255),
                    city VARCHAR(120),
                    state VARCHAR(5),
                    work_type VARCHAR(120),
                    job_description TEXT,
                    contractor_name VARCHAR(255),
                    issue_date VARCHAR(40),
                    estimated_value NUMERIC(14,2),
                    owner_contact VARCHAR(50),
                    status VARCHAR(20) DEFAULT 'new',
                    source VARCHAR(50) DEFAULT 'permits',
                    is_demo BOOLEAN DEFAULT FALSE,
                    found_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                # Must come after the CREATE above: an ALTER on a table that does
                # not exist yet raises and aborts the whole schema init.
                cur.execute("ALTER TABLE job_leads ADD COLUMN IF NOT EXISTS scope_summary TEXT;")
                cur.execute("ALTER TABLE job_leads ADD COLUMN IF NOT EXISTS scope_category VARCHAR(60);")
                cur.execute("ALTER TABLE job_leads ADD COLUMN IF NOT EXISTS scope_confidence VARCHAR(20);")
                cur.execute("ALTER TABLE job_leads ADD COLUMN IF NOT EXISTS scope_researched_at TIMESTAMP WITH TIME ZONE;")
                # Both city feeds publish a residential/commercial signal (Norfolk
                # use_class, Virginia Beach ConstructionType). wants_lead() read it
                # at ingest and then the INSERT dropped it, so it could never be
                # displayed or re-filtered afterwards. Kept now.
                cur.execute("ALTER TABLE job_leads ADD COLUMN IF NOT EXISTS property_type VARCHAR(120);")
                # use_class is the normalized verdict ('residential' /
                # 'commercial' / 'unknown'). Kept separate from property_type,
                # which holds the raw feed value: Virginia Beach packs values
                # like 'Roof and or Siding' and 'Asbestos' into that column, so
                # overloading it destroyed the distinction between source data
                # and our own classification.
                cur.execute("ALTER TABLE job_leads ADD COLUMN IF NOT EXISTS use_class VARCHAR(20);")
                cur.execute("ALTER TABLE job_leads ADD COLUMN IF NOT EXISTS postal_code VARCHAR(10);")
                # Geocoding results. Nullable: the list must stay fully usable when
                # Google Maps is unconfigured.
                cur.execute("ALTER TABLE job_leads ADD COLUMN IF NOT EXISTS lat DOUBLE PRECISION;")
                cur.execute("ALTER TABLE job_leads ADD COLUMN IF NOT EXISTS lng DOUBLE PRECISION;")
                cur.execute("ALTER TABLE job_leads ADD COLUMN IF NOT EXISTS geocode_status VARCHAR(30);")
                cur.execute("ALTER TABLE job_leads ADD COLUMN IF NOT EXISTS geocoded_at TIMESTAMP WITH TIME ZONE;")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS generated_documents (
                    id SERIAL PRIMARY KEY,
                    title VARCHAR(255) NOT NULL,
                    category VARCHAR(50),
                    file_name VARCHAR(500),
                    file_type VARCHAR(20) DEFAULT 'pdf',
                    file_data BYTEA,
                    sent_email VARCHAR(255),
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS worker_quiz_results (
                    id SERIAL PRIMARY KEY,
                    worker_id INTEGER,
                    worker_name VARCHAR(255) NOT NULL,
                    email VARCHAR(255),
                    score INTEGER NOT NULL,
                    total INTEGER NOT NULL,
                    passed BOOLEAN NOT NULL,
                    answers_json TEXT,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("ALTER TABLE worker_quiz_results ADD COLUMN IF NOT EXISTS test_slug VARCHAR(60);")
                cur.execute("ALTER TABLE worker_quiz_results ADD COLUMN IF NOT EXISTS test_title VARCHAR(255);")
                # --- Coupon codes ------------------------------------------------
                cur.execute("""
                CREATE TABLE IF NOT EXISTS coupons (
                    code TEXT PRIMARY KEY,
                    discount_type TEXT NOT NULL,
                    discount_value NUMERIC NOT NULL,
                    min_project_amount NUMERIC DEFAULT 0,
                    max_uses INTEGER DEFAULT 0,
                    uses_count INTEGER DEFAULT 0,
                    active BOOLEAN DEFAULT TRUE,
                    expires_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                );
                """)
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS coupon_code VARCHAR(120);")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS discount_amount NUMERIC(12,2) DEFAULT 0;")
                # --- Bid files (per-bid file cabinet with folder categories) ----
                # Stored on the filesystem under /uploads/bids/{bid_id}/{folder}/.
                # The row is the index; the file is the content. Separated from
                # bid_opportunities.documents on purpose: that table tracks the
                # SOW/quote/contract/p plans package that goes to the GC; this
                # one is the owner's working files (permits, photos, inspection
                # reports, correspondence) that do not belong in the package.
                cur.execute("""
                CREATE TABLE IF NOT EXISTS bid_files (
                    id SERIAL PRIMARY KEY,
                    bid_id INTEGER NOT NULL,
                    filename VARCHAR(500) NOT NULL,
                    original_filename VARCHAR(500) NOT NULL,
                    file_path VARCHAR(1000) NOT NULL,
                    file_size BIGINT NOT NULL DEFAULT 0,
                    mime_type VARCHAR(120),
                    folder VARCHAR(120) NOT NULL DEFAULT 'Other',
                    uploaded_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    uploaded_by VARCHAR(255)
                );
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS idx_bid_files_bid ON bid_files(bid_id, folder);")
            conn.commit()
        print("✅ Schema ready.")
    except Exception as e:
        print(f"⚠️ Database init skipped: {e}")

    # --- Seed the 4 promo coupons (idempotent) -------------------------------
    try:
        with psycopg.connect(db_url) as conn:
            with conn.cursor() as cur:
                coupons = [
                    ("NEWBUILD25", "flat", 250.00, 5000.00, 0, "New-build discount"),
                    ("FALL2026",   "flat", 500.00, 0,     0, "Free permit handling"),
                    ("REFER200",   "flat", 200.00, 0,     0, "Referral discount"),
                    ("BOOK5",      "percent", 5.0, 0,     0, "5% off any project"),
                ]
                for code, dtype, value, min_amt, max_uses, _desc in coupons:
                    cur.execute(
                        "INSERT INTO coupons (code, discount_type, discount_value, min_project_amount, max_uses) "
                        "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (code) DO NOTHING;",
                        (code, dtype, value, min_amt, max_uses),
                    )
            conn.commit()
        print(f"🎟️ coupons seeded ({len(coupons)} codes).")
    except Exception as e:
        print(f"⚠️ coupons seed skipped: {e}")

    try:
        with psycopg.connect(db_url) as conn:
            count = materials_service.refresh_catalog(conn)
            print(f"📦 materials_catalog ready ({count} rows).")
    except Exception as e:
        print(f"⚠️ materials_catalog refresh skipped: {e}")

    # Said at boot, not discovered after a deploy wiped the crew's photos.
    try:
        photo_store.startup_check()
    except Exception as e:
        print(f"⚠️ photo storage check failed: {e}", flush=True)

    # Bid file cabinet lives on the filesystem. Create the root once so the
    # first upload does not have to discover that the directory is missing.
    try:
        _bid_files_root = os.environ.get("BID_FILES_ROOT", "/opt/bizstack/construction/uploads/bids")
        os.makedirs(_bid_files_root, exist_ok=True)
        print(f"📁 bid files root ready: {_bid_files_root}")
    except Exception as e:
        print(f"⚠️ bid files root check failed: {e}", flush=True)

    # Bid board is its own module with its own idempotent DDL, so it is not in
    # the startup block above -- that block is one transaction and an ordering
    # slip there rolls back 52 tables. Rows are entered through /bids, never
    # seeded at boot: live pipeline does not belong in version control.
    try:
        with psycopg.connect(db_url, row_factory=dict_row) as conn:
            # Boot is the one place the DDL must always run. Request handlers call
            # these too and rely on the once-per-process guard, but the guard must
            # never decide that a deploy's new columns were "already handled".
            bid_opportunities.ensure_schema(conn, force=True)
            direct_deposit.ensure_schema(conn)
            letter_batches.ensure_schema(conn)
            login_throttle.ensure_schema(conn)
            portal_service.ensure_schema(conn)
            contract_signing.ensure_schema(conn)
            # Order matters and is not arbitrary: costing extends
            # bid_opportunities with outcome columns and a projects FK, so it
            # runs after. takeoff and supplier_prices are independent of each
            # other and guard their own FKs.
            bid_costing.ensure_accounting_schema(conn, force=True)
            change_orders.ensure_schema(conn)
            takeoff.ensure_schema(conn)
            supplier_prices.ensure_schema(conn)
            # Chart of accounts and journal tables. Its own ensure_schema also
            # seeds the chart, so a new account added to ledger.CHART appears
            # on the next boot without a migration.
            ledger.ensure_schema(conn)
            # Business/SBA referral records behind /finance. Independent of the
            # ledger tables; the commission only reaches the books later, when
            # the owner marks a referral paid.
            funding_referrals.ensure_schema(conn)
            pnc_importer.ensure_schema(conn)
        print("🎯 bid_opportunities ready.")
    except Exception as e:
        print(f"⚠️ bid_opportunities init skipped: {e}")

    # SQLite lead mirror — initialized here so the admin page and alert path
    # can always write, even if Postgres is unreachable.
    try:
        leads_db.ensure_schema()
        print(f"📋 SQLite lead mirror ready ({leads_db.DB_PATH})")
    except Exception as e:
        print(f"⚠️ SQLite lead mirror init failed: {e}")

    # Owner's personal client-portal account — same email + password as the
    # admin login, so the owner can preview what homeowners see without
    # juggling separate credentials. Only created on first boot: once the
    # owner changes their password, re-creating the account must not clobber
    # the new one with the default from the environment.
    try:
        with psycopg.connect(db_url, row_factory=dict_row) as conn:
            portal_service.ensure_schema(conn)
            admin_email = (os.getenv("ADMIN_EMAIL") or "hello@bizstackperks.com").strip()
            existing_owner = portal_service.client_by_email(conn, admin_email)
            if not existing_owner:
                admin_pw = os.getenv("ADMIN_PASSWORD", "password123")
                portal_service.create_client(conn, admin_email, "Owner", admin_pw)
                print(f"👤 Client portal account created for {admin_email}")
            else:
                print(f"👤 Client portal account already exists for {admin_email}")
    except Exception as e:
        print(f"⚠️ Client portal owner account setup skipped: {e}")

    # Lead pipeline orchestrator: auto-enrich → contact → quote flow. Quote
    # tables must exist before the leads board reads them for deposit amounts;
    # creating them only from a quote route left every existing board broken on
    # a database where no quote had yet been entered.
    try:
        with psycopg.connect(db_url) as conn:
            lead_pipeline.ensure_schema(conn)
            quoting.ensure_schema(conn)
        print("🔄 Lead pipeline orchestrator ready.")
    except Exception as e:
        print(f"⚠️ Lead pipeline init skipped: {e}")

    if not settings_status.flag_on("DISABLE_LOAN_OUTREACH"):
        _outreach_tasks = start_outreach_tasks()
        try:
            app.state.outreach_tasks = _outreach_tasks
        except AttributeError:
            pass

    if not settings_status.flag_on("DISABLE_PERMIT_IMPORT"):
        try:
            _start_permit_importer()
        except Exception as exc:
            print(f"[permit-scan] could not start importer: {exc}", flush=True)

    if not settings_status.flag_on("DISABLE_LEAD_SCAN"):
        try:
            _start_lead_source_scheduler()
        except Exception as exc:
            print(f"[lead-source] could not start scheduler: {exc}", flush=True)

    # The Vapi assistant lives in the Vapi dashboard, and its custom-LLM URL is
    # whatever domain the app had when the assistant was created. If that URL
    # errors, Vapi still speaks the assistant's firstMessage and then goes
    # silent for the rest of the call -- the phone bot "answers" and then never
    # replies again. Repoint it at this app on every boot so a domain move
    # can't silently kill the voice line.
    def _sync_vapi_assistant():
        try:
            vapi.sync_assistant()
        except Exception as exc:
            print(f"[vapi] assistant url sync failed: {exc}", flush=True)

    if not settings_status.flag_on("DISABLE_VAPI_SYNC"):
        threading.Thread(target=_sync_vapi_assistant, daemon=True).start()

    # Transport watchdog: SMS/voice failures must be loud, not silent.
    if not settings_status.flag_on("DISABLE_TRANSPORT_HEALTH"):
        threading.Thread(target=_transport_health_loop, daemon=True).start()

    # Notification health check: log transport status once daily and retry failed emails.
    def _notification_health_loop():
        """Run the health check once at boot, then once every 24 hours."""
        import time as _time
        _notification_health_check()  # run once at boot
        while True:
            _time.sleep(86400)  # 24 hours
            try:
                _notification_health_check()
            except Exception as exc:
                print(f"[transport-health] daily check failed: {exc}", flush=True)

    threading.Thread(target=_notification_health_loop, daemon=True).start()

    # Copilot conversation memory + the one-year task list. Self-initializing, so
    # this is safe on every boot and on redeploys against an existing database.
    try:
        with psycopg.connect(db_url) as conn:
            copilot_memory._ensure_schema(conn)
            copilot_tasks._ensure_schema(conn)
            swept_msgs = copilot_memory.purge_expired(conn)
            swept_tasks = copilot_tasks.purge_expired(conn)
        print(
            f"🧠 Copilot memory ready (swept {swept_msgs} expired messages, "
            f"{swept_tasks} expired tasks)",
            flush=True,
        )
    except Exception as exc:
        print(f"⚠️ copilot memory init skipped: {exc}", flush=True)

    # Lead pipeline (vendored at bizstack_leads/). Adds the
    # queue-state columns and tags every lead that predates them, so the work
    # queue ("what do I do next?") is a single indexed query. Idempotent: after
    # the first boot the backfill has nothing to do. Imported here rather than at
    # module scope so a problem degrades to a warning, not a boot crash --
    # the same pattern as every other optional subsystem above.
    try:
        from bizstack_leads import schema as leads_schema, store as leads_store
        with psycopg.connect(db_url, row_factory=dict_row) as conn:
            leads_schema.ensure_schema(conn)
            tagged = leads_store.backfill(conn, "construction")
        print(f"🧭 Lead pipeline ready ({tagged} lead(s) tagged).", flush=True)
    except Exception as exc:
        print(f"⚠️ lead pipeline init skipped: {exc}", flush=True)

    # Team messages (owner <-> crew). Nothing in the startup DDL ever created
    # this table -- production has it only because it was forked from the
    # shared database, with company DEFAULT 'broom'. A fresh database 500'd
    # on the crew chat without this.
    try:
        with psycopg.connect(db_url, row_factory=dict_row) as conn:
            team_messages.ensure_schema(conn)
        print("💬 Team messages ready.", flush=True)
    except Exception as exc:
        print(f"⚠️ team messages init skipped: {exc}", flush=True)

    try:
        with psycopg.connect(db_url, row_factory=dict_row) as conn:
            zoho_sync.ensure_schema(conn)
            followups.ensure_schema(conn)
    except Exception as exc:
        print(f"⚠️ zoho/followups schema init skipped: {exc}", flush=True)

    # Inbound-lead follow-ups (day 1/3/7 with a booking link). Review mode
    # (LEAD_AUTO_SEND unset) and DISABLE_FOLLOWUPS both stop it.
    try:
        followups.start(_run_followups)
    except Exception as exc:
        print(f"[followups] could not start: {exc}", flush=True)

    # Scheduled AI calls. A time written to Postgres so a redeploy delays a
    # call by one tick instead of cancelling it.
    try:
        import scheduled_calls

        def _run_scheduled_calls():
            with psycopg.connect(db_url, row_factory=dict_row) as c:
                return scheduled_calls.run_due(c)

        with psycopg.connect(db_url, row_factory=dict_row) as conn:
            scheduled_calls.ensure_schema(conn)

        def _scheduled_loop():
            time.sleep(90)
            while True:
                try:
                    res = _run_scheduled_calls()
                    if res.get("due"):
                        print(f"[scheduled-call] {res}", flush=True)
                except Exception as exc:  # noqa: BLE001
                    print(f"[scheduled-call] pass failed: {exc}", flush=True)
                time.sleep(300)

        threading.Thread(target=_scheduled_loop, daemon=True, name="scheduled-calls").start()
        print("📞 Scheduled calls ready.", flush=True)
    except Exception as exc:
        print(f"[scheduled-call] could not start: {exc}", flush=True)

    # Review requests: completed customers get asked once, and never twice.
    # The table is created here, not assumed to exist: `run_once` reads it, and
    # the old function-local import left the global name undefined, so every
    # pass failed with "name 'review_requests' is not defined".
    try:
        with psycopg.connect(db_url, row_factory=dict_row) as _review_conn:
            review_requests.ensure_schema(_review_conn)

        def _review_loop():
            time.sleep(300)
            while True:
                try:
                    res = _run_review_requests()
                    if res.get("due"):
                        print(f"[reviews] {res}", flush=True)
                except Exception as exc:  # noqa: BLE001
                    print(f"[reviews] pass failed: {exc}", flush=True)
                time.sleep(6 * 3600)

        threading.Thread(target=_review_loop, daemon=True, name="review-requests").start()
        print("⭐ Review requests ready.", flush=True)
    except Exception as exc:
        print(f"[reviews] could not start: {exc}", flush=True)

    # BuildingConnected -> bid board, every few hours, once the owner has
    # signed in to Autodesk. Invitations should land on the board by
    # themselves; the Today screen shows what is due.
    try:
        import bid_sync
        bid_sync.start(_owner_email)
    except Exception as exc:
        print(f"[bid-sync] could not start: {exc}", flush=True)

    # Daily lead-enrichment autopilot: free parcel lookup -> Skip Sherpa (one
    # capped credit) -> conservative write-back -> staged first-touch draft.
    # Research and staging only; nothing sends. Started here, after the DDL
    # block has committed (it needs app_settings), individually guarded like
    # every other background thread.
    try:
        import lead_enrich_loop
        lead_enrich_loop.start()
    except Exception as exc:
        print(f"[lead-enrich] could not start autopilot: {exc}", flush=True)

    # Bid autopilot: every hour, fill in name/email/phone for any active
    # owner-entered bid that is missing one, and build the SOW/itemized/contract
    # set for any bid that has cost lines but no documents. The owner should
    # never have to ask for these. DISABLE_BID_AUTOPILOT=1 turns it off.
    try:
        import bid_autopilot
        bid_autopilot.start()
    except Exception as exc:
        print(f"[bid-autopilot] could not start: {exc}", flush=True)

    # Bid housekeeping: archive unbid work whose date has passed and record one
    # reminder per aging submitted bid. BID_EXPIRY_AUTO gates the writes so a
    # deploy cannot rewrite the board before the owner has approved it.
    try:
        bid_housekeeping.start()
    except Exception as exc:
        print(f"[bid-housekeeping] could not start: {exc}", flush=True)

    try:
        yield
    finally:
        # Drain the pool on shutdown so redeploys don't leave sockets in
        # TIME_WAIT against Postgres.
        close_db_pool()


_docs_enabled = (os.getenv("ENABLE_API_DOCS", "") or "").strip().lower() in (
    "1", "true", "yes", "on")
app = FastAPI(
    title=brand.name(), lifespan=lifecycle,
    docs_url="/docs" if _docs_enabled else None,
    redoc_url=None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)


@app.exception_handler(404)
async def branded_not_found(request: Request, exc):
    """A lost visitor gets the site's navigation, not a bare JSON line.

    API/static/webhook paths keep the machine-readable 404 so integrations do
    not receive HTML.
    """
    if request.url.path.startswith(
            ("/api/", "/static/", "/media/", "/uploads/", "/oauth/", "/webhooks/")):
        return JSONResponse(
            {"detail": getattr(exc, "detail", "Not Found")}, status_code=404)
    return templates.TemplateResponse(
        request=request, name="404.html", context={}, status_code=404)


# You cannot attach a debugger to a wedged container from here, and a hung event
# loop looks identical to a dead process from outside (2026-11-15: the site was
# "down" while uvicorn was alive and listening). SIGUSR1 now dumps every thread's
# stack to the container log:
#     docker compose exec construction kill -USR1 7 && docker compose logs -n 200 construction
try:
    import faulthandler as _faulthandler
    import signal as _signal

    _faulthandler.register(_signal.SIGUSR1, all_threads=True)
except Exception:  # pragma: no cover - diagnostic only
    pass


@app.exception_handler(Exception)
async def api_exception_handler(request: Request, exc: Exception):
    """Keep unexpected API failures JSON-shaped and correlate them with logs."""
    request_id = uuid.uuid4().hex[:12]
    logger.exception(
        "Unhandled request failure request_id=%s method=%s path=%s",
        request_id, request.method, request.url.path,
    )
    if request.url.path.startswith("/api/"):
        return JSONResponse(
            status_code=500,
            content={
                "ok": False,
                "error": "internal_server_error",
                "detail": "The request failed unexpectedly. Share this reference with support.",
                "request_id": request_id,
            },
        )
    return HTMLResponse(content="Internal server error", status_code=500)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Clickjacking and sniffing protection on every response.

    /embed/* is the one surface built to be framed by other sites (the
    copy-paste iframe from /embed/snippet), so it is left frameable. Everything
    else -- including the owner dashboard and the Stripe return pages -- is
    restricted to same-origin frames. A full CSP is deliberately not set here:
    the pages carry inline scripts and GA, and a blocking policy would need a
    nonce pipeline to be safe.
    """
    response = await call_next(request)
    path = request.url.path
    if not path.startswith("/embed/"):
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'self'")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if path.startswith("/api/payroll/run/") or path.startswith("/api/crew/app/bank"):
        response.headers["Cache-Control"] = "no-store"
    if path.startswith("/portal"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Vary"] = "Cookie"
    return response


os.makedirs("static", exist_ok=True)
os.makedirs("uploads", exist_ok=True)
app.mount("/static", StaticFiles(directory="static"), name="static")
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")
# Files already on local disk stay reachable at /uploads/. New uploads go
# through /media/ and survive a redeploy.


@app.get("/media/{key:path}")
async def media_fetch(key: str):
    """Serve an uploaded photo from whichever backend holds it.

    Keys rather than URLs are what records store, so this stays valid across a
    backend change and across the deploys that used to delete local files.
    """
    try:
        body, content_type = photo_store.read(key)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Not found")
    return Response(content=body, media_type=content_type,
                    headers={"Cache-Control": "public, max-age=31536000, immutable"})


@app.get("/api/storage/status")
async def storage_status(request: Request):
    """Whether photos survive a deploy, and what is missing if they do not."""
    require_admin(request)
    return JSONResponse(content=photo_store.status())


WORKER_COOKIE = "worker_session"


# --- DB + auth plumbing -----------------------------------------------------
# Connection pool.
#
# get_db() used to call psycopg.connect() per request, so every page cost a
# full TCP + TLS + auth handshake against Postgres before any SQL ran. It also
# meant a fresh backend process per concurrent request instead of a reused
# session. A pool keeps warm, already-authenticated connections and hands them
# back; psycopg resets the session (rollback, no open txn) on release.
#
# Sized small on purpose: the app is single-process (Procfile runs one uvicorn
# worker), so max_size is a ceiling on concurrency, not a throughput target.
# POOL_MAX_SIZE is the one knob if request concurrency ever goes up.
_pool = None
_pool_warned = False


def _pool_max_size() -> int:
    try:
        return max(1, int(os.getenv("DB_POOL_MAX_SIZE", "10")))
    except (TypeError, ValueError):
        return 10


def _db_pool():
    """Lazily build the pool. Returns None when pooling is unavailable."""
    global _pool, _pool_warned
    if _pool is not None:
        return _pool
    if ConnectionPool is None:
        if not _pool_warned:
            logger.warning("psycopg_pool not installed - falling back to per-request connections")
            _pool_warned = True
        return None
    try:
        _pool = ConnectionPool(
            conninfo=db_url,
            min_size=1,
            max_size=_pool_max_size(),
            timeout=float(os.getenv("DB_POOL_TIMEOUT", "10")),
            kwargs={"row_factory": dict_row},
            open=False,  # opened in lifespan, so a bad DSN can't kill import
        )
        _pool.open()
        _pool.wait(timeout=15)
        logger.info("db pool ready min=1 max=%s", _pool_max_size())
    except Exception as exc:
        if not _pool_warned:
            logger.warning("db pool unavailable (%s) - using per-request connections", exc)
            _pool_warned = True
        _pool = None
    return _pool


def close_db_pool():
    global _pool
    if _pool is not None:
        try:
            _pool.close()
        except Exception:
            pass
        _pool = None


def get_db():
    pool = _db_pool()
    if pool is not None:
        # getconn blocks up to DB_POOL_TIMEOUT, then raises PoolTimeout. Fall
        # back to a direct connection so a saturated pool degrades into slowness
        # instead of a 500.
        try:
            conn = pool.getconn()
        except Exception as exc:
            logger.warning("pool exhausted, opening a direct connection: %s", exc)
        else:
            try:
                yield conn
            finally:
                # Hand the session back rather than closing it. psycopg rolls
                # back any transaction the route left open, so a failed request
                # cannot poison the next one that gets this connection.
                pool.putconn(conn)
            return
    conn = psycopg.connect(db_url, row_factory=dict_row)
    try:
        yield conn
    finally:
        conn.close()


def current_actor(request: Request):
    """Return {role, id, email, name} for a signed-in session, or None."""
    return auth_service.actor_from_token(request.cookies.get(auth_service.SESSION_COOKIE))


def require_auth(request: Request):
    actor = current_actor(request)
    is_admin = bool(actor and actor.get("role") == "admin")
    return is_admin, (actor.get("email") if actor else request.cookies.get("user_email"))


def require_admin(request: Request) -> None:
    if not require_auth(request)[0]:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Admin login required")


def _verify_inbound_webhook(request: Request) -> None:
    """If INBOUND_WEBHOOK_SECRET is set, every inbound carrier webhook
    (/comms/sms-webhook, /comms/voice-webhook, /comms/outbound-voice-webhook)
    must carry that secret in X-Inbound-Secret. Without the env var the check
    is a no-op (back-compat while the secret is being rolled out). Use this to
    stop anyone on the internet from minting fake inbound SMS/voice that the
    bot replies to at our expense."""
    secret = os.getenv("INBOUND_WEBHOOK_SECRET", "").strip()
    if not secret:
        return
    provided = (request.headers.get("X-Inbound-Secret") or "").strip()
    # SignalWire's LaML webhook configuration has no custom-header field, so
    # the same secret can be carried in the URL (SmsUrl/voice_url ?secret=...).
    # Header first keeps existing callers working.
    if not provided:
        provided = (request.query_params.get("secret") or "").strip()
    if not hmac.compare_digest(provided, secret):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Inbound webhook secret missing or invalid")


# --- Auth0 login bridge ------------------------------------------------------
# Auth0 proves who someone is; it does not know who your crew are. This
# answers that on every login so an Action can either attach a role claim or
# deny the login outright.
#
# PATH CHANGED 2026-11-08 (was POST /api/auth/login). That path is the owner
# sign-in form in templates/construction/login.html, and because Starlette
# matches the first registered route, this bridge shadowed it: every real
# login attempt hit this handler, found no Auth0 header, and returned 401.
# Password login was dead from 2026-10-15 (a7261a5) until this fix. Any Auth0
# Action in the tenant must point at /api/auth/auth0/check, NOT /api/auth/login.

@app.post("/api/auth/auth0/check")
async def auth_login_check(request: Request, db=Depends(get_db)):
    """Called by an Auth0 Action during login. Answers: allowed, and what role.

    Returns 200 with {"allowed": false} for someone who is not on the list --
    not an error status. A 403 here would make the Action's job ambiguous:
    a rejected login and a broken endpoint look identical.
    """
    # A missing secret means an unconfigured deploy, and it must fail closed.
    if not auth0_service.authorized(request.headers.get(auth0_service.HEADER)):
        raise HTTPException(status_code=401, detail="Bad or missing credentials")
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    try:
        auth0_service.ensure_schema(db)
        verdict = auth0_service.decide(
            db,
            email=str(payload.get("email") or ""),
            name=str(payload.get("name") or "")[:255],
            auth0_sub=str(payload.get("sub") or "")[:120],
            user_agent=request.headers.get("user-agent", ""),
            ip=(request.client.host if request.client else "") or "",
        )
    except Exception as e:
        # Fail closed, and say why. Never let a database hiccup decide who
        # is allowed into the books.
        logger.warning("auth login check failed: %s", e)
        return JSONResponse({"allowed": False, "role": None, "reason": "lookup failed"})
    return JSONResponse(verdict)


@app.get("/api/auth/status")
async def auth_status(request: Request, db=Depends(get_db)):
    """Recent sign-ins. Admin only -- the log shows who has been in."""
    require_admin(request)
    try:
        auth0_service.ensure_schema(db)
        return JSONResponse({
            "ok": True,
            "configured": auth0_service.configured(),
            "owner_emails": len(auth0_service.allowlist()["owners"]),
            "recent": auth0_service.recent(db, 40),
            "denied": auth0_service.denied_recent(db, 20),
        })
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)})


def require_role(request: Request, *roles: str) -> str:
    """Gate a page on an Auth0 role claim.

    Separate from require_admin on purpose: require_admin governs the
    existing PIN/email login and its behaviour must not change. This reads
    auth0_role off the SAME session token, so it works with whichever login
    produced it, and is inert -- denying everything -- until Auth0 is wired.

    Uses auth_service.SESSION_COOKIE rather than a cookie name invented
    here: the admin session is set under that key at login, so anything else
    reads a cookie that is never written and denies everyone.
    """
    actor = current_actor(request)
    got = ((actor or {}).get("auth0_role") or "").strip().lower()
    if not got or got not in [r.lower() for r in roles]:
        raise HTTPException(status_code=403,
                            detail="Your account does not have access here.")
    return got


# --- Auth0 sign-in -----------------------------------------------------------
# Auth0 proves identity; this mints the SAME session cookie the PIN/email
# login issues, so require_admin and every gated page behave identically.
# Nothing downstream knows Auth0 exists.

@app.get("/api/auth/login/start")
async def auth0_login_start(request: Request):
    """Begin Auth0 sign-in. Sets PKCE + state + nonce cookies, redirects out."""
    if not auth0_login.configured():
        return RedirectResponse(
            url="/login?error=" + urllib.parse.quote(
                "Auth0 is not configured: " + ", ".join(auth0_login.missing())),
            status_code=status.HTTP_303_SEE_OTHER)
    base = str(request.base_url).rstrip("/")
    redirect_uri = os.getenv("AUTH0_CALLBACK_URL") or f"{base}/api/auth/callback"
    verifier = auth0_login.new_verifier()
    nonce = auth0_login.new_nonce()
    state = auth0_login.new_verifier()
    try:
        url = auth0_login.authorize_url(verifier, nonce, state, redirect_uri)
    except auth0_login.Auth0Error as e:
        return RedirectResponse(url="/login?error=" + urllib.parse.quote(str(e)[:180]),
                                status_code=status.HTTP_303_SEE_OTHER)
    resp = RedirectResponse(url=url, status_code=status.HTTP_303_SEE_OTHER)
    for name, value in ((auth0_login.STATE_COOKIE, state),
                        (auth0_login.VERIFIER_COOKIE, verifier),
                        (auth0_login.NONCE_COOKIE, nonce)):
        resp.set_cookie(name, value, max_age=auth0_login.COOKIE_TTL,
                        httponly=True, samesite="lax", secure=True, path="/")
    return resp


@app.get("/api/auth/callback")
async def auth0_callback(request: Request, code: str = "", state: str = "",
                         error: str = "", error_description: str = "",
                         db=Depends(get_db)):
    """Receive Auth0's reply, verify it, and sign the person in.

    No admin gate: this is the far side of a redirect, and a login wall here
    would break the flow. Every failure mode is a redirect with a readable
    reason instead of a stack trace.
    """
    got_state = request.cookies.get(auth0_login.STATE_COOKIE, "")
    verifier = request.cookies.get(auth0_login.VERIFIER_COOKIE, "")
    nonce = request.cookies.get(auth0_login.NONCE_COOKIE, "")

    def bail(msg: str):
        r = RedirectResponse(url="/login?error=" + urllib.parse.quote(msg[:180]),
                             status_code=status.HTTP_303_SEE_OTHER)
        auth0_login.clear_cookies(r)
        return r

    if error:
        return bail(error_description or f"Auth0 refused: {error}")
    if not code:
        return bail("No authorization code came back from Auth0.")
    # State is the CSRF check for the redirect. Constant-time, and a missing
    # value on either side is a refusal rather than a pass.
    import hmac as _hmac
    if not got_state or not state or not _hmac.compare_digest(got_state, state):
        return bail("That sign-in did not start here, so it was discarded.")
    if not verifier or not nonce:
        return bail("The sign-in session expired. Try again.")

    base = str(request.base_url).rstrip("/")
    redirect_uri = os.getenv("AUTH0_CALLBACK_URL") or f"{base}/api/auth/callback"
    try:
        auth0_service.ensure_schema(db)
        actor = auth0_login.complete_login(code, verifier, nonce, redirect_uri, db)
    except auth0_login.Auth0Error as e:
        logger.info("auth0 login refused: %s", e)
        return bail(str(e))
    except Exception as e:
        # Fail closed. A stack trace on a login page is both ugly and a leak.
        logger.warning("auth0 login failed: %s", e)
        return bail("Sign-in could not be completed.")

    if actor.get("claim_mismatch"):
        # Not fatal -- the allowlist already decided -- but worth a trail.
        logger.warning("auth0: role claim %s disagreed with the allowlist for %s",
                       actor.get("claim_roles"), actor.get("email"))
    resp = _finish_login(actor, request)
    auth0_login.clear_cookies(resp)
    return resp


# --- Worker (crew) auth -----------------------------------------------------
def current_worker(request: Request):
    """Return worker session actor for the crew portal, or None."""
    token = request.cookies.get(WORKER_COOKIE)
    actor = auth_service.actor_from_token(token) if token else None
    if not actor or actor.get("role") != "worker":
        return None
    return actor


def require_worker(request: Request, db=None) -> dict:
    worker = current_worker(request)
    if not worker:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Worker login required")
    # A fired/inactive worker must lose access immediately, not ride out the
    # remaining 72h of their session token. Re-check is_active from the DB
    # whenever a connection is available so every route that uses this
    # dependency inherits the check.
    if db is not None:
        try:
            with db.cursor() as cur:
                cur.execute("SELECT is_active FROM crew WHERE id = %s;", (worker.get("id"),))
                row = cur.fetchone()
            if not row or not row.get("is_active"):
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Worker account is inactive")
        except HTTPException:
            raise
        except Exception:
            # A DB blip must not knock out a working session — fall through and
            # let the route's own queries surface a real error if the row is gone.
            pass
    return worker


def _hash_pin(pin: str) -> str:
    secret = (auth_service._secret()).decode() if hasattr(auth_service, "_secret") else "dev"
    return hashlib.sha256((str(pin) + "|" + secret).encode()).hexdigest()


def _verify_pin(pin: str, pin_hash: str) -> bool:
    if not pin_hash:
        return False
    candidate = _hash_pin(pin)
    return hmac.compare_digest(candidate, pin_hash or "")


def _worker_login_response(worker: dict) -> RedirectResponse:
    resp = RedirectResponse(url="/crew", status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie(
        key=WORKER_COOKIE,
        value=auth_service.issue_session("worker", worker.get("id"), worker.get("email") or "", worker.get("name") or ""),
        httponly=True, samesite="lax", secure=_secure_cookies(),
        max_age=auth_service.SESSION_TTL_SECONDS,
    )
    return resp


def _format_currency(cents) -> str:
    try:
        return f"${float(cents or 0) / 100:,.0f}"
    except (TypeError, ValueError):
        return "—"


def purge_pdl_negative_cache(cur) -> int:
    """Delete PDL rows cached as 'no contact found'. Returns the count.

    Needed because the cache deliberately stores misses so a dead address is not
    re-billed, and it cannot tell a real miss from one recorded while the API key
    was rejected. Until this runs, every address that was looked up with a bad key
    keeps answering 'no contact' from cache even after the key is repaired.

    Only negative rows are touched -- real hits are worth keeping.
    """
    cur.execute("DELETE FROM pdl_contact_cache WHERE found = FALSE;")
    return cur.rowcount


def _map_embed(address: str | None) -> str:
    """Iframe map for a job address.

    Was a Google embed, which required a billing-enabled Cloud project. OpenStreet
    Map's export/embed is keyless and drop-in; Apple Maps publishes no iframe
    endpoint at all, so it cannot serve this role.
    """
    import open_geo
    return open_geo.embed_url_for_address(address or "")


def _map_directions(address: str | None) -> str:
    """'Map ->' link for a job address. Apple Maps takes the address directly."""
    import open_geo
    return open_geo.directions_url_for_address("", address or "")


def _template_actor(request: Request):
    return current_actor(request)


def _template_features(request: Request):
    return {}


def _asset_version() -> str:
    """Cache-buster for the built stylesheet: mtime of the file at boot.

    Browsers cache /static aggressively, so a rebuilt tailwind.css would
    otherwise sit behind a stale copy until the user hard-refreshed. Computed
    once; the file only changes with a deploy, which restarts the process.
    """
    try:
        return str(int(os.path.getmtime(os.path.join("static", "css", "tailwind.css"))))
    except OSError:
        return "0"


ASSET_VERSION = _asset_version()

templates.env.globals["current_actor"] = _template_actor
templates.env.globals["current_features"] = _template_features
templates.env.globals["site_theme_state"] = lambda: site_theme.state()
templates.env.globals["company"] = company
templates.env.globals["asset_version"] = ASSET_VERSION
templates.env.globals["map_embed"] = _map_embed
templates.env.globals["map_directions"] = _map_directions
templates.env.globals["zoho_salesiq_widget"] = lambda: os.getenv("ZOHO_SALESIQ_WIDGET_CODE", "")
templates.env.globals["env"] = lambda name, default="": (os.getenv(name) or default).strip()


def _owner_email() -> str:
    """The APS token is stored per signed-in owner.

    Single-owner app today, so this resolves to the admin account rather than
    threading an actor through every APS call. When a second admin connects
    their own Autodesk, this becomes current_actor(request)["email"] and the
    token table's UNIQUE(user_email) already carries it.
    """
    return os.getenv("ADMIN_EMAIL", "hello@bizstackperks.com")


def admin_email() -> str:
    """The primary owner address. For membership, use ``admin_emails()``."""
    return os.getenv("ADMIN_EMAIL", "hello@bizstackperks.com")


def admin_emails() -> set:
    """Every address that should land on the admin side of a sign-in.

    ADMIN_EMAIL holds one address, and an owner signs in with more than one
    over time: a personal Gmail and a Workspace mailbox on the same domain.
    With a single-address check the second one is silently downgraded to an
    ordinary user, which is how an owner gets locked out of their own
    dashboard with no error anywhere.

    Reads ADMIN_EMAIL plus the comma-separated ADMIN_EMAILS, so existing
    single-address deployments are unchanged. Mirrors
    auth0_service.allowlist()["owners"].
    """
    out = set()
    for chunk in (os.getenv("ADMIN_EMAILS", "") or "").split(","):
        if chunk.strip():
            out.add(chunk.strip().lower())
    primary = (os.getenv("ADMIN_EMAIL", "") or "").strip()
    if primary:
        out.add(primary.lower())
    return out


def is_admin_email(email: str) -> bool:
    return bool(email) and email.strip().lower() in admin_emails()


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for") or ""
    ip = fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "")
    return ip[:64]


def _secure_cookies() -> bool:
    return os.getenv("COOKIE_SECURE", "false").lower() == "true"


def _login_redirect(role: str) -> str:
    return {"admin": "/pipeline", "customer": "/account"}.get(role or "", "/")


def _site_base(request: Request) -> str:
    return f"https://{company()['domain']}".rstrip("/") or str(request.base_url).rstrip("/")


# --- Settings helpers -------------------------------------------------------
def _get_setting(db, key, default=""):
    with db.cursor() as cur:
        cur.execute("SELECT value FROM app_settings WHERE key = %s;", (key,))
        row = cur.fetchone()
    return row["value"] if row else default


def _set_setting(db, key, value):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO app_settings (key, value, updated_at) VALUES (%s, %s, NOW()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW();",
            (key, value),
        )
        db.commit()


def _setting_getter(db):
    """`get(key)` for modules that accept settings instead of an env var."""
    return lambda key: _get_setting(db, key)


# --- Crew feature toggles (namespaced per-role) ------------------------------
CREW_PERMS_KEY = "perms_crew"


def _crew_features(db) -> dict:
    feats = auth_service.features_for("worker", _get_setting(db, CREW_PERMS_KEY, ""))
    # Realtime in-app messaging with the office is always available.
    feats["messages"] = True
    return feats


def _require_crew_feature(db, feature: str):
    if not bool(_crew_features(db).get(feature)):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This tool is turned off for your account")


def _otp_enabled(db) -> bool:
    env = os.getenv("OTP_ENABLED", "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True
    return _get_setting(db, "otp_enabled", "true").strip().lower() not in ("0", "false", "no", "off")


def _resolve_credentials(db, identifier: str, secret: str):
    ident = (identifier or "").strip()
    secret = (secret or "").strip()
    admin_email = os.getenv("ADMIN_EMAIL", "hello@bizstackperks.com")
    admin_password = os.getenv("ADMIN_PASSWORD", "password123")
    if is_admin_email(ident) and secret == admin_password:
        return {
            "role": "admin", "id": 0,
            "email": (os.getenv("ADMIN_OTP_EMAIL") or admin_email),
            "name": os.getenv("ADMIN_NAME", "Owner"),
        }
    return None


def _store_otp(db, role: str, actor_id, email: str, code: str):
    with db.cursor() as cur:
        cur.execute(
            "UPDATE login_otps SET consumed = TRUE WHERE role = %s AND actor_id IS NOT DISTINCT FROM %s AND consumed = FALSE;",
            (role, actor_id),
        )
        cur.execute(
            "INSERT INTO login_otps (role, actor_id, email, code_hash, expires_at) VALUES (%s, %s, %s, %s, NOW() + INTERVAL '10 minutes');",
            (role, actor_id, email, auth_service.hash_otp(code)),
        )
        db.commit()


def _smtp_cfg() -> dict:
    return {
        "host": os.getenv("SMTP_HOST", ""),
        "port": int(os.getenv("SMTP_PORT", "587") or 587),
        "user": os.getenv("SMTP_USER", ""),
        "pass": os.getenv("SMTP_PASS", ""),
        "from": os.getenv("SMTP_FROM", "hello@bizstackperks.com"),
        "name": os.getenv("SMTP_NAME", company()["name"]),
        "tls": os.getenv("SMTP_TLS", "true").lower(),
    }


async def _deliver_otp(email: str, code: str, actor: dict):
    cfg = _smtp_cfg()
    if not cfg["from"]:
        # No code is ever sent silently. If the transport is down the owner has
        # to be able to find the code, so it goes to the server log as well.
        print(f"[OTP] Email not configured — code for {email}: {code}", flush=True)
        return False, "Email delivery is not configured yet."
    body = (
        f"Hi {actor.get('name') or 'there'},\n\n"
        f"Your {cfg['name']} verification code is:\n\n    {code}\n\n"
        f"It expires in 10 minutes. If you didn't try to sign in, you can ignore this email.\n\n"
        f"— {cfg['name']}"
    )
    try:
        import documents_service

        # send_email reports delivery. It used to be called for its side effect
        # only, so a blocked mailbox returned False, nothing was sent, and the
        # login page still said "we sent a code" -- the user then sat staring at
        # an empty inbox with no way to tell what happened.
        delivered = await documents_service.send_email(
            {"SMTP_FROM": cfg["from"], "SMTP_NAME": cfg["name"]},
            email,
            f"Your {cfg['name']} login code",
            body,
        )
        if not delivered:
            print(f"[OTP] DELIVERY FAILED for {email} — code={code}", flush=True)
            return False, ("We could not send the code (email delivery is failing). "
                           "The code was written to the server log.")
        return True, ""
    except Exception as e:
        print(f"[OTP] DELIVERY ERROR for {email} — code={code} — {e}", flush=True)
        return False, f"Could not send email: {e}"


def _finish_login(actor: dict, request: Request | None = None) -> RedirectResponse:
    token = auth_service.issue_session(actor["role"], actor.get("id"), actor.get("email"), actor.get("name"))
    resp = RedirectResponse(url=_login_redirect(actor["role"]), status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie(key=auth_service.SESSION_COOKIE, value=token, httponly=True, samesite="lax", secure=_secure_cookies())
    resp.set_cookie(key="user_email", value=actor.get("email") or "", httponly=True, samesite="lax")
    resp.set_cookie(key="user_name", value=actor.get("name") or "", httponly=True, samesite="lax")
    resp.delete_cookie(auth_service.OTP_COOKIE)
    return resp


def _mask_email(email: str) -> str:
    if not email or "@" not in email:
        return email or ""
    name, domain = email.split("@", 1)
    shown = (name[:1] + "*") if len(name) <= 2 else (name[0] + "*" * (len(name) - 2) + name[-1])
    return f"{shown}@{domain}"


def _otp_reveal_enabled() -> bool:
    """Temporary escape hatch for a dead mail transport.

    Off unless OTP_REVEAL_ON_DELIVERY_FAILURE is set. When the code cannot be
    delivered AND this is on, the verify page shows the code to the browser that
    just passed the password check, instead of locking the owner out of their own
    business. That gives up the second factor, so it is a switch to turn off --
    not a default.
    """
    return (os.getenv("OTP_REVEAL_ON_DELIVERY_FAILURE", "") or "").strip().lower() in (
        "1", "true", "yes", "on")


def _otp_step_response(role, actor_id, email, name, code, delivered, err, resend=False):
    """Send the browser to the verify page, telling the truth about delivery.

    Delivery failure used to bounce back to /login with the pending cookie never
    set, which is a dead end: the code may still be the only thing standing
    between the owner and their own data. The pending cookie is always issued;
    the page then either says "code sent" or says delivery failed.
    """
    qs = []
    if resend:
        qs.append("resent=1")
    if not delivered:
        qs.append("delivery=failed")
    url = "/login/otp" + ("?" + "&".join(qs) if qs else "")
    resp = RedirectResponse(url=url, status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie(
        key=auth_service.OTP_COOKIE,
        value=auth_service.issue_pending(role, actor_id, email, name),
        httponly=True, samesite="lax", secure=_secure_cookies(),
        max_age=auth_service.OTP_TTL_SECONDS,
    )
    if not delivered and _otp_reveal_enabled():
        resp.set_cookie(key="otp_reveal", value=code, httponly=True, samesite="lax",
                        secure=_secure_cookies(), max_age=600)
    return resp


# --- AI tool handlers -------------------------------------------------------
def lead_deposit_cents(db, lead: dict) -> int:
    """Deposit for a lead: 30% of the quoted job price, never a flat default.

    Order: an explicit deposit_cents on the lead (already 30% when it came from
    a quote), else 30% of the latest non-declined quote's job price, else 0 so
    the owner has to set a price before a link can be made.
    """
    try:
        if int(lead.get("deposit_cents") or 0) > 0:
            return int(lead["deposit_cents"])
    except (TypeError, ValueError):
        pass
    try:
        for q in quoting.quotes_for_lead(db, lead["id"]):
            if q.get("status") == "declined":
                continue
            price = int(q.get("job_price_cents") or 0)
            if price > 0:
                return quoting.deposit_for(price)
    except Exception:
        pass
    return 0


def _deposit_link_url(db, lead_id: int, amount_cents: int = 0) -> dict:
    """Mark the lead pending and hand back a signed Zelle/ACH deposit link.

    Nothing is sent to the customer here; the owner delivers the URL. Refusing
    when /settings has no payment details is deliberate -- a link that opens an
    empty page is worse than the error, because the customer has already been
    asked for money.
    """
    pay = deposit_instructions.details(lambda k: _get_setting(db, k))
    if not pay["ready"]:
        return {"ok": False,
                "error": ("No payment details are saved yet. Add your Zelle handle or the ACH "
                          "routing + account number on /settings, then create the link.")}
    with db.cursor() as cur:
        cur.execute(
            "UPDATE leads SET deposit_status = 'pending', "
            "deposit_cents = COALESCE(NULLIF(%s, 0), deposit_cents) WHERE id = %s;",
            (int(amount_cents or 0), int(lead_id)),
        )
    db.commit()
    return {"ok": True,
            "url": f"https://{company()['domain']}{deposit_instructions.link(lead_id)}",
            "reference": deposit_instructions.reference(lead_id),
            "amount_cents": int(amount_cents or 0)}


def build_tool_handlers(db, stripe_svc):
    """DB/Stripe tool handlers that let the AI agent capture and manage leads."""

    def register_lead(name, phone, email="", project_type="", address="", budget="", timeline="", notes=""):
        # Same intake path as the website: the AI assistant is just another
        # source, and the queue state comes from the same rules.
        res = lead_intake.intake_lead(
            db, company="construction", source="ai-assistant", name=name,
            phone=phone, email=email, address=address, description=notes,
            project_type=project_type,
            extra={"budget": budget, "timeline": timeline},
        )
        return {"ok": True, "lead_id": res["lead_id"],
                "message": f"Lead saved for {name}."}

    def lookup_leads(phone):
        digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
        with db.cursor() as cur:
            cur.execute("SELECT id, name, phone, project_type, status, deposit_status, created_at FROM leads WHERE company = 'construction' ORDER BY created_at DESC LIMIT 200;")
            rows = cur.fetchall()
        matches = [r for r in rows if digits and digits[-10:] in "".join(ch for ch in str(r.get("phone") or "") if ch.isdigit())]
        if not matches:
            matches = [r for r in rows if digits and digits[-10:] in "".join(ch for ch in str(r.get("name") or "") if ch.isdigit())]
        out = [
            {
                "id": r["id"], "name": r["name"], "phone": r.get("phone"),
                "project_type": r["project_type"], "status": r["status"], "deposit_status": r["deposit_status"],
                "created_at": r["created_at"].isoformat() if r.get("created_at") else "",
            }
            for r in matches
        ]
        return {"ok": True, "phone": phone, "leads": out}

    def get_business_summary():
        with db.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS c FROM leads WHERE company = 'construction';")
            total = cur.fetchone()["c"]
            cur.execute("SELECT COUNT(*) AS c FROM leads WHERE status NOT IN ('completed','lost','won') AND company = 'construction';")
            open_leads = cur.fetchone()["c"]
            cur.execute("SELECT COUNT(*) AS c, COALESCE(SUM(amount_cents),0)::BIGINT AS amt "
                        "FROM payments WHERE company = 'construction' AND status = 'paid' AND lead_id IS NOT NULL;")
            pay = cur.fetchone()
        return {
            "ok": True,
            "total_leads": total,
            "open_leads": open_leads,
            "deposits_collected": pay["c"],
            "deposit_amount_cents": pay["amt"],
        }

    def list_leads(status=""):
        with db.cursor() as cur:
            if status:
                cur.execute(
                    "SELECT id, name, address, phone, project_type, status, deposit_status, created_at FROM leads WHERE status = %s AND company = 'construction' ORDER BY created_at DESC LIMIT 100;",
                    (status,),
                )
            else:
                cur.execute("SELECT id, name, address, phone, project_type, status, deposit_status, created_at FROM leads WHERE company = 'construction' ORDER BY created_at DESC LIMIT 100;")
            rows = cur.fetchall()
        return {"ok": True, "leads": [
            {**{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in r.items()}} for r in rows
        ]}

    def list_addresses(limit=50):
        """One row per distinct postal address, for flyers and door-to-door routes.

        Permit feeds emit one row per permit, so a house with two permits is two
        leads with the same address. This collapses whitespace and case so one
        door is one row, which is what a print run or a walking route needs.
        These are public permit addresses -- not personal contact details.
        """
        try:
            limit = max(1, min(int(limit or 50), 200))
        except (TypeError, ValueError):
            limit = 50
        with db.cursor() as cur:
            cur.execute(
                "SELECT id, name, address, status, source FROM leads "
                "WHERE company = 'construction' AND address IS NOT NULL "
                "  AND BTRIM(address) <> '' "
                "ORDER BY LOWER(BTRIM(address)), id;")
            rows = cur.fetchall()
        seen, out = set(), []
        for r in rows:
            key = " ".join((r.get("address") or "").split()).strip().lower()
            if not key or key in seen:
                continue
            seen.add(key)
            out.append({"lead_id": r["id"], "address": (r.get("address") or "").strip(),
                        "name": r.get("name"), "status": r.get("status"),
                        "source": r.get("source")})
            if len(out) >= limit:
                break
        return {"ok": True, "count": len(out), "addresses": out,
                "note": ("One row per distinct street address. Order a route with "
                         "maps_geocode then maps_directions.")}

    def update_lead_status(lead_id, status):
        requested = str(status or "").strip().lower()
        if not lead_lifecycle.is_known_status(requested):
            return {"ok": False, "error": f"Unknown status: {status}"}
        stage = lead_lifecycle.to_stage(requested)
        with db.cursor() as cur:
            cur.execute("UPDATE leads SET status = %s WHERE id = %s;", (stage, lead_id))
            db.commit()
        # The leads board reads cached queue state, so a status write is not
        # finished until the canonical stage and next action are recomputed.
        saved = lead_store.recompute(db, lead_id)
        return {"ok": True, "lead_id": lead_id,
                "status": saved.get("status", stage),
                "next_action": saved.get("next_action")}

    def send_sms_message(to, body):
        # Guardrails: suppression check + comms_logs audit, matching the email
        # wrapper pattern. Wrapped in try/except so a guardrail failure never
        # blocks the send — log and continue.
        try:
            allowed, why = suppression.check_outbound(db, suppression.CHANNEL_SMS, to)
            if not allowed:
                print(f"⚠️ SMS blocked for {to}: {why}", flush=True)
                return {"ok": False, "error": f"Cannot send SMS to {to}: {why}"}
        except Exception as exc:
            print(f"⚠️ SMS suppression check failed (continuing): {exc}", flush=True)
        ok = signalwire.send_sms(to, body)
        try:
            with psycopg.connect(db_url, row_factory=dict_row) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO comms_logs (direction, channel, recipient, message_body) "
                        "VALUES ('outbound', 'sms', %s, %s);",
                        (to, (body or "")[:500]),
                    )
                conn.commit()
        except Exception as exc:
            print(f"⚠️ SMS comms_logs write failed (non-fatal): {exc}", flush=True)
        if not ok:
            print(f"⚠️ SMS send failed for {to}", flush=True)
            return {"ok": False, "error": "SMS could not be sent."}
        return {"ok": True}

    def send_email_message(to, subject, body):
        import documents_service

        # Do NOT gate on smtp_configured(): this deployment runs
        # EMAIL_TRANSPORT=gmail, so SMTP_HOST is legitimately unset while the
        # Gmail API path works fine. That guard rejected every send with
        # "SMTP not configured." even though the real transport was available.
        cfg = documents_service.smtp_config_from_env()
        if not (cfg.get("SMTP_FROM") or "").strip():
            return {"ok": False, "error": "No sending address is configured (SMTP_FROM is empty)."}

        # send_email returns False on failure and never raises, so the result has
        # to be checked. Discarding it logged the message to comms_logs and told
        # the owner "sent" for mail that was never delivered -- the same phantom
        # rows that had to be purged from comms_logs before.
        try:
            delivered = auto_reply.run_coro(documents_service.send_email(cfg, to, subject, body))
        except Exception as e:
            return {"ok": False, "error": f"Send failed: {e}"}

        if delivered is not True:
            return {
                "ok": False,
                "error": (
f"The mail transport did not accept the message. This usually means the "
                f"Gmail OAuth token is missing or expired for {cfg.get('SMTP_FROM') or 'the sending address'}. "
                f"Nothing was sent and nothing was logged."
                ),
            }

        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) "
                "VALUES ('outbound', 'email', %s, %s, %s);",
                (cfg.get("SMTP_FROM"), to, body),
            )
            db.commit()
        return {"ok": True, "sent_to": to}

    def make_outbound_call(to, notes=""):
        digits = "".join(ch for ch in str(to or "") if ch.isdigit())
        if len(digits) < 10:
            return {"ok": False, "error": "I need a valid 10-digit phone number."}
        e164 = ("+1" + digits) if not digits.startswith("1") else ("+" + digits)
        # DNC applies to the telephone, not the transport: the same number that
        # cannot be texted must not be dialled either. This path had no check at
        # all, so the Copilot could call anyone on the suppression list.
        try:
            allowed, why = suppression.check_outbound(db, suppression.CHANNEL_VOICE, e164)
        except Exception as exc:
            return {"ok": False, "error": f"Could not verify do-not-call status: {exc}"}
        if not allowed:
            return {"ok": False, "error": f"Not calling {e164}: {why}"}
        # SignalWire carries the call now, not Vapi.
        #
        # Vapi's free number is INBOUND ONLY -- its docs say so outright -- so
        # every outbound attempt died with "outbound-daily-limit" regardless of
        # account credit, and buying a number needed a card. The app already
        # serves its own SWML agent at /comms/outbound-voice.swml, which greets
        # the lead by name and runs on the SignalWire number we already pay for.
        try:
            import outbound_campaign
            ok_window, why_window = outbound_campaign.in_call_window()
            if not ok_window:
                return {"ok": False, "error": f"Not calling now: {why_window}."}
            used = outbound_campaign.calls_made_today(db)
            cap = outbound_campaign.daily_limit()
            if used < 0:
                return {"ok": False, "error": "Could not verify today's call count; not dialling."}
            if used >= cap:
                return {"ok": False, "error": f"Daily call cap reached ({used}/{cap})."}
        except Exception as exc:
            return {"ok": False, "error": f"Could not verify calling rules: {exc}"}
        if not signalwire.is_configured():
            return {"ok": False, "error": "The phone line is not configured (SignalWire credentials missing)."}
        base = _absolute_app_base()
        swml_url = f"{base}/comms/outbound-voice.swml?to={urllib.parse.quote(e164)}"
        try:
            sid = signalwire.create_ai_outbound_call(e164, swml_url)
        except Exception as e:
            return {"ok": False, "error": f"Call could not be placed: {e}"}
        if not sid:
            return {"ok": False, "error": "Call could not be placed right now."}
        try:
            with db.cursor() as cur:
                cur.execute(
                    "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) "
                    "VALUES ('outbound', 'voice', 'assistant', %s, %s);",
                    (e164, f"[AI outbound call] {str(notes or '')[:500]}"),
                )
                db.commit()
        except Exception:
            pass
        try:
            with db.cursor() as cur:
                cur.execute(
                    "INSERT INTO bot_calls (call_sid, lead_id, direction, status) "
                    "VALUES (%s, NULL, 'outbound', 'dialed') ON CONFLICT (call_sid) DO NOTHING;",
                    (sid,))
            db.commit()
        except Exception:
            pass
        return {"ok": True, "call_sid": sid, "to": e164}

    def create_deposit_link(lead_id):
        with db.cursor() as cur:
            cur.execute("SELECT * FROM leads WHERE id = %s;", (lead_id,))
            lead = cur.fetchone()
        if not lead:
            return {"ok": False, "error": "Lead not found."}
        amount_cents = lead_deposit_cents(db, lead)
        if amount_cents <= 0:
            return {"ok": False, "error": "This lead has no quote price yet. Quote the job first; the deposit is 30% of that."}
        res = _deposit_link_url(db, lead["id"], amount_cents)
        if not res.get("ok"):
            return res
        return {"ok": True, "url": res["url"], "amount": amount_cents / 100,
                "reference": res["reference"]}

    def create_deposit_links(limit: int = 10):
        """Batch: signed Zelle/ACH deposit links for quoted leads awaiting one.

        One call replaces a create_deposit_link-per-lead loop (which the
        per-request tool budget would cut in half). Each lead is marked
        'pending' only after the link exists, so a lead never shows as awaiting
        a payment that has no page behind it.

        It does NOT send anything to customers; the owner delivers each URL
        from the leads page. Leads already pending or paid are skipped, so
        re-running creates no duplicates.
        """
        try:
            n = max(1, min(int(limit), 25))
        except (TypeError, ValueError):
            n = 10
        with db.cursor() as cur:
            cur.execute(
                "SELECT id, name, email, project_type, deposit_cents FROM leads "
                "WHERE LOWER(COALESCE(status, '')) = 'quoted' "
                "  AND COALESCE(deposit_status, 'none') = 'none' "
                "ORDER BY created_at DESC LIMIT %s;",
                (n,),
            )
            rows = cur.fetchall()
        if not rows:
            return {"ok": True, "created": [], "count": 0,
                    "note": "No quoted leads are waiting on a deposit link."}
        created, failed = [], []
        for lead in rows:
            amount_cents = lead_deposit_cents(db, lead)
            if amount_cents <= 0:
                failed.append({"lead_id": lead["id"], "error": "no quote price yet (deposit is 30% of the quote)"})
                continue
            try:
                res = _deposit_link_url(db, lead["id"], amount_cents)
                if not res.get("ok"):
                    failed.append({"lead_id": lead["id"], "name": lead["name"],
                                   "error": res.get("error")})
                    continue
                created.append({"lead_id": lead["id"], "name": lead["name"],
                                "url": res["url"], "reference": res["reference"],
                                "amount_cents": amount_cents})
            except Exception as e:
                try:
                    db.rollback()
                except Exception:
                    pass
                failed.append({"lead_id": lead["id"], "name": lead["name"],
                               "error": str(e)})
        return {"ok": not failed, "created": created, "failed": failed,
                "count": len(created),
                "note": "Links were created, not sent. The owner delivers each URL; "
                        "nothing was emailed to a customer."}

    # --- Extended owner-co-pilot toolkit -----------------------------------
    def lookup_permits(city="", address=""):
        with db.cursor() as cur:
            if address.strip():
                cur.execute(
                    "SELECT * FROM job_leads WHERE address ILIKE %s ORDER BY found_at DESC LIMIT 25;",
                    (f"%{address.strip()}%",),
                )
            elif city.strip():
                cur.execute(
                    "SELECT * FROM job_leads WHERE city ILIKE %s ORDER BY found_at DESC LIMIT 25;",
                    (f"%{city.strip()}%",),
                )
            else:
                cur.execute("SELECT * FROM job_leads ORDER BY found_at DESC LIMIT 15;")
            rows = cur.fetchall()
        return {"ok": True, "permits": [
            {
                "id": r["id"], "permit_number": r.get("permit_number"),
                "address": r.get("address"), "city": r.get("city"),
                "state": r.get("state"), "work_type": r.get("work_type"),
                "status": r.get("status"), "is_demo": r.get("is_demo"),
                "issue_date": r.get("issue_date"),
                "found_at": (r.get("found_at").isoformat() if r.get("found_at") else ""),
            }
            for r in rows
        ]}

    def enrich_permit_lead(email=""):
        """Resolve a permit lead from its con-permit-<digest>@lead.local tracking email.

        Read-only: one SELECT, no writes, no outbound contact. Copilot/owner tier.
        """
        result = permit_enricher.enrich((email or "").strip())
        if result.get("status") != "success":
            return {"ok": False, "error": result.get("message", "unresolved")}
        return {"ok": True, **result}

    def list_crew():
        with db.cursor() as cur:
            cur.execute(
                "SELECT id, name, phone, email, role, pay_type, pay_rate, is_active, "
                "stripe_account_id, bank_status FROM crew ORDER BY is_active DESC, name;"
            )
            rows = cur.fetchall()
        return {"ok": True, "crew": [
            {**{k: (v.isoformat() if hasattr(v, "isoformat") else (float(v) if k == "pay_rate" and v is not None else v)) for k, v in r.items()}}
            for r in rows
        ]}

    def lookup_crew_timesheets(crew_id=0, project_id=0, status=""):
        with db.cursor() as cur:
            if crew_id:
                cur.execute(
                    "SELECT t.*, c.name AS crew_name, p.name AS project_name "
                    "FROM timesheets t JOIN crew c ON c.id = t.crew_id "
                    "LEFT JOIN projects p ON p.id = t.project_id "
                    "WHERE t.crew_id = %s ORDER BY t.work_date DESC LIMIT 100;", (crew_id,))
            elif project_id:
                cur.execute(
                    "SELECT t.*, c.name AS crew_name, p.name AS project_name "
                    "FROM timesheets t JOIN crew c ON c.id = t.crew_id "
                    "LEFT JOIN projects p ON p.id = t.project_id "
                    "WHERE t.project_id = %s ORDER BY t.work_date DESC LIMIT 100;", (project_id,))
            elif status:
                cur.execute(
                    "SELECT t.*, c.name AS crew_name, p.name AS project_name "
                    "FROM timesheets t JOIN crew c ON c.id = t.crew_id "
                    "LEFT JOIN projects p ON p.id = t.project_id "
                    "WHERE t.status = %s ORDER BY t.work_date DESC LIMIT 100;", (status,))
            else:
                cur.execute(
                    "SELECT t.*, c.name AS crew_name, p.name AS project_name "
                    "FROM timesheets t JOIN crew c ON c.id = t.crew_id "
                    "LEFT JOIN projects p ON p.id = t.project_id "
                    "ORDER BY t.work_date DESC LIMIT 100;")
            rows = cur.fetchall()
        return {"ok": True, "timesheets": [
            {
                "id": r["id"], "crew_id": r["crew_id"], "crew_name": r.get("crew_name"),
                "project_id": r.get("project_id"), "project_name": r.get("project_name"),
                "work_date": r.get("work_date").isoformat() if r.get("work_date") else "",
                "hours": float(r.get("hours") or 0), "work_type": r.get("work_type"),
                "status": r.get("status"), "notes": r.get("notes"),
            }
            for r in rows
        ]}

    def get_payroll_summary(limit=5):
        """Recent pay runs, including the ones already paid.

        This used to look only at open/closed runs, so "did Shaun's deposit go
        through last week" was answered from whatever unpaid run happened to be
        newest -- usually an empty one. Paid runs, their totals and their
        ach_sent_at now appear here.
        """
        direct_deposit.ensure_schema(db)
        try:
            limit = max(1, min(int(limit or 5), 12))
        except (TypeError, ValueError):
            limit = 5
        with db.cursor() as cur:
            cur.execute(
                "SELECT id, period_start, period_end, status, ach_sent_at "
                "FROM payroll_runs ORDER BY period_start DESC, id DESC LIMIT %s;", (limit,))
            runs = cur.fetchall()
            out = []
            for run in runs:
                cur.execute(
                    "SELECT pl.crew_id, c.name AS crew_name, pl.hours, pl.overtime_hours, "
                    "       pl.gross_cents, c.bank_status, "
                    "       (b.crew_id IS NOT NULL) AS direct_deposit_ready "
                    "FROM payroll_lines pl JOIN crew c ON c.id = pl.crew_id "
                    "LEFT JOIN crew_bank_accounts b ON b.crew_id = pl.crew_id "
                    "WHERE pl.run_id = %s ORDER BY c.name;", (run["id"],))
                lines = cur.fetchall()
                out.append({
                    "run_id": run["id"],
                    "status": run["status"],
                    "period_start": run["period_start"].isoformat() if run.get("period_start") else "",
                    "period_end": run["period_end"].isoformat() if run.get("period_end") else "",
                    "ach_sent_at": (run.get("ach_sent_at").isoformat()
                                    if run.get("ach_sent_at") else None),
                    "total_gross_cents": sum(int(l.get("gross_cents") or 0) for l in lines),
                    "lines": [
                        {
                            "crew_id": l["crew_id"], "crew_name": l["crew_name"],
                            "hours": float(l.get("hours") or 0),
                            "overtime_hours": float(l.get("overtime_hours") or 0),
                            "gross_cents": int(l.get("gross_cents") or 0),
                            "bank_status": l.get("bank_status"),
                            "direct_deposit_ready": bool(l.get("direct_deposit_ready")),
                        }
                        for l in lines
                    ],
                })
        unpaid = next((r for r in out if r["status"] in ("open", "closed")), None)
        return {
            "ok": True,
            "runs": out,
            "open_run": unpaid,
            # Kept for the older contract: the unpaid run's lines at the top.
            "lines": unpaid["lines"] if unpaid else [],
            "settlement_note": (
                "ach_sent_at is when the owner confirmed the NACHA file was uploaded to "
                "PNC. It is not proof the bank settled or that the money reached the "
                "account -- only PNC PINACLE shows that."),
        }

    def crew_pay_history(crew_id=0):
        """Every pay line for one person, newest first, across runs paid or not."""
        direct_deposit.ensure_schema(db)
        try:
            crew_id = int(crew_id or 0)
        except (TypeError, ValueError):
            crew_id = 0
        if not crew_id:
            return {"ok": False, "error": "Pass crew_id from list_crew."}
        with db.cursor() as cur:
            cur.execute("SELECT id, name, pay_type, pay_rate FROM crew WHERE id = %s;", (crew_id,))
            person = cur.fetchone()
            if not person:
                return {"ok": False, "error": f"No crew member {crew_id}."}
            cur.execute(
                "SELECT pr.id AS run_id, pr.period_start, pr.period_end, pr.status, pr.ach_sent_at, "
                "       pl.hours, pl.overtime_hours, pl.gross_cents "
                "FROM payroll_lines pl JOIN payroll_runs pr ON pr.id = pl.run_id "
                "WHERE pl.crew_id = %s "
                "ORDER BY pr.period_start DESC, pr.id DESC LIMIT 24;", (crew_id,))
            rows = cur.fetchall()
        bank = direct_deposit.masked(db, crew_id)
        payments = [{
            "run_id": r["run_id"],
            "period_start": r["period_start"].isoformat() if r.get("period_start") else "",
            "period_end": r["period_end"].isoformat() if r.get("period_end") else "",
            "status": r["status"],
            "hours": float(r.get("hours") or 0),
            "overtime_hours": float(r.get("overtime_hours") or 0),
            "gross_cents": int(r.get("gross_cents") or 0),
            "ach_sent_at": (r.get("ach_sent_at").isoformat() if r.get("ach_sent_at") else None),
        } for r in rows]
        return {
            "ok": True,
            "crew": {"id": person["id"], "name": person["name"],
                     "pay_type": person["pay_type"],
                     "pay_rate": float(person["pay_rate"] or 0)},
            "bank": bank,
            "payments": payments,
            "total_paid_cents": sum(p["gross_cents"] for p in payments if p["status"] == "paid"),
            "settlement_note": (
                "A run marked paid with an ach_sent_at means the ACH file was uploaded "
                "and the owner confirmed it. Bank settlement is only visible in PNC "
                "PINACLE -- do not tell the owner the money landed."),
        }

    def get_deposit_invoices():
        """Deposit invoices sent to a client and not yet collected."""
        with db.cursor() as cur:
            cur.execute(
                "SELECT i.id, i.invoice_number, i.bid_id, i.amount, i.collected, i.status, "
                "       i.issued_date, i.due_date, b.name AS bid_name, b.location "
                "FROM bid_invoices i JOIN bid_opportunities b ON b.id = i.bid_id "
                "WHERE i.company = %s AND COALESCE(i.kind, 'invoice') = 'deposit' "
                "  AND i.status IN ('sent', 'partial') "
                "ORDER BY i.issued_date NULLS LAST, i.id;", (_BID_COMPANY,))
            rows = cur.fetchall()
        today = date.today()
        items = []
        for r in rows:
            amount = int(round(float(r.get("amount") or 0) * 100))
            collected = int(round(float(r.get("collected") or 0) * 100))
            issued = r.get("issued_date")
            items.append({
                "invoice_id": r["id"], "invoice_number": r.get("invoice_number"),
                "bid_id": r["bid_id"], "bid_name": r.get("bid_name"),
                "location": r.get("location"),
                "amount_cents": amount, "collected_cents": collected,
                "outstanding_cents": max(0, amount - collected),
                "status": r["status"],
                "issued_date": issued.isoformat() if issued else None,
                "due_date": r["due_date"].isoformat() if r.get("due_date") else None,
                "days_outstanding": (today - issued).days if issued else None,
            })
        return {"ok": True, "count": len(items),
                "total_outstanding_cents": sum(i["outstanding_cents"] for i in items),
                "invoices": items}

    def run_payroll():
        """Finalize a run for PNC ACH. Never move money from the Copilot."""
        with db.cursor() as cur:
            cur.execute("SELECT * FROM payroll_runs WHERE status = 'open' ORDER BY period_start DESC LIMIT 1;")
            run = cur.fetchone()
        if not run:
            return {"ok": False, "error": "No open payroll run to finalize. Create one on the Payroll page first."}
        run_id = run["id"]
        with db.cursor() as cur:
            cur.execute("UPDATE payroll_runs SET status = 'closed' WHERE id = %s AND status = 'open';", (run_id,))
            db.commit()
        # Finalizing accrues the liability. Only the separate PNC confirmation
        # route may relieve it, after every worker's bank line has been checked.
        try:
            ledger_sync.ensure_schema(db)
            ledger_sync.sync_payroll_accrual(db, run_id, company=_BID_COMPANY)
        except Exception as e:
            logger.warning("ledger not updated for payroll run %s: %s", run_id, e)
        return {
            "ok": True, "run_id": run_id, "status": "closed", "money_moved": False,
            "next_step": (f"On /payroll, review run {run_id}, download its PNC ACH file, "
                          "upload it to PINACLE, then confirm it was sent. Every worker needs "
                          "PNC bank details before the file can be created."),
        }

    def get_accounting_summary():
        with db.cursor() as cur:
            cur.execute(
                "SELECT COALESCE(SUM(amount_cents),0)::BIGINT AS amt, COUNT(*) AS n "
                "FROM payments WHERE company = 'construction' AND status = 'paid' AND lead_id IS NOT NULL;")
            collected_legacy = cur.fetchone()
            # Invoice payments (paid/partial bid_invoices) are the current
            # collection path; the legacy payments table only covers leads-
            # table deposits. Both count toward total collections so the
            # accounting summary does not understate cash received.
            cur.execute(
                "SELECT COALESCE(SUM(collected * 100),0)::BIGINT AS amt, "
                "       COUNT(*) FILTER (WHERE collected > 0) AS n "
                "FROM bid_invoices WHERE company = 'construction' "
                "  AND status IN ('paid','partial');")
            collected_inv = cur.fetchone()
            cur.execute(
                "SELECT COALESCE(SUM(deposit_cents),0)::BIGINT AS amt, COUNT(*) AS n "
                "FROM leads WHERE company = 'construction' AND deposit_status = 'paid';")
            deposits = cur.fetchone()
            cur.execute(
                "SELECT COALESCE(SUM(gross_cents),0)::BIGINT AS amt FROM payroll_lines pl "
                "JOIN payroll_runs pr ON pr.id = pl.run_id WHERE pr.status = 'paid';")
            payroll_paid = cur.fetchone()
            cur.execute(
                "SELECT COALESCE(SUM(estimated_value * 100),0)::BIGINT AS amt, COUNT(*) AS n "
                "FROM job_leads WHERE status = 'new';")
            open_job_value = cur.fetchone()
        total_cents = int(collected_legacy["amt"] or 0) + int(collected_inv["amt"] or 0)
        total_count = int(collected_legacy["n"] or 0) + int(collected_inv["n"] or 0)
        return {
            "ok": True,
            "collected_deposits_cents": deposits["amt"],
            "collected_deposits_count": deposits["n"],
            "total_collections_cents": total_cents,
            "payments_count": total_count,
            "payroll_paid_total_cents": payroll_paid["amt"],
            "open_job_feed_value_cents": open_job_value["amt"],
            "open_job_feed_count": open_job_value["n"],
        }

    def estimate_materials(project_type="", sqft=0, include=None, live=False):
        svc = materials_service.BusinessMaterialsService()
        return svc.estimate_materials(project_type=project_type, sqft=sqft, include=include, live=bool(live))

    def get_material_price(sku):
        svc = materials_service.BusinessMaterialsService()
        cents = svc.get_price(sku)
        if cents is None or cents <= 0:
            return {"ok": False, "sku": sku, "error": "Sku not found in price book."}
        return {"ok": True, "sku": sku, "price_cents": int(cents), "price_dollars": round(cents / 100, 2)}

    def search_materials(category="", brand="", query="", store="", limit=8):
        svc = materials_service.BusinessMaterialsService()
        try:
            return svc.search_materials(category=category, brand=brand, query=query, store=store, limit=limit)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def run_site_health_check():
        site = f"https://{company()['domain']}"
        checks = {"construction_site": True, "sms": True, "stripe": True, "database": True}
        try:
            with db.cursor() as cur:
                cur.execute("SELECT 1;")
        except Exception:
            checks["database"] = False
        checks["sms"] = bool(os.getenv("SIGNALWIRE_PROJECT_ID") or os.getenv("SIGNALWIRE_API_TOKEN"))
        checks["stripe"] = stripe_svc.is_configured()
        return {
            "ok": True,
            "sites": {
                "construction": f"{site} ✓",
            },
            "checks": checks,
        }

    def generate_training_deck(kind="worker"):
        kind = training_service.CONSTRUCTION_DECK_KINDS.get(kind, kind)
        if kind not in ("worker", "construction",
                        "construction-trades", "construction-safety",
                        "construction-app", "construction-ethics"):
            return {"ok": False, "error": f"Unknown deck kind: {kind}"}
        try:
            data = training_service.build_deck(kind)
        except Exception as e:
            return {"ok": False, "error": f"Could not build deck: {e}"}
        DECK_LABELS = {
            "construction": "Crew Orientation + OSHA-10 Baseline",
            "construction-trades": "Tools of the Trade",
            "construction-safety": "Job Site Safety (OSHA-10 Baseline)",
            "construction-app": "Crew App — Install & Time Reporting",
            "construction-ethics": "Workplace Ethics & Professional Conduct",
            "worker": "Worker Orientation",
        }
        label = DECK_LABELS.get(kind, kind)
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO generated_documents (title, category, file_name, file_type, file_data) "
                "VALUES (%s, 'training', %s, 'pptx', %s) RETURNING id;",
                (label, f"{kind}-orientation.pptx", data),
            )
            doc_id = cur.fetchone()["id"]
            db.commit()
        return {"ok": True, "doc_id": doc_id, "title": label,
                "download_url": f"/docs/download/{doc_id}"}

    def grade_training_quiz(crew_id, answers, test_slug="osha"):
        test = training_service.TRAINING_BY_SLUG.get(test_slug)
        if not test:
            return {"ok": False, "error": f"Unknown test slug: {test_slug}"}
        try:
            grade = training_service.grade_training(answers, test["questions"])
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        name = ""
        if crew_id:
            with db.cursor() as cur:
                cur.execute("SELECT name FROM crew WHERE id = %s;", (crew_id,))
                row = cur.fetchone()
                if row:
                    name = row["name"]
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO worker_quiz_results (worker_id, worker_name, score, total, passed, answers_json, test_slug, test_title) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id;",
                (crew_id, name or "Crew (copilot)", grade["correct"], grade["total"], grade["passed"],
                 json.dumps(answers), test["slug"], test["title"]),
            )
            result_id = cur.fetchone()["id"]
            db.commit()
        return {
            "ok": True, "result_id": result_id, "crew_id": crew_id,
            "total": grade["total"], "correct": grade["correct"],
            "percent": grade["percent"], "passed": grade["passed"],
            "missed_topics": grade.get("missed_topics", []),
            "message": "Passed — clear for jobs." if grade["passed"] else "Did not pass yet — review the missed topics and retest.",
        }

    def training_status():
        """Per-crew training report: which OSHA-10/safety + trade tests each crew member has passed."""
        with db.cursor() as cur:
            cur.execute(
                "SELECT Q.worker_id, c.name, c.is_active, Q.test_slug, Q.test_title, MAX(Q.q) AS best "
                "FROM ("
                "  SELECT worker_id, test_slug, test_title, "
                "         ROUND(100.0 * score / NULLIF(total, 0)) AS q "
                "  FROM worker_quiz_results WHERE passed = TRUE"
                ") Q JOIN crew c ON c.id = Q.worker_id "
                "GROUP BY Q.worker_id, c.name, c.is_active, Q.test_slug, Q.test_title "
                "ORDER BY c.is_active DESC, c.name, Q.test_title;"
            )
            passed_rows = cur.fetchall()
            cur.execute("SELECT id, name, phone, role, is_active FROM crew ORDER BY is_active DESC, name;")
            crew = cur.fetchall()
        by_crew = {}
        for r in passed_rows:
            by_crew.setdefault(r["worker_id"], []).append({
                "test_slug": r["test_slug"] or "osha",
                "test_title": r["test_title"] or "Site Safety Orientation (OSHA-10 baseline)",
                "best_percent": int(r["best"]),
            })
        out = []
        for c in crew:
            done = by_crew.get(c["id"], [])
            out.append({
                "crew_id": c["id"], "name": c["name"], "phone": c["phone"],
                "role": c["role"], "is_active": c["is_active"],
                "tests_passed": done,
                "all_done": any(t["test_slug"] == "osha" for t in done),
            })
        outstanding = [r for r in out if not r["all_done"]]
        return {"ok": True, "crew": out, "outstanding_count": len(outstanding),
                "outstanding": outstanding}

    def remind_crew_training(crew_id=0):
        """Text a reminder to crew who haven't passed the OSHA-10 baseline safety orientation yet."""
        if crew_id:
            with db.cursor() as cur:
                cur.execute(
                    "SELECT c.id, c.name, c.phone, MAX(q.worker_id) IS NOT NULL AS did "
                    "FROM crew c LEFT JOIN worker_quiz_results q "
                    "  ON q.worker_id = c.id AND q.test_slug = 'osha' AND q.passed = TRUE "
                    "WHERE c.id = %s GROUP BY c.id, c.name, c.phone;", (crew_id,))
                rows = cur.fetchall()
        else:
            with db.cursor() as cur:
                cur.execute(
                    "SELECT c.id, c.name, c.phone, MAX(q.worker_id) IS NOT NULL AS did "
                    "FROM crew c LEFT JOIN worker_quiz_results q "
                    "  ON q.worker_id = c.id AND q.test_slug = 'osha' AND q.passed = TRUE "
                    "WHERE c.is_active = TRUE GROUP BY c.id, c.name, c.phone "
                    "HAVING MAX(q.worker_id) IS NULL;")
                rows = cur.fetchall()
        domain = company()["domain"]
        sent, reminded = [], 0
        for r in rows:
            if r["did"]:
                continue
            digits = "".join(ch for ch in str(r["phone"] or "") if ch.isdigit())
            if len(digits) < 10:
                continue
            e164 = "+" + digits if not digits.startswith("+") else digits
            body = (f"Hi {r['name']} — time to knock out your Buildstack safety orientation "
                    f"(about 10 minutes, covers the OSHA-10 basics + your trade). "
                    f"Open {domain}/app -> Training tab, read the slides, then pass the quiz. "
                    f"Passing it clears you for job sites. Questions? Text the office.")
            if signalwire.send_sms(e164, body):
                reminded += 1
            sent.append({"crew_id": r["id"], "name": r["name"]})
        return {"ok": True, "reminded_count": reminded, "reminded": sent}

    def lookup_property(address=""):
        """Look up a US property by street address (RentCast) for real sqft/beds/baths."""
        a = str(address or "").strip()
        if not a:
            return {"ok": False, "error": "What's the property street address?"}
        prop = property_service.lookup_address(a)
        if not prop:
            return {
                "ok": False,
                "configured": property_service.is_configured(),
                "error": "I couldn't pull that property right now.",
            }
        out = {k: prop.get(k) for k in ("address", "sqft", "beds", "baths", "year_built", "stories", "property_type", "source")}
        out["ok"] = True
        return out

    def quote_project(project_type="", address="", sqft=0, materials="", name="", phone="", notes="", lead_id=0):
        """Real ballpark quote for any construction trade, grounded in the property + material grades."""
        if not str(project_type or "").strip():
            return {"ok": False, "error": "What type of work do you need — roof, kitchen, bath, whole-home?"}
        prop = None
        manual = 0.0
        try:
            manual = max(float(sqft or 0), 0)
        except (TypeError, ValueError):
            manual = 0.0
        if manual <= 0 and address:
            prop = property_service.lookup_address(address)
        est = estimating_service.estimate(project_type, prop, manual if manual > 0 else None, str(materials or ""))
        if not est:
            est = estimating_service.auto_quote(project_type, manual if manual > 0 else None)
        if not est:
            return {"ok": False, "error": "I don't have a pricing model for that kind of work yet — the estimator will follow up."}
        assumed = bool(est.get("assumed_sqft")) or (not prop and manual <= 0 and est.get("quantifier") and "sq ft" in est.get("quantifier", "").lower())
        needs_sqft = assumed and manual <= 0
        out = {
            "ok": True,
            "project_type": project_type,
            "label": est.get("label"),
            "quantifier": est.get("quantifier"),
            "low_est": est.get("low_est"),
            "high_est": est.get("high_est"),
            "sqft": est.get("sqft"),
            "material_notes": est.get("material_notes") or [],
            "notes": est.get("notes") or [],
            "assumed_sqft": assumed,
            "needs_sqft": needs_sqft,
            "property": ({"address": prop.get("address"), "sqft": prop.get("sqft"), "beds": prop.get("beds"), "baths": prop.get("baths"), "year_built": prop.get("year_built")} if prop else None),
        }
        stamped_lead = None
        if name and phone:
            lead_result = register_lead(name=name, phone=phone, project_type=project_type,
                                        address=address, notes=(f"Quoted {est.get('low_est')}-{est.get('high_est')}: {est.get('material_notes')}; {notes}"))
            stamped_lead = lead_result.get("lead_id")
        elif lead_id:
            try:
                with db.cursor() as cur:
                    cur.execute("UPDATE leads SET estimate_low_cents = %s, estimate_high_cents = %s, "
                                "status = COALESCE(NULLIF(status,''),'quoted') WHERE id = %s RETURNING id;",
                                (est.get("low_cents"), est.get("high_cents"), int(lead_id)))
                    row = cur.fetchone()
                    db.commit()
                stamped_lead = row["id"] if row else int(lead_id)
            except Exception:
                db.rollback()
                stamped_lead = int(lead_id)
        out["lead_id"] = stamped_lead
        return out

    def get_inventory(company="construction", category="", low_only=False):
        """List supply inventory for construction, optionally at/below reorder level."""
        co = "construction"
        with db.cursor() as cur:
            cur.execute("SELECT * FROM supplies_inventory WHERE company = %s ORDER BY category, item_name;", (co,))
            rows = cur.fetchall()
        items = []
        for r in rows:
            if category and (r.get("category") or "").lower() != str(category).lower():
                continue
            qty = float(r.get("qty_on_hand") or 0)
            reorder = float(r.get("reorder_level") or 0)
            low = qty <= reorder
            if low_only and not low:
                continue
            items.append({"id": r["id"], "item_name": r["item_name"], "sku": r.get("sku"),
                          "category": r.get("category"), "qty_on_hand": qty, "unit": r.get("unit"),
                          "reorder_level": reorder, "low": low, "notes": r.get("notes")})
        return {"ok": True, "company": co, "items": items}

    def update_inventory(item_name="", qty_delta=0, company="construction", category="", set_qty=None):
        """Adjust supply quantity (add/remove via qty_delta, or set absolute)."""
        if not str(item_name or "").strip():
            return {"ok": False, "error": "Which supply item?"}
        co = "construction"
        with db.cursor() as cur:
            cur.execute("SELECT * FROM supplies_inventory WHERE company = %s AND item_name ILIKE %s;",
                        (co, str(item_name).strip()))
            row = cur.fetchone()
            if not row:
                cur.execute(
                    "INSERT INTO supplies_inventory (company, item_name, category, qty_on_hand, unit, reorder_level) "
                    "VALUES (%s, %s, %s, %s, %s, %s) RETURNING *;",
                    (co, str(item_name).strip(), category or "general", 0, "each", 0))
                row = cur.fetchone()
            cur_qty = float(row.get("qty_on_hand") or 0)
            reorder = float(row.get("reorder_level") or 0)
            if set_qty is not None:
                new_qty = float(set_qty)
            else:
                new_qty = cur_qty + float(qty_delta or 0)
            cur.execute("UPDATE supplies_inventory SET qty_on_hand = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s;",
                        (new_qty, row["id"]))
            db.commit()
        return {"ok": True, "id": row["id"], "item": row["item_name"], "qty_on_hand": new_qty,
                "low": new_qty <= reorder, "company": co}

    def reorder_report(company="construction"):
        """Every supply at/below its reorder level — the restock shopping list."""
        co = "construction"
        with db.cursor() as cur:
            cur.execute("SELECT * FROM supplies_inventory WHERE company = %s "
                        "AND qty_on_hand <= reorder_level ORDER BY category, item_name;", (co,))
            rows = cur.fetchall()
        items = [{"item_name": r["item_name"], "category": r.get("category"),
                  "qty_on_hand": float(r.get("qty_on_hand") or 0), "unit": r.get("unit"),
                  "reorder_level": float(r.get("reorder_level") or 0)} for r in rows]
        return {"ok": True, "company": co, "items": items}

    def find_people(query="", company="construction"):
        """Search employees (crew), customers, and leads by name/phone/email."""
        q = str(query or "").strip()
        if not q:
            return {"ok": False, "error": "Give me a name or number to look up."}
        like = lambda col: f"{col} ILIKE %s"
        matches = []
        with db.cursor() as cur:
            cur.execute(f"SELECT id, name, phone, email, role, 'worker' AS kind FROM crew WHERE {like('name')} OR {like('phone')} OR {like('email')} LIMIT 20;",
                        (f"%{q}%", f"%{q}%", f"%{q}%"))
            for r in cur.fetchall():
                r["company"] = "construction"
                matches.append(r)
            try:
                cur.execute(f"SELECT id, name, phone, email, 'customer' AS kind FROM customers WHERE {like('name')} OR {like('phone')} OR {like('email')} LIMIT 20;",
                            (f"%{q}%", f"%{q}%", f"%{q}%"))
                for r in cur.fetchall():
                    r["company"] = "construction"
                    matches.append(r)
            except Exception:
                # The optional customers table is absent on construction-only
                # databases. Clear the aborted read transaction before searching
                # leads, or this one optional miss takes down the whole tool.
                db.rollback()
            lead_vis = source_visibility_clause()
            lead_vis_params = source_visibility_params()
            cur.execute(f"SELECT id, name, phone, email, project_type, 'lead' AS kind FROM leads "
                        f"WHERE ({like('name')} OR {like('phone')} OR {like('email')}){lead_vis} LIMIT 20;",
                        (f"%{q}%", f"%{q}%", f"%{q}%", *lead_vis_params))
            for r in cur.fetchall():
                r["company"] = r.get("company") or "construction"
                matches.append(r)
        if not matches:
            return {"ok": False, "error": f"No employee, customer, or lead matching '{q}'."}
        return {"ok": True, "people": matches[:25]}

    def navigation_guide(role="", company="construction"):
        """How to navigate our websites/apps for employees, customers, and the owner."""
        role = (role or "").lower().strip()
        if "work" in role or "employ" in role or "crew" in role or "staff" in role or "team" in role:
            role = "employee"
        elif "own" in role or "admin" in role or "boss" in role or "shaun" in role:
            role = "owner"
        elif "customer" in role or "client" in role or "caller" in role or "prospect" in role:
            role = "customer"
        else:
            role = "anyone"
        guide = {
            "employee": [
                "Construction site: construction.bizstackperks.com — crew tools at /construction/crew (roles, timesheets, schedule, training) and your app at /construction/app (Training, jobs, clock in/out).",
                "Text the office any time at +1 (757) 846-9275.",
            ],
            "customer": [
                "Construction site: construction.bizstackperks.com — free-estimate form at /quote and the instant-quote tool that ballparks a range in minutes from an address.",
                "Call or text the same number any time: +1 (757) 846-9275.",
            ],
            "owner": [
                "Construction dashboard: construction.bizstackperks.com — project pipeline, deposits, crew, accounting, permits, radar at /dashboard, /leads, /payments.",
            ],
            "anyone": [
                "Construction: construction.bizstackperks.com — instant-quote from an address, free-estimate form at /quote, portfolio, crew app.",
                "Call or text the same number any time: +1 (757) 846-9275.",
            ],
        }
        if company:
            if str(company).lower() in ("construction", "buildstack"):
                return {"ok": True, "role": role, "pages": [g for g in guide.get(role, guide["anyone"]) if "construction" in g.lower() or "owner" in g.lower()] or guide["owner"]}
            return {"ok": True, "role": role, "pages": [g for g in guide.get(role, guide["anyone"]) if "construction" not in g.lower()] or guide["owner"]}
        return {"ok": True, "role": role, "pages": guide.get(role, guide["anyone"])}

    return {
        "register_lead": register_lead,
        "lookup_leads": lookup_leads,
        "get_business_summary": get_business_summary,
        "list_leads": list_leads,
        "list_addresses": list_addresses,
        "update_lead_status": update_lead_status,
        "send_sms_message": send_sms_message,
        "send_email_message": send_email_message,
        "create_deposit_link": create_deposit_link,
        "create_deposit_links": create_deposit_links,
        "lookup_permits": lookup_permits,
        "enrich_permit_lead": enrich_permit_lead,
        "list_crew": list_crew,
        "lookup_crew_timesheets": lookup_crew_timesheets,
        "get_payroll_summary": get_payroll_summary,
        "crew_pay_history": crew_pay_history,
        "run_payroll": run_payroll,
        "get_deposit_invoices": get_deposit_invoices,
        "get_accounting_summary": get_accounting_summary,
        "estimate_materials": estimate_materials,
        "get_material_price": get_material_price,
        "search_materials": search_materials,
        "make_outbound_call": make_outbound_call,
        "run_site_health_check": run_site_health_check,
        "generate_training_deck": generate_training_deck,
        "grade_training_quiz": grade_training_quiz,
        "training_status": training_status,
        "remind_crew_training": remind_crew_training,
        "lookup_property": lookup_property,
        "quote_project": quote_project,
        "get_inventory": get_inventory,
        "update_inventory": update_inventory,
        "reorder_report": reorder_report,
        "find_people": find_people,
        "navigation_guide": navigation_guide,
    }


def _copilot_email_conversation_days() -> int:
    try:
        return max(1, int(os.getenv("COPILOT_EMAIL_CONVERSATION_DAYS", "7") or 7))
    except (TypeError, ValueError):
        return 7


def _copilot_email_min_gap_seconds() -> int:
    try:
        return max(0, int(os.getenv("COPILOT_EMAIL_MIN_GAP_SECONDS", "60") or 60))
    except (TypeError, ValueError):
        return 60


def _copilot_conversation_open(db, address: str) -> bool:
    """True when this address has emailed us recently, so a reply is expected.

    One initiated email per day is the anti-cold-outreach rule. A person who
    replied is in a conversation, and the Copilot may answer that conversation
    as often as it needs; this flag is what distinguishes the two. A failed
    lookup is False (fail closed): a broken query must never unlock a blast.
    """
    try:
        with db.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM comms_logs WHERE direction = 'inbound' AND channel = 'email' "
                "AND LOWER(sender) = LOWER(%s) "
                "AND created_at > now() - make_interval(days => %s) LIMIT 1;",
                ((address or "").strip(), _copilot_email_conversation_days()),
            )
            return cur.fetchone() is not None
    except Exception as exc:
        print(f"[copilot-email] conversation check failed for {address}: {exc}", flush=True)
        return False


def _copilot_seconds_since_outbound(db, address: str) -> float:
    """Seconds since the last outbound email to this address. 0.0 on failure.

    Used only inside an open conversation, as a loop stopper: the 2026-10-03
    incident was three emails in ~30 seconds. A normal reply is minutes away,
    so a one-minute floor is invisible in real use and fatal to a tool loop.
    """
    try:
        with db.cursor() as cur:
            cur.execute(
                "SELECT EXTRACT(EPOCH FROM (now() - MAX(created_at))) AS s "
                "FROM comms_logs WHERE direction = 'outbound' AND channel = 'email' "
                "AND LOWER(recipient) = LOWER(%s);",
                ((address or "").strip(),),
            )
            row = cur.fetchone()
        if not row:
            return 0.0
        value = row.get("s") if isinstance(row, dict) else row[0]
        return float(value) if value is not None else 0.0
    except Exception:
        return 0.0


def build_copilot_handlers(db, owner_email: str):
    """Everything `build_tool_handlers` offers, plus the operator-only tier.

    Copilot-only, never handed to the public widget: calculate, search_comms,
    maps, calendar, and the durable task list. `search_comms` is how Copilot
    reads the 24/7 phone assistant's calls and texts -- straight from
    comms_logs, rather than by having a conversation with the voice agent.

    send_email_message and make_outbound_call ARE available to the Copilot
    again (since 2026-11-05). The email rules are: one **initiated** email per
    address per day, and once that person replies the thread is open, so the
    Copilot may keep answering it (with a short gap to stop a tool loop). That
    is what the 2026-10-03 incident needed -- three identical emails within
    ~30 seconds to real@norfolk.gov and real.estate@norfolk.gov asking a public
    office for homeowners' personal records. Those were real sent messages and
    cannot be recalled. The owner's explicit request is the authorisation for
    the send; the daily gate only limits cold repeats.

    The raw handler in build_tool_handlers is untouched for paths that already
    enforce contact_policy_allows (auto_reply, send-once, the digest mails).
    The public widget never sees either tool: they live in _full_tools(), not
    _safe_tools().
    """
    handlers = build_tool_handlers(db, stripe_svc)

    # Restore send_email_message to the Copilot. The raw handler once had no
    # repeat guard at all, which is what looped and sent three identical emails
    # to real@norfolk.gov on 2026-10-03. The wrapper enforces one *initiated*
    # email per address per day; a reply opens the thread and the Copilot can
    # answer it, with a one-minute floor between messages to stop a loop.
    _raw_send_email = handlers.get("send_email_message")

    def _copilot_send_email_message(to: str = "", subject: str = "", body: str = "") -> dict:
        """Owner-only send. One initiated email per address per day.

        A reply reopens the thread: once that person has emailed us recently,
        the Copilot may answer the conversation as often as it needs. A short
        minimum gap between messages in an open thread is the only other limit;
        it exists to stop a tool loop (2026-10-03 was three emails in ~30
        seconds), not to ration ordinary replies.
        """
        to = (to or "").strip()
        subject = (subject or "").strip()
        body = (body or "").strip()
        if not to or not subject or not body:
            return {"ok": False, "error": "to, subject and body are all required."}
        blocked = auto_reply.blocked_reason(to, "copilot")
        if blocked:
            return {"ok": False, "error": f"Cannot email {to}: {blocked}"}
        ok, reason = auto_reply._recent_send_guard(db, to, "email", days=1)
        if not ok:
            if not _copilot_conversation_open(db, to):
                return {"ok": False,
                        "error": (f"Already emailed {to} today ({reason}). One initiated email "
                                  f"per person per day until they reply.")}
            gap = _copilot_seconds_since_outbound(db, to)
            floor = _copilot_email_min_gap_seconds()
            if gap < floor:
                return {"ok": False,
                        "error": (f"Just emailed {to} {int(gap)}s ago. Wait "
                                  f"{max(1, int(floor - gap))}s before sending again in this thread.")}
        if not _raw_send_email:
            return {"ok": False, "error": "Email send path unavailable."}
        try:
            return _raw_send_email(to=to, subject=subject, body=body)
        except Exception as e:
            return {"ok": False, "error": f"Send failed: {e}"}

    handlers["send_email_message"] = _copilot_send_email_message
    handlers.update(copilot_ops.build_comms_log_tools(db))
    handlers.update(copilot_ops.build_maps_tools(db))
    handlers.update(copilot_ops.build_calendar_tools(db))
    handlers.update(copilot_ops.build_task_tools(db, owner_email))
    handlers.update(copilot_ops.build_web_search_tools())
    handlers.update(copilot_ops.build_contact_tools(db, owner_email))
    handlers.update(copilot_ops.build_financial_tools(db, _BID_COMPANY))
    handlers.update(_bid_document_tools(db, owner_email))

    def run_call_campaign(limit: int = 5, apply: bool = False,
                          include_permits: bool = False) -> dict:
        """Dial a bounded batch of existing leads that were never called.

        Dry run unless ``apply`` is true, and live dialling additionally needs
        ``OUTBOUND_CAMPAIGN_ENABLED`` on the server. Every lead still passes
        the voice suppression/cadence gate inside the module, so a refusal is
        reported per lead instead of skipped silently.
        """
        def _bool(value):
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on")
            return bool(value)

        import outbound_campaign
        return outbound_campaign.run(
            db, limit=limit, apply=_bool(apply),
            include_permits=_bool(include_permits))

    handlers["run_call_campaign"] = run_call_campaign
    handlers["calculate"] = copilot_ops.calculate
    return handlers


# --- Copilot tools: bid documents + contact research --------------------------
def _bid_document_tools(db, owner_email: str):
    """Copilot-only tools that let the bot research a bid's contact info and
    generate/store SOW, quote, and itemized documents for the job."""

    def research_bid_contact(bid_id: int = 0) -> dict:
        """Look up the owner of record and contact info for a bid's property
        address, then save name/email/phone onto the bid record.

        Runs: skip_trace_owner (name) -> contact_lookup (email/phone) -> save
        to bid_opportunities.contact_name / contact_email / contact_phone.
        Everything is cached per address so re-running is free. Writes only --
        nothing is sent to the customer.
        """
        import skiptrace_service as sts

        try:
            bid_id = int(bid_id)
        except (TypeError, ValueError):
            return {"ok": False, "error": f"Invalid bid id: {bid_id!r}"}

        with db.cursor() as cur:
            cur.execute(
                "SELECT location, contact_name, contact_email, contact_phone FROM bid_opportunities "
                "WHERE id = %s AND company = %s", (bid_id, _BID_COMPANY))
            bid = cur.fetchone()
        if not bid:
            return {"ok": False, "error": f"Bid #{bid_id} not found."}

        address = bid.get("location") or ""
        if not address:
            return {"ok": False, "error": f"Bid #{bid_id} has no property address."}

        parsed = sts.parse_address(address)
        if not parsed["ok"]:
            return {"ok": False, "error": f"Could not read address: {parsed['why']}"}

        key = sts.normalize_address(parsed["street"], parsed["city"], parsed["state"], parsed["zipcode"])

        # 1. Skip trace for owner name
        with db.cursor() as cur:
            sts.ensure_schema(cur)
            cached = sts.cache_get(cur, key)
        owner_name = None
        if cached is not None:
            owner_name = (cached.get("owner_of_record") or "").strip() or None
        else:
            # A spent monthly budget makes trace_address come back with nothing,
            # which reads exactly like "this owner has no contact details" -- and
            # the Copilot then told the owner that three customers were
            # unreachable when the lookup had never run at all.
            try:
                if not property_service.budget_allows(1):
                    b = property_service.budget_summary()
                    return {"ok": False,
                            "error": (f"Property lookup budget is spent for this month "
                                      f"({b.get('spent')}/{b.get('limit')}). No lookup was "
                                      f"run, so no contact details are known yet. That is "
                                      f"NOT the same as the customer having none -- the "
                                      f"budget resets next month.")}
            except Exception:
                pass
            try:
                result = sts.trace_address(parsed["street"], parsed["city"], parsed["state"], parsed["zipcode"])
                with db.cursor() as cur:
                    sts.cache_put(cur, key, result)
                    sts.audit(cur, owner_email, key, result, cached=False)
                db.commit()
                owner_name = (result.get("owner_of_record") or "").strip() or None
            except sts.ProviderError as e:
                db.rollback()
                return {"ok": False, "error": f"Skip trace failed: {e.message}"}

        # 2. Skip Sherpa trace for email/phone. Go through the same cached,
        # ZIP-resolving contact path as lead enrichment: calling the provider
        # directly here billed repeat clicks and could spend on a ZIP-less guess.
        email = None
        phone = None
        contact_tool = copilot_ops.build_contact_tools(db, owner_email)["contact_lookup"]
        trace = contact_tool(address=address)
        if trace.get("found"):
            emails = trace.get("emails") or []
            phones = trace.get("phones") or []
            email = emails[0] if emails else None
            usable = [p for p in phones if p.get("usable")]
            phone = (usable[0]["e164"] if usable else
                     (trace.get("preferred_phone") or trace.get("raw_phone") or "").strip() or None)

        # 3. Save to bid record
        with db.cursor() as cur:
            cur.execute("""
                UPDATE bid_opportunities
                   SET contact_name = COALESCE(%s, contact_name),
                       contact_email = COALESCE(NULLIF(%s, ''), contact_email),
                       contact_phone = COALESCE(NULLIF(%s, ''), contact_phone),
                       updated_at = now()
                 WHERE id = %s AND company = %s
            """, (owner_name, email or "", phone or "", bid_id, _BID_COMPANY))
        db.commit()

        return {
            "ok": True,
            "bid_id": bid_id,
            "address": address,
            "owner_name": owner_name,
            "email": email,
            "phone": phone,
            "note": "Contact info saved to the bid record. Nothing was sent to the customer.",
        }

    def generate_bid_documents(bid_id: int = 0) -> dict:
        """Generate SOW, itemized pricing, and contract PDFs for a bid and
        store them as job documents so they can be downloaded from the bid card.

        Reads the bid's cost lines and builds the three documents from them,
        then stores each as a bid_document with type sow / itemized / contract.
        Idempotent: regenerates and replaces existing documents of the same type.
        """
        try:
            bid_id = int(bid_id)
        except (TypeError, ValueError):
            return {"ok": False, "error": f"Invalid bid id: {bid_id!r}"}

        try:
            bid_costing.ensure_accounting_schema(db)
            costs = bid_costing.cost_lines(db, bid_id, _BID_COMPANY)
        except Exception as e:
            return {"ok": False, "error": f"Could not read cost lines: {e}"}

        bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
        if not bid:
            return {"ok": False, "error": f"Bid #{bid_id} not found."}

        bid_dict = dict(bid)
        created = []

        # Scope of Work
        try:
            pdf = build_bid_documents.build_scope_of_work(bid_dict, costs, [])
            stored = photo_store.save(pdf, f"sow-{uuid.uuid4().hex[:8]}.pdf",
                                      key_prefix=f"bids/{bid_id}")
            bid_opportunities.add_document(db, bid_id, _BID_COMPANY,
                                           filename="Scope of Work.pdf",
                                           key=stored["key"], url=stored["url"],
                                           content_type="application/pdf",
                                           bytes_count=len(pdf),
                                           uploaded_by=owner_email,
                                           document_type="sow")
            created.append("sow")
        except Exception as e:
            return {"ok": False, "error": f"SOW generation failed: {e}"}

        # Itemized Pricing
        try:
            pdf = build_bid_documents.build_itemized_pricing(bid_dict, costs)
            stored = photo_store.save(pdf, f"itemized-{uuid.uuid4().hex[:8]}.pdf", key_prefix=f"bids/{bid_id}")
            bid_opportunities.add_document(db, bid_id, _BID_COMPANY,
                                           filename="Itemized Pricing.pdf",
                                           key=stored["key"], url=stored["url"],
                                           content_type="application/pdf",
                                           bytes_count=len(pdf),
                                           uploaded_by=owner_email,
                                           document_type="itemized")
            created.append("itemized")
        except Exception as e:
            return {"ok": False, "error": f"Itemized pricing generation failed: {e}"}

        # Contract
        try:
            pdf = build_bid_documents.build_contract(bid_dict, costs, [], signature=None)
            stored = photo_store.save(pdf, f"contract-{uuid.uuid4().hex[:8]}.pdf", key_prefix=f"bids/{bid_id}")
            bid_opportunities.add_document(db, bid_id, _BID_COMPANY,
                                           filename="Contract.pdf",
                                           key=stored["key"], url=stored["url"],
                                           content_type="application/pdf",
                                           bytes_count=len(pdf),
                                           uploaded_by=owner_email,
                                           document_type="contract")
            created.append("contract")
        except Exception as e:
            return {"ok": False, "error": f"Contract generation failed: {e}"}

        return {
            "ok": True,
            "bid_id": bid_id,
            "documents": created,
            "note": "SOW, itemized pricing, and contract generated and stored on the bid.",
        }

    return {"research_bid_contact": research_bid_contact,
            "generate_bid_documents": generate_bid_documents}


# --- Public marketing pages -------------------------------------------------
@app.get("/", response_class=HTMLResponse)
async def read_index(request: Request):
    return templates.TemplateResponse(request=request, name="index.html", context={})


@app.get("/services", response_class=HTMLResponse)
async def services_page(request: Request):
    return templates.TemplateResponse(request=request, name="services.html", context={})


@app.get("/about", response_class=HTMLResponse)
async def about_page(request: Request):
    return templates.TemplateResponse(request=request, name="about.html", context={})


@app.get("/rental-make-ready", response_class=HTMLResponse)
async def rental_make_ready_page(request: Request):
    return templates.TemplateResponse(request=request, name="rental_make_ready.html", context={})


@app.get("/portfolio", response_class=HTMLResponse)
async def portfolio_page(request: Request):
    return templates.TemplateResponse(request=request, name="portfolio.html", context={})


@app.get("/quote", response_class=HTMLResponse)
async def quote_page(request: Request):
    return templates.TemplateResponse(request=request, name="quote.html", context={})


@app.get("/contact", response_class=HTMLResponse)
async def contact_page(request: Request):
    return templates.TemplateResponse(request=request, name="contact.html", context={})


@app.get("/legal", response_class=HTMLResponse)
async def legal_page(request: Request):
    return templates.TemplateResponse(request=request, name="legal.html", context={})


@app.get("/refund-policy", response_class=HTMLResponse)
async def refund_policy_page(request: Request):
    return templates.TemplateResponse(request=request, name="refund_policy.html", context={})


VISION_QUOTE_MAX_UPLOAD_BYTES = 12 * 1024 * 1024
VISION_QUOTE_CACHE_MAX = 200
VISION_QUOTE_WINDOW_SECONDS = 300
VISION_QUOTE_MAX_PER_WINDOW = 6
_vision_quote_cache: dict = {}
_vision_quote_calls: dict = {}


def _client_ip(request: Request) -> str:
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if forwarded:
        return forwarded
    return request.client.host if request.client else "unknown"


def _vision_quote_throttled(ip: str) -> bool:
    now = time.time()
    calls = [t for t in _vision_quote_calls.get(ip, []) if now - t < VISION_QUOTE_WINDOW_SECONDS]
    if len(calls) >= VISION_QUOTE_MAX_PER_WINDOW:
        _vision_quote_calls[ip] = calls
        return True
    calls.append(now)
    _vision_quote_calls[ip] = calls
    if len(_vision_quote_calls) > 5000:
        for key in [k for k, v in _vision_quote_calls.items() if not v or now - v[-1] > VISION_QUOTE_WINDOW_SECONDS]:
            _vision_quote_calls.pop(key, None)
    return False


@app.post("/api/vision/quote", response_class=JSONResponse)
async def vision_quote_endpoint(
    request: Request,
    company: str = Form("construction"),
    sqft: float | None = Form(None),
    photo: UploadFile = File(...),
):
    """Public photo -> scope -> ballpark.

    Does not create a lead: this is an unauthenticated POST, so wiring it to
    lead creation should wait until reCAPTCHA gates the public forms. Throttled
    per IP and cached on the image fingerprint, since each analyze bills three
    Vision units and a resubmit loop would burn the quota.
    """
    import google_vision
    import vision_quote

    if not vision_quote.is_enabled():
        return JSONResponse(content={"available": False, "why": "photo quoting disabled"}, status_code=200)
    ip = _client_ip(request)
    if _vision_quote_throttled(ip):
        return JSONResponse(
            content={"available": False, "why": "too many photo quotes, try again shortly"},
            status_code=429,
        )
    data = await photo.read()
    if not data:
        raise HTTPException(status_code=400, detail="Empty file")
    if len(data) > VISION_QUOTE_MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Photo too large (max 12 MB)")

    fingerprint = google_vision.image_fingerprint(data)
    cached = _vision_quote_cache.get(fingerprint)
    if cached is not None:
        return JSONResponse(content={**cached, "cached": True})

    vision = google_vision.annotate(data)
    if not vision:
        return JSONResponse(
            content={"available": False, "why": "image analysis unavailable, please send the photo to us directly"},
            status_code=200,
        )
    result = vision_quote.quote_from_vision(vision, sqft)
    result["vision"] = vision
    if len(_vision_quote_cache) >= VISION_QUOTE_CACHE_MAX:
        _vision_quote_cache.pop(next(iter(_vision_quote_cache)), None)
    _vision_quote_cache[fingerprint] = result
    return JSONResponse(content=result)


@app.get("/health")
async def health():
    """Liveness check that also verifies the database is reachable. A deploy
    with a missing or mispointed DATABASE_URL used to pass Render's health check
    and 500 every real request — see AGENTS.md / RENDER.md."""
    try:
        import psycopg as _psycopg
        with _psycopg.connect(os.getenv("DATABASE_URL", ""), connect_timeout=3) as _c:
            _c.execute("SELECT 1")
        return {"status": "ok"}
    except Exception as _e:
        return JSONResponse({"status": "db down", "error": str(_e)[:200]},
                            status_code=503)


@app.get("/maps/health", response_class=JSONResponse)
async def maps_health(request: Request):
    """Live check on Google Maps, for when the site looks fine but addresses
    will not resolve. Admin only: it makes a billable call and reports on the
    project's billing state."""
    require_admin(request)
    return JSONResponse(content={
        "config": google_maps.maps_status(),
        "tools_advertised": google_maps.maps_tools_available(),
        "probe": google_maps.live_probe(),
    })


@app.get("/robots.txt", response_class=Response)
async def robots_txt(request: Request):
    base = _site_base(request)
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /dashboard\n"
        "Disallow: /leads\n"
        "Disallow: /payments\n"
        "Disallow: /appearance\n"
        "Disallow: /copilot\n"
        "Disallow: /login\n"
        "Disallow: /tour/\n"
        "\n"
        f"Sitemap: {base}/sitemap.xml\n"
    )
    return Response(content=body, media_type="text/plain")


@app.get("/sitemap.xml", response_class=Response)
async def sitemap_xml(request: Request):
    base = _site_base(request)
    today = date.today().isoformat()
    pages = ["/", "/services", "/get-started", "/instant-quote", "/portfolio", "/finance",
             "/about", "/quote", "/contact", "/rental-make-ready", "/refund-policy", "/legal"]
    urls = "".join(
        f'  <url><loc>{base}{p}</loc><lastmod>{today}</lastmod><changefreq>weekly</changefreq><priority>{"1.0" if p == "/" else "0.8"}</priority></url>\n'
        for p in pages
    )
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + urls
        + "</urlset>\n"
    )
    return Response(content=body, media_type="application/xml")


# --- Unlisted product tour ----------------------------------------------------
# One share link for prospects/investors. Nothing links here: no navbar, no
# footer, no sitemap entry, and robots.txt disallows /tour/. The token is read
# from the environment and compared in constant time; an unset token disables
# the route entirely.
def _tour_token_ok(token: str) -> bool:
    expected = (os.getenv("TOUR_SHARE_TOKEN") or "").strip()
    if not expected:
        return False
    return secrets.compare_digest((token or "").encode("utf-8"),
                                  expected.encode("utf-8"))


@app.get("/tour/{token}", response_class=HTMLResponse)
async def tour_page(token: str, request: Request):
    if not _tour_token_ok(token):
        raise HTTPException(status_code=404, detail="Not found")
    try:
        content = tour_share.render(token)
    except Exception as exc:  # noqa: BLE001
        logger.warning("tour render failed: %s", exc)
        raise HTTPException(status_code=404, detail="Not found")
    response = templates.TemplateResponse(
        request=request, name="tour.html", context={"tour_html": content})
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    response.headers["Cache-Control"] = "private, max-age=300"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.get("/tour/{token}/images/{filename}")
async def tour_image(token: str, filename: str):
    if not _tour_token_ok(token):
        raise HTTPException(status_code=404, detail="Not found")
    path = tour_share.image_path(filename)
    if path is None:
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(
        path, media_type="image/jpeg",
        headers={"X-Robots-Tag": "noindex, nofollow",
                 "Cache-Control": "private, max-age=86400",
                 "Referrer-Policy": "no-referrer"})


@app.get("/marketing", response_class=HTMLResponse)
async def marketing_page(request: Request, db=Depends(get_db)):
    """Free advertising: post real work to Facebook, claim the free listings.

    Facebook is the only one of these with a posting API. Yelp and Nextdoor are
    UI-only, so the page carries their copy and claim steps instead of a button
    that would pretend to work.
    """
    require_admin(request)
    import facebook_page
    import social_media

    social_media.ensure_schema(db)
    posted = social_media.posted_slugs(db)
    base = _site_base(request).rstrip("/")

    projects = []
    for slug, title, scope, caption in social_media.PROJECTS:
        suffix = "gallery" if slug == "garage-to-airbnb" else "before-after"
        projects.append({
            "slug": slug,
            "title": title,
            "scope": scope,
            "caption": caption,
            "image": f"{base}/static/listing/projects2/{slug}-{suffix}.jpg",
            "posted": slug in posted,
        })

    copy_blocks = [
        {"title": "Google Business Profile description", "rows": 7,
         "text": social_media.GOOGLE_PROFILE_DESCRIPTION},
        {"title": "Nextdoor post (once a month)", "rows": 10,
         "text": social_media.NEXTDOOR_POST},
        {"title": "Craigslist ad (every 48 hours)", "rows": 9,
         "text": social_media.CRAIGSLIST_AD},
        {"title": "Yelp — claim and recovery", "rows": 9,
         "text": social_media.YELP_BIZ_NOTE},
    ]

    return templates.TemplateResponse(request=request, name="marketing.html", context={
        "user": {"email": require_auth(request)[1]},
        "fb": facebook_page.page_info(),
        "projects": projects,
        "channels": social_media.CHANNELS,
        "copy_blocks": copy_blocks,
    })


@app.get("/vendors", response_class=HTMLResponse)
async def vendors_page(request: Request, db=Depends(get_db)):
    """Property managers who can hand us make-readies.

    Separate from leads on purpose: these are B2B prospects and must never be
    enrolled in a customer sequence.
    """
    require_admin(request)
    import vendor_outreach

    vendor_outreach.seed(db)
    return templates.TemplateResponse(request=request, name="vendors.html", context={
        "user": {"email": require_auth(request)[1]},
        "targets": vendor_outreach.list_targets(db),
    })


@app.post("/marketing/facebook")
async def marketing_facebook_post(request: Request, db=Depends(get_db)):
    require_admin(request)
    import facebook_page
    import social_media

    form = await request.form()
    slug = str(form.get("slug") or "").strip()
    caption = str(form.get("caption") or "").strip()[:5000]

    project = next((p for p in social_media.PROJECTS if p[0] == slug), None)
    if not project:
        return RedirectResponse(url="/marketing?error=unknown+project",
                                status_code=status.HTTP_303_SEE_OTHER)

    suffix = "gallery" if slug == "garage-to-airbnb" else "before-after"
    image_url = f"{_site_base(request).rstrip('/')}/static/listing/projects2/{slug}-{suffix}.jpg"
    result = facebook_page.post_photo(image_url, caption or project[3])
    if not result.get("ok"):
        import urllib.parse as _up
        return RedirectResponse(
            url="/marketing?error=" + _up.quote(str(result.get("reason") or "failed")[:200]),
            status_code=status.HTTP_303_SEE_OTHER)

    social_media.ensure_schema(db)
    social_media.record_post(db, slug, str(result.get("post_id") or ""), caption or project[3])
    return RedirectResponse(url=f"/marketing?posted={slug}",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/newsletter")
async def newsletter_signup(request: Request):
    """Public newsletter signup behind the site footer form.

    Someone who wants the monthly email is a reader, not an estimate request:
    this tags them `newsletter` and starts the welcome sequence, and never
    touches the sales sequence.
    """
    wants_json = "application/json" in (request.headers.get("content-type") or "")
    data: dict = {}
    try:
        data = (await request.json()) if wants_json else dict(await request.form())
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}

    email = str(data.get("email") or "").strip()[:254]
    name = str(data.get("name") or "").strip()[:80]

    # Honeypot: real people never fill a hidden "company" field.
    if str(data.get("company") or "").strip():
        return JSONResponse({"ok": True}) if wants_json else RedirectResponse(
            url="/?newsletter=ok#newsletter", status_code=status.HTTP_303_SEE_OTHER)

    ip = (request.client.host if request.client else "") or ""
    if ip and _lead_submit_throttled(f"newsletter:{ip}", window=600, max_calls=5):
        result = {"ok": False, "reason": "Too many attempts. Try again in a few minutes."}
    else:
        import kit_service
        result = kit_service.subscribe_newsletter(email, name)

    if wants_json:
        return JSONResponse(result, status_code=200 if result.get("ok") else 400)
    target = "/?newsletter=ok#newsletter" if result.get("ok") else "/?newsletter=bad#newsletter"
    return RedirectResponse(url=target, status_code=status.HTTP_303_SEE_OTHER)


# --- Lead capture -----------------------------------------------------------
# In-memory rate limit for public lead forms: {ip: [timestamp, ...]}
_lead_submit_times: dict[str, list[float]] = {}


def _lead_submit_throttled(ip: str, window: int = 600, max_calls: int = 3) -> bool:
    """Reject more than *max_calls* submissions from the same IP within *window* seconds."""
    now = time.time()
    times = [t for t in _lead_submit_times.get(ip, []) if now - t < window]
    if len(times) >= max_calls:
        _lead_submit_times[ip] = times
        return True
    times.append(now)
    _lead_submit_times[ip] = times
    # Evict stale entries to avoid unbounded growth
    if len(_lead_submit_times) > 5000:
        for key in [k for k, v in _lead_submit_times.items() if not v or now - v[-1] > window]:
            _lead_submit_times.pop(key, None)
    return False


def _is_form_bot(honeypot: str, source: str = "") -> bool:
    """A filled honeypot is a bot. Log it and let the caller fake success.

    Every public form here costs money on submit -- an owner email, an
    auto-reply to whatever address was typed, a Zoho CRM push, sometimes a
    RentCast call -- and none had any abuse gate. The field is visually
    hidden with tabindex=-1, so a person never fills it. Faking success
    rather than erroring keeps the bot from learning which field tripped it.
    """
    if (honeypot or "").strip():
        print(f"[spam] honeypot tripped on {source or 'form'}; dropped", flush=True)
        return True
    return False


# --- Coupon validation endpoint --------------------------------------------
@app.post("/api/validate-coupon")
async def validate_coupon(request: Request, db=Depends(get_db)):
    """Validate a coupon code and return discount details."""
    try:
        body = await request.json()
        code = (body.get("code") or "").strip().upper()
        project_amount = float(body.get("project_amount") or 0)
    except Exception:
        return JSONResponse(status_code=400, content={"valid": False, "message": "Invalid request"})

    if not code:
        return JSONResponse(content={"valid": False, "message": "Please enter a coupon code"})

    try:
        with db.cursor() as cur:
            cur.execute(
                "SELECT code, discount_type, discount_value, min_project_amount, max_uses, uses_count, active, expires_at "
                "FROM coupons WHERE code = %s;",
                (code,),
            )
            row = cur.fetchone()
            if not row:
                return JSONResponse(content={"valid": False, "message": "Invalid coupon code"})

            coupon = dict(row)

            # Check if active
            if not coupon["active"]:
                return JSONResponse(content={"valid": False, "message": "This coupon is no longer active"})

            # Check expiration
            if coupon["expires_at"]:
                from datetime import datetime, timezone
                if datetime.now(timezone.utc) > coupon["expires_at"]:
                    return JSONResponse(content={"valid": False, "message": "This coupon has expired"})

            # Check usage limit
            if coupon["max_uses"] > 0 and coupon["uses_count"] >= coupon["max_uses"]:
                return JSONResponse(content={"valid": False, "message": "This coupon has reached its usage limit"})

            # Check minimum amount
            if coupon["min_project_amount"] > 0 and project_amount < coupon["min_project_amount"]:
                return JSONResponse(content={
                    "valid": False,
                    "message": f"Minimum project amount is ${coupon['min_project_amount']:,.0f}"
                })

            # Calculate discount
            discount = 0
            if coupon["discount_type"] == "flat":
                discount = float(coupon["discount_value"])
            elif coupon["discount_type"] == "percent":
                discount = (project_amount * float(coupon["discount_value"])) / 100

            # Increment uses_count
            cur.execute(
                "UPDATE coupons SET uses_count = uses_count + 1 WHERE code = %s;",
                (code,),
            )
            db.commit()

            # Build success message
            if coupon["discount_type"] == "flat":
                msg = f"${discount:,.0f} discount applied"
            else:
                msg = f"{coupon['discount_value']}% discount applied (${discount:,.0f})"

            return JSONResponse(content={
                "valid": True,
                "discount": discount,
                "type": coupon["discount_type"],
                "message": msg,
            })
    except Exception as e:
        print(f"⚠️ coupon validation error: {e}", flush=True)
        return JSONResponse(status_code=500, content={"valid": False, "message": "Validation failed"})


@app.post("/submit-lead")
async def submit_lead(
    request: Request,
    name: str = Form(...),
    phone: str = Form(""),
    email: str = Form(""),
    project_type: str = Form(""),
    address: str = Form(""),
    budget: str = Form(""),
    timeline: str = Form(""),
    description: str = Form(""),
    goal: str = Form(""),
    source: str = Form("website"),
    company_website: str = Form(""),
    coupon_code: str = Form(""),
    discount_amount: str = Form(""),
    db=Depends(get_db),
):
    # --- Honeypot: fake success so bots don't learn which field tripped ---
    src = (source or "").strip().lower() or "website"
    if _is_form_bot(company_website, src):
        return JSONResponse(content={"status": "success", "lead_id": 0})

    # --- IP rate limit: 3 submissions per 10 minutes ----------------------
    client_ip = _client_ip(request)
    if _lead_submit_throttled(client_ip):
        return JSONResponse(
            status_code=429,
            content={
                "status": "error",
                "message": "Too many submissions. Please wait a few minutes and try again, or call us directly.",
            },
        )

    # --- Field validation -------------------------------------------------
    name_clean = (name or "").strip()
    phone_clean = (phone or "").strip()
    email_clean = (email or "").strip()
    errors: list[str] = []
    if not name_clean:
        errors.append("name")
    if not phone_clean and not email_clean:
        errors.append("phone")  # require at least one contact method
    if errors:
        return JSONResponse(
            status_code=400,
            content={
                "status": "error",
                "message": "Please fill in the required fields.",
                "errors": errors,
            },
        )

    # --- 1. Save lead FIRST so a notification failure never loses data ---
    full_description = description
    if goal:
        full_description = f"Goal: {goal}. {description}".strip()
    extra_fields = {"budget": budget, "timeline": timeline, "goal": goal}
    # Store coupon info if a valid code was applied client-side
    cc = (coupon_code or "").strip().upper()
    if cc:
        # Lightweight server-side check: coupon exists and is active
        try:
            with db.cursor() as cur:
                cur.execute(
                    "SELECT active, expires_at FROM coupons WHERE code = %s;",
                    (cc,),
                )
                crow = cur.fetchone()
                if crow and crow["active"]:
                    from datetime import datetime, timezone
                    expired = crow["expires_at"] and datetime.now(timezone.utc) > crow["expires_at"]
                    if not expired:
                        extra_fields["coupon_code"] = cc
                        try:
                            da = float(discount_amount or 0)
                            if da > 0:
                                extra_fields["discount_amount"] = da
                        except (ValueError, TypeError):
                            pass
        except Exception as e:
            print(f"⚠️ coupon check on submit-lead failed (non-fatal): {e}", flush=True)
    res = lead_intake.intake_lead(
        db, company="construction", source=src, name=name_clean, phone=phone_clean,
        email=email_clean, address=address, description=full_description,
        project_type=project_type,
        extra=extra_fields,
    )
    lead_id = res["lead_id"]
    created = res["created"]
    if not created:
        return JSONResponse(content={"status": "success", "lead_id": lead_id, "duplicate": True})

    # --- 2. SQLite mirror (best-effort; never blocks the lead) ----------
    try:
        leads_db.insert_lead(
            name=name_clean, phone=phone_clean, email=email_clean, address=address,
            project_type=project_type, goal=goal, budget=budget,
            timeline=timeline, message=full_description, source=src,
            ip=client_ip, user_agent=(request.headers.get("user-agent") or ""),
        )
    except Exception as e:
        print(f"⚠️ [lead-notify] SQLite mirror failed for lead {lead_id}: {e}", flush=True)

    # --- 2b. Owner quote alert: background, never blocks the response ---
    quote_range = ""
    try:
        _qtext, _qest = auto_reply._auto_quote("construction", project_type, None)
        if _qest:
            quote_range = (
                f"${_qest['low_cents'] / 100:,.0f}–"
                f"${_qest['high_cents'] / 100:,.0f}"
            )
    except Exception:
        pass
    _notify_owner_quote_bg(
        lead_id=lead_id, name=name_clean, phone=phone_clean, email=email_clean,
        service=project_type, address=address, source=src,
        quote_range=quote_range, message=full_description,
    )

    # --- 3. Customer auto-reply + follow-up + cascade ------------------
    try:
        auto_reply.auto_reply_to_lead(
            db, "construction", name=name_clean, phone=phone_clean, email=email_clean,
            service=(project_type or ""), address=address,
            budget=budget, timeline=timeline, message=description, source=src,
            lead_id=lead_id,
        )
    except Exception as e:
        print(f"⚠️ [lead-notify] auto-reply failed for lead {lead_id}: {e}", flush=True)
    try:
        _follow_up_new_lead(lead_id)
    except Exception as e:
        print(f"⚠️ [lead-notify] follow-up failed for lead {lead_id}: {e}", flush=True)
    try:
        await asyncio.to_thread(
            lead_pipeline.on_lead_created, db, lead_id
        )
        print(f"🔄 Lead {lead_id} cascade initiated", flush=True)
    except Exception as e:
        print(f"⚠️ [lead-notify] pipeline cascade failed for lead {lead_id}: {e}", flush=True)

    # --- 4. Background syncs — wrapped so failures don't 500 the request -
    try:
        await asyncio.to_thread(zoho_sync.after_intake, db, lead_id)
    except Exception as e:
        print(f"⚠️ [lead-notify] zoho_sync.after_intake failed for lead {lead_id}: {e}", flush=True)

    def _tidy_done_callback(task):
        """Surface exceptions from the fire-and-forget tidy enrichment task."""
        try:
            exc = task.exception()
            if exc:
                print(f"⚠️ [lead-notify] tidy enrichment failed for lead {lead_id}: {exc}", flush=True)
        except asyncio.CancelledError:
            print(f"⚠️ [lead-notify] tidy enrichment cancelled for lead {lead_id}", flush=True)
        except Exception as cb_err:
            print(f"⚠️ [lead-notify] tidy callback error: {cb_err}", flush=True)

    try:
        tidy_task = asyncio.create_task(
            asyncio.to_thread(
                tidy_service.enrich_and_sync_tidy,
                lead_id=lead_id,
                name=name_clean,
                phone=phone_clean,
                email=email_clean,
                address=address,
                project_type=project_type,
                goal=goal,
                budget=budget,
                timeline=timeline,
                message=full_description,
            )
        )
        tidy_task.add_done_callback(_tidy_done_callback)
    except Exception as e:
        print(f"⚠️ [lead-notify] tidy enrich task creation failed (non-fatal): {e}", flush=True)

    return JSONResponse(content={"status": "success", "lead_id": lead_id})


def _run_followups() -> dict:
    """One sweep of the inbound follow-up schedule, with the app's own
    transports and caps. Called hourly by followups.start()."""
    conn = psycopg.connect(db_url, row_factory=dict_row)
    try:
        cfg = documents_service.smtp_config_from_env()
        suppression.ensure_schema(conn)

        def _blocked(channel, recipient):
            """Suppression is absolute: DNC, DMA, unsubscribe, internal opt-out.

            The follow-up sweep used to hand the phone number straight to
            SignalWire, so a Do-Not-Call entry blocked mail but not the text or
            the call -- the opposite of what DNC means. Every send on this path
            now asks the same pre-send question the other outbound paths ask.
            """
            try:
                allowed, why = suppression.check_outbound(conn, channel, recipient)
            except Exception as exc:  # noqa: BLE001
                print(f"[followups] suppression check failed for {channel}: {exc}", flush=True)
                return True  # fail closed: do not send on an unknown
            if not allowed:
                print(f"[followups] blocked {channel} ({why})", flush=True)
            return not allowed

        def _send_email(to, subject, body):
            if _blocked(suppression.CHANNEL_EMAIL, to):
                return False
            # contact_policy_allows: one touch per lead, then wait for a reply
            # before touching again. Without this, the follow-up sweep can
            # email a lead the auto-reply already contacted today.
            allowed, _why = auto_reply.contact_policy_allows(conn, to, "email")
            if not allowed:
                return False
            if not documents_service.smtp_configured(cfg):
                return False
            return bool(auto_reply.run_coro(documents_service.send_email(cfg, to, subject, body.replace("\n", "<br>"))))

        def _send_sms(to, body):
            if _blocked(suppression.CHANNEL_SMS, to):
                return False
            allowed, _why = auto_reply.contact_policy_allows(conn, to, "text")
            if not allowed:
                return False
            return signalwire.send_sms(to, body)

        _send_sms_cb = _send_sms if signalwire.is_configured() else None

        def _schedule_call(conn, lead) -> bool:
            """One AI call for a lead the emails have not reached.

            Fires on the day-3 touch (step 1), never if the lead has already been
            dialled, and lands at 8:05 the next morning so the call happens in
            the day rather than the middle of the night.
            """
            if int(lead.get("step") or 0) != 1:
                return False
            if (lead.get("status") or "new") not in ("new", "contacted"):
                return False
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM bot_calls WHERE lead_id = %s LIMIT 1;",
                            (lead["id"],))
                if cur.fetchone():
                    return False
            import scheduled_calls
            when = datetime.now(ZoneInfo("America/New_York")).replace(
                hour=8, minute=5, second=0, microsecond=0) + timedelta(days=1)
            scheduled_calls.schedule(conn, lead["id"], when, "day-3 follow-up call")
            return True

        return followups.run_once(
            conn, send_email=_send_email, send_sms=_send_sms_cb,
            channel_allowed=lambda ch: auto_reply._channel_allowed(conn, ch),
            review_mode=auto_reply._review_mode(),
            schedule_call=_schedule_call,
        )
    finally:
        conn.close()


def _run_review_requests() -> dict:
    """One pass of the review ask, using the same transports and DNC gates."""
    conn = psycopg.connect(db_url, row_factory=dict_row)
    try:
        cfg = documents_service.smtp_config_from_env()
        suppression.ensure_schema(conn)

        def _blocked(channel, recipient) -> bool:
            try:
                allowed, why = suppression.check_outbound(conn, channel, recipient)
            except Exception as exc:  # noqa: BLE001 - fail closed
                print(f"[reviews] suppression check failed: {exc}", flush=True)
                return True
            if not allowed:
                print(f"[reviews] blocked {channel} ({why})", flush=True)
            return not allowed

        def _send_email(to, subject, body):
            if _blocked(suppression.CHANNEL_EMAIL, to):
                return False
            if not documents_service.smtp_configured(cfg):
                return False
            return bool(auto_reply.run_coro(
                documents_service.send_email(cfg, to, subject, body.replace("\n", "<br>"))))

        def _send_sms(to, body):
            if _blocked(suppression.CHANNEL_SMS, to):
                return False
            return signalwire.send_sms(to, body)

        return review_requests.run_once(
            conn, send_email=_send_email,
            send_sms=(_send_sms if signalwire.is_configured() else None),
            channel_allowed=lambda ch: auto_reply._channel_allowed(conn, ch),
        )
    finally:
        conn.close()


@app.get("/book/{token}", response_class=HTMLResponse)
async def book_walkthrough_page(token: str, request: Request, db=Depends(get_db)):
    """Self-serve walkthrough booking, reached from every follow-up message."""
    lead_id = followups.verify_booking_token(token)
    lead = followups.lead_for_booking(db, lead_id) if lead_id else None
    if not lead:
        return templates.TemplateResponse(request=request, name="book.html",
                                          context={"invalid": True, "token": token}, status_code=404)
    return templates.TemplateResponse(request=request, name="book.html", context={
        "lead": lead, "token": token, "slots": followups.slots(),
        "booked": lead.get("walkthrough_at"),
        "booked_label": followups.window_label(lead["walkthrough_at"]) if lead.get("walkthrough_at") else "",
        "saved": request.query_params.get("saved", ""), "error": request.query_params.get("error", ""),
    })


@app.post("/book/{token}")
async def book_walkthrough_submit(token: str, request: Request, slot: str = Form(""),
                                  note: str = Form(""), phone: str = Form(""), email: str = Form(""),
                                  company_website: str = Form(""), db=Depends(get_db)):
    lead_id = followups.verify_booking_token(token)
    if not lead_id or _is_form_bot(company_website, "booking"):
        return RedirectResponse(url=f"/book/{token}?saved=1", status_code=status.HTTP_303_SEE_OTHER)
    when = followups.parse_slot(slot)
    if not when:
        return RedirectResponse(url=f"/book/{token}?error=Pick+one+of+the+listed+times", status_code=status.HTTP_303_SEE_OTHER)
    lead = followups.book(db, lead_id, when, note=note, phone=phone, email=email)
    if not lead:
        return RedirectResponse(url=f"/book/{token}?error=We+could+not+find+your+request", status_code=status.HTTP_303_SEE_OTHER)
    label = followups.window_label(when)
    # The owner hears about a booking (one of the few things worth an alert);
    # the homeowner gets a confirmation; the calendar gets the event.
    try:
        auto_reply.notify_owner_email(
            "construction", lead_id=lead_id, name=lead.get("name") or "", phone=lead.get("phone") or "",
            email=lead.get("email") or "", service=lead.get("project_type") or "", address=lead.get("address") or "",
            message=f"WALKTHROUGH BOOKED: {label}" + (f" — {note[:200]}" if note else ""), source="booking",
        )
    except Exception as e:
        print(f"⚠️ booking owner notify failed: {e}", flush=True)
    to = (lead.get("email") or "").strip()
    if to and not to.lower().endswith("@lead.local"):
        try:
            cfg = documents_service.smtp_config_from_env()
            if documents_service.smtp_configured(cfg):
                body = (f"Hi {followups._first_name(lead.get('name'))},\n\nYou're booked: {label}.\n"
                        f"Address on file: {lead.get('address') or 'we will confirm'}.\n\n"
                        f"Shaun will text when he's on the way. Need to change it? Reply to this email or call/text "
                        f"{os.getenv('COMPANY_PHONE', '+1 (757) 846-9275')}.\n\n{brand.name()}")
                await documents_service.send_email(cfg, to, f"Walkthrough booked — {label}", body.replace("\n", "<br>"))
        except Exception as e:
            print(f"⚠️ booking confirmation failed: {e}", flush=True)
    try:
        await asyncio.to_thread(zoho_sync.on_booking, db, lead_id, label, note)
    except Exception as e:
        print(f"⚠️ booking zoho sync failed: {e}", flush=True)
    placed = False
    try:
        import zoho_calendar
        if zoho_calendar.available():
            end = when + timedelta(hours=3)
            placed = await asyncio.to_thread(
                zoho_calendar.create_event,
                f"Walkthrough — {lead.get('name') or 'homeowner'} ({lead.get('project_type') or 'project'})",
                when, end, location=lead.get("address") or "",
                description=f"Lead #{lead_id}. {lead.get('phone') or ''} {lead.get('email') or ''}\n{note or ''}".strip())
    except Exception as e:
        print(f"⚠️ booking zoho calendar failed: {e}", flush=True)
    try:
        import google_calendar
        owner = (os.getenv("GMAIL_OWNER") or os.getenv("SMTP_FROM") or "").strip()
        if owner and not placed:
            end = when + timedelta(hours=3)
            google_calendar.create_event("construction", owner, os.getenv("BOOKING_CALENDAR_ID", "primary"), {
                "summary": f"Walkthrough — {lead.get('name') or 'homeowner'} ({lead.get('project_type') or 'project'})",
                "location": lead.get("address") or "",
                "description": f"Lead #{lead_id}. {lead.get('phone') or ''} {lead.get('email') or ''}\n{note or ''}".strip(),
                "start": {"dateTime": when.isoformat()}, "end": {"dateTime": end.isoformat()},
            })
    except Exception as e:
        print(f"⚠️ booking calendar event failed: {e}", flush=True)
    return RedirectResponse(url=f"/book/{token}?saved=1", status_code=status.HTTP_303_SEE_OTHER)


# --- call lists ------------------------------------------------------------------
# The bot fills the pipeline; a person still has to ring people. These two routes
# are the only place a crew member touches lead data, and the token is scoped to
# one crew member and one day (call_list.call_token), so a forwarded link cannot
# read tomorrow's list or anyone else's.

@app.get("/calllist/{token}", response_class=HTMLResponse)
async def call_list_page(token: str, request: Request, db=Depends(get_db)):
    parsed = call_list.verify_call_token(token)
    if not parsed:
        return templates.TemplateResponse(request=request, name="calllist.html",
                                          context={"invalid": True}, status_code=404)
    crew_id, day = parsed
    with db.cursor() as cur:
        cur.execute("SELECT id, name, phone FROM crew WHERE id = %s;", (crew_id,))
        crew = cur.fetchone()
    if not crew:
        return templates.TemplateResponse(request=request, name="calllist.html",
                                          context={"invalid": True}, status_code=404)
    return templates.TemplateResponse(request=request, name="calllist.html", context={
        "token": token,
        "crew": crew,
        "day_label": day.strftime("%A %-d %B"),
        "calls": call_list.list_for(db, crew_id, "construction", day),
        "progress": call_list.progress(db, crew_id, "construction", day),
        "saved": request.query_params.get("saved", ""),
    })


@app.post("/calllist/{token}/{assignment_id}")
async def call_list_mark(token: str, assignment_id: int, request: Request,
                         state: str = Form(""), note: str = Form(""), db=Depends(get_db)):
    parsed = call_list.verify_call_token(token)
    if not parsed:
        raise HTTPException(status_code=404, detail="That call list link is not valid.")
    crew_id, day = parsed
    # The token names the crew member, so the assignment must belong to them:
    # otherwise a guessed id would let one person write another's call log.
    with db.cursor() as cur:
        cur.execute("SELECT crew_id FROM call_assignments WHERE id = %s;", (assignment_id,))
        row = cur.fetchone()
    if not row or int(row["crew_id"] if isinstance(row, dict) else row[0]) != int(crew_id):
        raise HTTPException(status_code=404, detail="That call is not on this list.")
    call_list.mark(db, assignment_id, state, note)
    return RedirectResponse(url=f"/calllist/{token}?saved=1", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/calllist/assign")
async def call_list_assign(request: Request, crew_id: str = Form(""), limit: str = Form("25"),
                           day: str = Form(""), text: str = Form("1"), db=Depends(get_db)):
    """Build a crew member's list for a day and (by default) text them the link.

    One row per person, and the text is the whole point: a list nobody is told
    about is a list nobody works.
    """
    require_admin(request)
    try:
        cid = int(crew_id or 0)
        cap = max(1, min(int(limit or 25), 60))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="crew_id and limit must be numbers.")
    target = None
    if day.strip():
        try:
            target = date.fromisoformat(day.strip())
        except ValueError:
            raise HTTPException(status_code=400, detail="day must be YYYY-MM-DD.")
    with db.cursor() as cur:
        cur.execute("SELECT id, name, phone FROM crew WHERE id = %s AND is_active;", (cid,))
        crew = cur.fetchone()
    if not crew:
        raise HTTPException(status_code=404, detail="No active crew member with that id.")
    res = call_list.assign(db, cid, "construction", cap, target)
    sent = False
    phone = (crew.get("phone") or "").strip()
    if text.strip() not in ("0", "false", "off") and phone:
        try:
            body = call_list.sms_text(crew.get("name") or "", cid, res["total"], target)
            sent = bool(signalwire.send_sms(phone, body))
        except Exception as e:
            print(f"⚠️ call list text failed: {e}", flush=True)
    return {"ok": True, **res, "crew": crew.get("name"), "texted": sent,
            "url": call_list.call_url(cid, target)}


def _form_error_redirect(path: str, error: str, **fields) -> RedirectResponse:
    """Bounce back to a public form with the error AND what was typed.

    /finance and /get-started are plain POST forms that redirect on a
    validation error. Their templates refill every field from the query
    string, but the redirects used to carry only ?error=, so a homeowner who
    missed one required field got "please fix the issue" on a blank form and
    had to type everything again. Carry the submission along (capped, since
    it rides in a URL).
    """
    params = {"error": error}
    for key, value in fields.items():
        value = (value or "").strip()
        if value:
            params[key] = value[:500]
    return RedirectResponse(url=f"{path}?{urllib.parse.urlencode(params)}",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.get("/finance", response_class=HTMLResponse)
async def finance_page(request: Request):
    """Project-financing application page.

    This template has existed since before the public site went live and the nav
    has linked it from every page, but no route was ever registered for it -- so
    "Financing" 404'd sitewide and the intake form underneath it was unreachable.
    Unlike /instant-quote, financing is usually the reason someone cannot start a
    project at all, which makes this one of the few pages that turns a stalled
    "maybe later" into a live lead.
    """
    return templates.TemplateResponse(request=request, name="finance.html", context={})


@app.post("/finance")
async def finance_submit(
    full_name: str = Form(""),
    phone: str = Form(""),
    project_type: str = Form(""),
    email: str = Form(""),
    address: str = Form(""),
    amount_needed: str = Form(""),
    loan_purpose: str = Form("home"),
    when_start: str = Form(""),
    message: str = Form(""),
    company_website: str = Form(""),
    db=Depends(get_db),
):
    """Record a financing application as a lead, then confirm in-page.

    Mirrors /submit-lead exactly -- same intake, same owner notification, same
    auto-reply, same follow-up scheduling -- so an application is worked by the
    pipeline like any other inbound lead. The funding_* columns are what the rest
    of the app already keys off to flag and sort money-motivated leads.

    The three required fields are declared optional on purpose so a blank
    submission lands on this page's own ?error= banner. Marking them
    Form(...) would hand a homeowner who just pressed Submit a raw JSON
    validation error instead.
    """
    if _is_form_bot(company_website, "finance"):
        return RedirectResponse(url="/finance?sent=1", status_code=status.HTTP_303_SEE_OTHER)
    name = (full_name or "").strip()
    typed = dict(full_name=full_name, phone=phone, project_type=project_type, email=email,
                 address=address, amount_needed=amount_needed, message=message)
    if not name or not (phone or "").strip() or not (project_type or "").strip():
        return _form_error_redirect("/finance", "Name, phone and project type are required", **typed)

    amount_cents = None
    raw_amount = (amount_needed or "").strip()
    if raw_amount:
        try:
            amount_cents = int(float(raw_amount) * 100)
        except ValueError:
            # A budget is a nice-to-have; never lose the application over one.
            amount_cents = None

    try:
        res = lead_intake.intake_lead(
            db, company="construction", source="financing", name=name, phone=phone,
            email=(email or "").strip(), address=address,
            description=message, project_type=project_type,
            extra={
                "budget": raw_amount,
                "timeline": when_start,
                "funding_needed": True,
                "funding_amount_cents": amount_cents,
                "funding_use": message or project_type,
            },
        )
    except Exception as exc:
        logger.warning("[finance] intake failed: %s", exc)
        return _form_error_redirect("/finance", "We could not save that just now", **typed)

    lead_id = res["lead_id"]

    # Business/investment financing is the one purpose we may be paid a
    # referral fee on. Record the referral so it has a lifecycle the owner
    # can advance from the admin page; a purely residential application stays
    # a lead only. funding_referrals normalizes the purpose and refuses to
    # default toward the paid one, so an ambiguous answer lands on 'home'.
    # Isolated: a failure here must not cost us the lead we just captured.
    try:
        purpose = funding_referrals.normalize_purpose(loan_purpose)
        if purpose == funding_referrals.BUSINESS:
            funding_referrals.create(
                db, lead_id=lead_id, purpose=purpose,
                amount_cents=amount_cents, consent_at=datetime.now(timezone.utc),
                consent_note="finance form — business/investment self-identified",
                note=(message or project_type or "")[:500],
            )
    except Exception as e:
        print(f"[finance] referral record failed: {e}", flush=True)

    if res.get("created"):
        # Same side effects as /submit-lead. Each is isolated: a failed
        # notification must not cost us the lead we just captured.
        try:
            auto_reply.notify_owner_email(
                "construction", lead_id=lead_id, name=name, phone=phone,
                email=(email or "").strip(), service=project_type, address=address,
                budget=raw_amount, timeline=when_start, message=message,
                source="financing",
            )
        except Exception as e:
            print(f"[finance] owner notify failed: {e}", flush=True)
        try:
            auto_reply.auto_reply_to_lead(
                db, "construction", name=name, phone=phone, email=(email or "").strip(),
                service=project_type, address=address, budget=raw_amount,
                timeline=when_start, message=message, source="financing",
                lead_id=lead_id,
            )
        except Exception as e:
            print(f"[finance] auto-reply failed: {e}", flush=True)
        try:
            _follow_up_new_lead(lead_id)
        except Exception as e:
            print(f"[finance] follow-up failed: {e}", flush=True)
        try:
            await asyncio.to_thread(zoho_sync.after_intake, db, lead_id)
        except Exception as e:
            print(f"[finance] zoho_sync.after_intake failed for lead {lead_id}: {e}", flush=True)
    else:
        # A repeat application is still worth flagging to the owner -- it is a
        # second signal of intent, not a duplicate to discard silently.
        try:
            auto_reply.notify_owner_email(
                "construction", lead_id=lead_id, name=name, phone=phone,
                email=(email or "").strip(), service=project_type, address=address,
                budget=raw_amount, timeline=when_start,
                message=f"[repeat financing application] {message}".strip(),
                source="financing",
            )
        except Exception as e:
            print(f"[finance] repeat notify failed: {e}", flush=True)

    return RedirectResponse(url="/finance?sent=1", status_code=status.HTTP_303_SEE_OTHER)


# --- Funding referrals: the revenue side of /finance ------------------------
# Business/SBA loan referrals and the commission a lender pays us when one
# funds. Owner-only. The lifecycle and the business-purpose guard live in
# funding_referrals.py; these routes only drive it and read it back.

@app.get("/finance/referrals", response_class=HTMLResponse)
async def funding_referrals_page(request: Request, db=Depends(get_db)):
    require_admin(request)
    funding_referrals.ensure_schema(db)
    rows = funding_referrals.list_referrals(db)
    totals = {
        "open": sum(1 for r in rows if r["status"] in (funding_referrals.NEW, funding_referrals.SUBMITTED)),
        "funded": sum(1 for r in rows if r["status"] in (funding_referrals.FUNDED, funding_referrals.COMMISSION_PAID)),
        "commission_cents": sum(int(r.get("commission_cents") or 0) for r in rows),
    }
    return templates.TemplateResponse(
        request=request, name="funding_referrals.html",
        context={"rows": rows, "totals": totals,
                 "statuses": funding_referrals.STATUSES,
                 "purpose_business": funding_referrals.BUSINESS,
                 "today": date.today()})


@app.post("/finance/referrals/{referral_id}/status")
async def funding_referral_status(referral_id: int, request: Request,
                                  status_: str = Form("", alias="status"),
                                  partner: str = Form(""),
                                  commission_pct: str = Form(""),
                                  note: str = Form(""),
                                  db=Depends(get_db)):
    """Advance one referral. On `commission_paid`, book the fee to the ledger.

    The guard is in funding_referrals.set_status -- a home-purpose referral
    cannot reach a business-only status, so this route cannot be used to book
    an unlicensed referral fee even by mistake. The ledger post is idempotent
    on the referral id, so pressing the button twice does not double-count.
    """
    require_admin(request)
    funding_referrals.ensure_schema(db)
    try:
        row = funding_referrals.get(db, referral_id)
        if partner.strip() and row:
            with db.cursor() as cur:
                cur.execute("UPDATE funding_referrals SET partner = %s, updated_at = NOW() WHERE id = %s",
                            (partner.strip()[:120], referral_id))
            db.commit()
        pct = None
        if commission_pct.strip():
            try:
                pct = float(commission_pct.strip().replace("%", "").replace(",", ""))
            except ValueError:
                pct = None
        updated = funding_referrals.set_status(
            db, referral_id, status_, note=note, commission_pct=pct)
        if updated["status"] == funding_referrals.COMMISSION_PAID:
            try:
                ledger_bridge.post_referral_commission(db, updated)
            except ledger.LedgerError as e:
                print(f"[funding-ref] commission not booked: {e}", flush=True)
    except funding_referrals.ReferralGuardError as e:
        back = request.headers.get("referer") or "/finance/referrals"
        sep = "&" if "?" in back else "?"
        return RedirectResponse(url=f"{back}{sep}error={str(e)[:200]}",
                                status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url="/finance/referrals", status_code=status.HTTP_303_SEE_OTHER)


# --- Auth -------------------------------------------------------------------
@app.get("/login", response_class=HTMLResponse)
async def read_login(request: Request):
    actor = current_actor(request)
    if actor:
        return RedirectResponse(url=_login_redirect(actor.get("role")), status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(request=request, name="login.html", context={
        "error": request.query_params.get("error"),
    })


@app.post("/api/auth/login")
async def api_login(identifier: str = Form(...), secret: str = Form(...), request: Request = None, db=Depends(get_db)):
    actor = _resolve_credentials(db, identifier, secret)
    if not actor:
        return RedirectResponse(url="/login?error=Invalid+email+or+password", status_code=status.HTTP_303_SEE_OTHER)
    email = (actor.get("email") or "").strip()
    if _otp_enabled(db) and not email:
        return RedirectResponse(url="/login?error=No+email+on+file", status_code=status.HTTP_303_SEE_OTHER)

    if not _otp_enabled(db):
        return _finish_login(actor, request)

    code = auth_service.generate_otp()
    _store_otp(db, actor["role"], actor.get("id"), email, code)
    ok, err = await _deliver_otp(email, code, actor)
    return _otp_step_response(actor["role"], actor.get("id"), email, actor.get("name"),
                              code, ok, err, resend=False)


@app.get("/login/otp", response_class=HTMLResponse)
async def read_otp(request: Request):
    pending = auth_service.pending_from_token(request.cookies.get(auth_service.OTP_COOKIE))
    if not pending:
        return RedirectResponse(url="/login?error=Verification+expired+%E2%80%94+please+sign+in+again", status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(request=request, name="otp.html", context={
        "error": request.query_params.get("error"),
        "resent": request.query_params.get("resent"),
        "delivery_failed": request.query_params.get("delivery") == "failed",
        "reveal_code": (request.cookies.get("otp_reveal") or "") if _otp_reveal_enabled() else "",
        "email": pending.get("email"),
        "masked_email": _mask_email(pending.get("email") or ""),
        "name": pending.get("name"),
    })


@app.post("/api/auth/verify-otp")
async def api_verify_otp(request: Request, code: str = Form(...), db=Depends(get_db)):
    pending = auth_service.pending_from_token(request.cookies.get(auth_service.OTP_COOKIE))
    if not pending:
        return RedirectResponse(url="/login?error=Verification+expired+%E2%80%94+please+sign+in+again", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute(
            "SELECT * FROM login_otps WHERE role = %s AND actor_id IS NOT DISTINCT FROM %s AND consumed = FALSE ORDER BY created_at DESC LIMIT 1;",
            (pending["role"], pending.get("id")),
        )
        row = cur.fetchone()
    if not row or (row["expires_at"] and row["expires_at"] < datetime.now(APP_TZ)):
        return RedirectResponse(url="/login/otp?error=Code+expired+%E2%80%94+resend+below", status_code=status.HTTP_303_SEE_OTHER)
    if row["attempts"] >= auth_service.MAX_OTP_ATTEMPTS:
        return RedirectResponse(url="/login?error=Too+many+attempts+%E2%80%94+please+sign+in+again", status_code=status.HTTP_303_SEE_OTHER)
    if not auth_service.verify_otp((code or "").strip(), row["code_hash"]):
        with db.cursor() as cur:
            cur.execute("UPDATE login_otps SET attempts = attempts + 1 WHERE id = %s;", (row["id"],))
            db.commit()
        return RedirectResponse(url="/login/otp?error=Incorrect+code", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("UPDATE login_otps SET consumed = TRUE WHERE id = %s;", (row["id"],))
        db.commit()
    return _finish_login({
        "role": pending["role"], "id": pending.get("id"),
        "email": pending.get("email"), "name": pending.get("name"),
    }, request)


@app.post("/api/auth/resend-otp")
async def api_resend_otp(request: Request, db=Depends(get_db)):
    pending = auth_service.pending_from_token(request.cookies.get(auth_service.OTP_COOKIE))
    if not pending:
        return RedirectResponse(url="/login?error=Verification+expired+%E2%80%94+please+sign+in+again", status_code=status.HTTP_303_SEE_OTHER)
    code = auth_service.generate_otp()
    _store_otp(db, pending["role"], pending.get("id"), pending.get("email"), code)
    ok, err = await _deliver_otp(pending.get("email"), code, {"name": pending.get("name")})
    return _otp_step_response(pending["role"], pending.get("id"), pending.get("email"),
                              pending.get("name"), code, ok, err, resend=True)


@app.get("/api/auth/logout")
async def api_logout():
    response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(auth_service.SESSION_COOKIE)
    response.delete_cookie("user_email")
    response.delete_cookie("user_name")
    return response


# --- GOOGLE OAUTH ---

@app.get("/oauth/zoho/start")
async def zoho_oauth_start(request: Request):
    """Connect Zoho with every scope the app uses (CRM, Books, Campaigns, Mail,
    Calendar). One click from Settings; the refresh token is stored in
    app_settings and preferred over the one in the environment."""
    require_admin(request)
    if not zoho_oauth.configured():
        raise HTTPException(status_code=400, detail="ZOHO_CLIENT_ID / ZOHO_CLIENT_SECRET are not set")
    return RedirectResponse(url=zoho_oauth.auth_url(zoho_oauth.new_state()), status_code=status.HTTP_303_SEE_OTHER)


@app.get("/oauth/zoho/callback")
async def zoho_oauth_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    require_admin(request)
    if error:
        return RedirectResponse(url=f"/settings?error={urllib.parse.quote('Zoho: ' + error)}#zoho", status_code=status.HTTP_303_SEE_OTHER)
    if not code or not zoho_oauth.consume_state(state):
        return RedirectResponse(url="/settings?error=Zoho+sign-in+did+not+complete+(state)#zoho", status_code=status.HTTP_303_SEE_OTHER)
    try:
        tokens = await asyncio.to_thread(zoho_oauth.exchange_code, code)
    except Exception as e:
        return RedirectResponse(url=f"/settings?error={urllib.parse.quote('Zoho: ' + str(e)[:160])}#zoho", status_code=status.HTTP_303_SEE_OTHER)
    actor = current_actor(request) or {}
    zoho_oauth.save_connection(tokens["refresh_token"], tokens.get("scope", ""), str(actor.get("email") or ""))
    try:
        import zoho_client
        zoho_client.invalidate_token_cache()
    except Exception:
        pass
    return RedirectResponse(url="/settings?saved=zoho#zoho", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/settings/zoho/grant")
async def settings_zoho_grant(request: Request, grant_code: str = Form(""), db=Depends(get_db)):
    """Connect Zoho from a Self Client grant code pasted on Settings."""
    require_admin(request)
    code = (grant_code or "").strip()
    if not code:
        return RedirectResponse(url="/settings?error=Paste+the+grant+code#zoho", status_code=status.HTTP_303_SEE_OTHER)
    try:
        tokens = await asyncio.to_thread(zoho_oauth.exchange_grant_code, code)
    except Exception as e:
        return RedirectResponse(url=f"/settings?error={urllib.parse.quote(str(e)[:180])}#zoho", status_code=status.HTTP_303_SEE_OTHER)
    actor = current_actor(request) or {}
    zoho_oauth.save_connection(tokens["refresh_token"], tokens.get("scope", ""), str(actor.get("email") or ""))
    try:
        import zoho_client
        zoho_client.invalidate_token_cache()
    except Exception:
        pass
    return RedirectResponse(url="/settings?saved=zoho#zoho", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/settings/zoho")
async def settings_zoho(request: Request, list_key: str = Form(""), db=Depends(get_db)):
    """Pick the Campaigns mailing list inbound leads are added to."""
    require_admin(request)
    zoho_campaigns.set_list_key(db, list_key)
    return RedirectResponse(url="/settings?saved=zoho#zoho", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/oauth/autodesk/start")
async def autodesk_oauth_start(request: Request):
    """Send the owner to Autodesk to sign in.

    Admin only. A two-legged token cannot read ACC project data, so the owner
    has to grant access as themselves -- there is no way to wire this without
    one human clicking through it once.

    State and the PKCE verifier both go in httponly cookies rather than the
    query string. The verifier is a secret: anything that leaks it can redeem
    the authorization code, and the code arrives on a URL that ends up in
    browser history and server logs.
    """
    require_admin(request)
    if not autodesk_oauth.configured():
        return RedirectResponse(
            url="/bids?error=Autodesk+is+not+configured%3A+"
                + "+".join(autodesk_oauth.missing()),
            status_code=status.HTTP_303_SEE_OTHER)
    state, verifier, challenge = autodesk_oauth.new_state()
    resp = RedirectResponse(url=autodesk_oauth.build_auth_url(state, challenge),
                            status_code=status.HTTP_303_SEE_OTHER)
    for name, val in ((autodesk_oauth.STATE_COOKIE, state),
                      ("aps_pkce_verifier", verifier)):
        resp.set_cookie(name, val, httponly=True, samesite="lax",
                        secure=_secure_cookies(), max_age=autodesk_oauth.STATE_TTL)
    return resp


@app.get("/oauth/autodesk/callback")
async def autodesk_oauth_callback(request: Request, code: str = None, error: str = None):
    """Take the code back, store the token, land on /bids.

    Deliberately unauthenticated on the request itself: APS redirects here from
    the browser, and the session cookie is what proves the callback belongs to
    the sign-in we started. State is compared with compare_digest and a missing
    cookie fails rather than defaults -- an absent state is a failure, not an
    empty string to be matched against.
    """
    import hmac

    state = request.cookies.get(autodesk_oauth.STATE_COOKIE)
    verifier = request.cookies.get("aps_pkce_verifier")
    got_state = request.query_params.get("state")
    if not state or not got_state or not hmac.compare_digest(state, got_state):
        return RedirectResponse(url="/bids?error=Autodesk+state+mismatch%3A+"
                                       "start+the+connection+again",
                                status_code=status.HTTP_303_SEE_OTHER)
    if error:
        return RedirectResponse(url=f"/bids?error=Autodesk+cancelled%3A+{error}",
                                status_code=status.HTTP_303_SEE_OTHER)
    if not code:
        return RedirectResponse(url="/bids?error=No+authorization+code+from+Autodesk",
                                status_code=status.HTTP_303_SEE_OTHER)
    if not verifier:
        return RedirectResponse(url="/bids?error=Missing+PKCE+verifier%3A+"
                                       "cookies+may+be+blocked+on+this+callback",
                                status_code=status.HTTP_303_SEE_OTHER)
    try:
        tok = autodesk_oauth.exchange_code(code, verifier)
        autodesk_oauth.save_tokens(
            user_email=_owner_email(),
            access_token=tok["access_token"],
            refresh_token=tok.get("refresh_token"),
            expires_in=tok.get("expires_in", 3600),
            scope=tok.get("scope", autodesk_oauth.SCOPE_STRING),
        )
    except autodesk_oauth.AutodeskError as e:
        return RedirectResponse(url=f"/bids?error=Autodesk+exchange+failed%3A+{e}",
                                status_code=status.HTTP_303_SEE_OTHER)
    resp = RedirectResponse(url="/bids?aps=connected", status_code=status.HTTP_303_SEE_OTHER)
    for name in (autodesk_oauth.STATE_COOKIE, "aps_pkce_verifier"):
        resp.delete_cookie(name)
    return resp


@app.get("/api/autodesk/status")
async def autodesk_status(request: Request):
    """Is Autodesk wired, is it connected, and which projects can it see.

    The project list is here on purpose: APS_PROJECT_ID is otherwise something
    you go hunting for in the ACC UI, and this returns it with the name beside
    it. Admin only -- it reads a live token.
    """
    require_admin(request)
    out = {
        "configured": autodesk_oauth.configured(),
        "missing": autodesk_oauth.missing(),
        "connected": bool(autodesk_oauth.get_tokens(_owner_email())),
        "project_id": autodesk_oauth.config()["project_id"],
        "projects": [],
        "error": None,
    }
    if out["connected"] and not out["project_id"]:
        try:
            out["projects"] = [
                {"id": p.get("id"), "name": p.get("name"),
                 "status": p.get("status"), "accountId": p.get("accountId")}
                for p in autodesk_oauth.list_projects(_owner_email())
            ]
        except autodesk_oauth.AutodeskError as e:
            out["error"] = str(e)
    return JSONResponse(content=out)


@app.get("/auth/google")
async def google_oauth_start(request: Request, service: str = "construction"):
    """Initiate Google OAuth flow."""
    if service != "construction":
        return RedirectResponse(url="/login?error=Invalid+service", status_code=status.HTTP_303_SEE_OTHER)
    auth_url, state = google_oauth.start_google_oauth(service)
    resp = RedirectResponse(url=auth_url, status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie("google_oauth_state", state, httponly=True, samesite="lax", secure=_secure_cookies(), max_age=600)
    resp.set_cookie("google_oauth_service", service, httponly=True, samesite="lax", secure=_secure_cookies(), max_age=600)
    return resp


@app.get("/auth/google/callback")
async def google_oauth_callback(request: Request, code: str = None, error: str = None, db=Depends(get_db)):
    """Handle Google OAuth callback."""
    state = request.cookies.get("google_oauth_state")
    service = request.cookies.get("google_oauth_service", "construction")
    if error:
        return RedirectResponse(url=f"/login?error=Google+OAuth+cancelled%3A+{error}", status_code=status.HTTP_303_SEE_OTHER)
    if not code:
        return RedirectResponse(url="/login?error=No+authorization+code+from+Google", status_code=status.HTTP_303_SEE_OTHER)
    try:
        user = google_oauth.handle_google_callback(service, code, state)
        user_email = user["user_email"]
        user_name = user["user_name"]
        # Resolve or create local account
        actor = None
        with db.cursor() as cur:
            cur.execute("SELECT * FROM users WHERE email ILIKE %s;", (user_email,))
            actor = cur.fetchone()
        if not actor:
            # Least privilege. This used to be `else "worker"`, which meant any
            # Google account that completed a sign-in was granted the crew app:
            # time sheets, payroll, internal jobs. A customer clicking "sign in
            # with Google" on the sandbox would have landed inside the business.
            # An unrecognised account is now a customer, and crew have to be
            # invited by an admin.
            role = "admin" if is_admin_email(user_email) else "customer"
            with db.cursor() as cur:
                cur.execute("""
                    INSERT INTO users (email, name, role, created_at)
                    VALUES (%s, %s, %s, NOW()) RETURNING *;
                """, (user_email, user_name, role))
                actor = cur.fetchone()
                db.commit()
        if not actor:
            return RedirectResponse(url="/login?error=Failed+to+create+account", status_code=status.HTTP_303_SEE_OTHER)
        role = actor.get("role", "worker")
        actor_dict = {"role": role, "id": actor["id"], "email": user_email, "name": user_name}
        return _finish_login(actor_dict, request)
    except Exception as e:
        print(f"[GOOGLE OAUTH] Callback error: {e}")
        return RedirectResponse(url=f"/login?error=Google+sign-in+failed", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/google/revoke")
async def google_revoke_access(request: Request, db=Depends(get_db)):
    """Revoke Google access for current user."""
    actor = auth_service.actor_from_token(request.cookies.get(auth_service.SESSION_COOKIE))
    if not actor:
        return JSONResponse({"status": "error", "message": "Not logged in"}, status_code=401)
    service = "construction"
    google_oauth.revoke_google_access(service, actor["email"])
    return JSONResponse({"status": "success", "message": "Google access revoked"})


# --- Admin: dashboard + leads ----------------------------------------------
@app.get("/dashboard", response_class=HTMLResponse)
async def read_dashboard(request: Request, db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    # One home screen. The old dashboard was a second, partial view of the
    # same numbers; Today (/pipeline) is the owner's landing page.
    return RedirectResponse(url="/pipeline", status_code=status.HTTP_303_SEE_OTHER)

    vis = source_visibility_clause()
    vis_params = tuple(source_visibility_params())
    with db.cursor() as cur:
        cur.execute(f"SELECT COUNT(*) AS c FROM leads WHERE company = 'construction'{vis};", vis_params)
        total_leads = cur.fetchone()["c"]
        cur.execute("SELECT COUNT(*) AS c FROM leads WHERE status = 'new' AND company = 'construction'"
                    + vis + ";", vis_params)
        new_leads = cur.fetchone()["c"]
        cur.execute("SELECT COUNT(*) AS c FROM leads WHERE status IN ('quoted','deposit','in_progress')"
                    f" AND company = 'construction'{vis};", vis_params)
        active = cur.fetchone()["c"]
        cur.execute("SELECT COUNT(*) AS c, COALESCE(SUM(amount_cents),0) AS amt FROM payments WHERE company = 'construction';")
        pay = cur.fetchone()
        cur.execute("SELECT id, name, phone, project_type, status, deposit_status, created_at"
                    f" FROM leads WHERE company = 'construction'{vis} ORDER BY created_at DESC LIMIT 8;",
                    vis_params)
        recent = cur.fetchall()

    return templates.TemplateResponse(request=request, name="dashboard.html", context={
        "user": {"email": user_email, "name": current_actor(request).get("name") if current_actor(request) else ""},
        "stats": {
            "total_leads": total_leads,
            "new_leads": new_leads,
            "active": active,
            "deposits_count": pay["c"],
            "deposit_total": pay["amt"],
        },
        "recent": recent,
        "statuses": LEAD_STATUSES,
        "status_labels": STATUS_LABELS,
    })


@app.get("/leads", response_class=HTMLResponse)
async def leads_page(request: Request,
                     # Every link into this page (Pipeline stage cards, the permits
                     # lane) passes ?status=won / ?status=quoted. The parameter was
                     # named status_filter with no alias, so FastAPI dropped the
                     # value and "Won (1)" opened the unfiltered queue. The name is
                     # kept (fastapi.status is in scope) and the alias restores the
                     # links.
                     status_filter: str = Query("", alias="status"),
                     q: str = "", lane: str = "contactable",
                     action: str = "", closed: str = "", page: int = 1,
                     db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    # next_action is written when a row changes, not when the clock moves, so a
    # "waiting" lead whose follow-up date passed overnight kept its old bucket
    # and never appeared under "Follow-up due". One cheap UPDATE before the
    # counts are read keeps the numbers honest.
    try:
        lead_store.activate_due(db, "construction")
    except Exception as exc:  # noqa: BLE001 - a stale badge must not break the page
        print(f"[leads] activate_due failed: {exc}", flush=True)

    # Contactable lane = the shared work queue. Leads are grouped by the one
    # thing to do with them next (reply, follow up, first contact, get contact
    # info), most urgent first, instead of a flat list the owner triages by hand.
    # The app's own source-visibility policy is layered onto the shared query, so
    # a hidden source stays hidden without the package knowing about it.
    vis = source_visibility_clause()
    vis_where = vis[len(" AND "):] if vis.startswith(" AND ") else vis.strip()
    vis_params = source_visibility_params()
    # 100 cards is ~1 MB instead of ~4.9 MB for 500. A lead card carries the
    # contact block, the draft and the action buttons, so it is much heavier
    # than a bid card -- the whole board as one response was the single largest
    # thing this app served.
    page_size = 100
    permit_page_size = 100
    page = max(1, int(page or 1))
    total = lead_store.count_leads(
        db, "construction", q=q, include_closed=(closed == "1"),
        stage=(status_filter or None),
        where_extra=vis_where, extra_params=tuple(vis_params),
    )
    rows = lead_store.list_leads(
        db, "construction", q=q, limit=page_size, offset=(page - 1) * page_size,
        include_closed=(closed == "1"),
        stage=(status_filter or None),
        where_extra=vis_where, extra_params=tuple(vis_params),
    )
    # Deposit shown on each card is 30% of the lead's latest quote, not a flat
    # default. One query for the whole board rather than one per lead.
    try:
        ids = [r["id"] for r in rows if not r.get("deposit_cents")]
        if ids:
            with db.cursor() as cur:
                cur.execute("""
                    SELECT DISTINCT ON (lead_id) lead_id, job_price_cents
                      FROM quotes WHERE lead_id = ANY(%s) AND status <> 'declined' AND job_price_cents > 0
                     ORDER BY lead_id, created_at DESC;
                """, (ids,))
                by_lead = {r["lead_id"]: quoting.deposit_for(int(r["job_price_cents"])) for r in cur.fetchall()}
            for r in rows:
                if not r.get("deposit_cents") and r["id"] in by_lead:
                    r["deposit_cents"] = by_lead[r["id"]]
    except Exception as exc:
        db.rollback()
        print(f"[leads] quote deposits unavailable: {exc}", flush=True)
    all_buckets = lead_queue.group(rows)
    action_counts = lead_queue.action_counts(all_buckets)
    buckets = ([b for b in all_buckets if b["action"] == action]
               if action in lead_lifecycle.ACTION_ORDER else all_buckets)
    draft_count = lead_store.draft_count(
        db, "construction", where_extra=vis_where, extra_params=tuple(vis_params))

    with db.cursor() as cur:
        # Intel lane: permits, which have no phone or email by nature.
        # A permit is on the city's public record for years. Only the working
        # window (default 90 days) is shown; older rows stay in the table.
        p_where, p_params = [f"({permit_stats.recent_sql()})"], []
        if status_filter in PERMIT_STATUSES:
            p_where.append("status = %s")
            p_params.append(status_filter)
        if q.strip():
            like = f"%{q.strip()}%"
            p_where.append("(address ILIKE %s OR work_type ILIKE %s OR permit_number ILIKE %s OR contractor_name ILIKE %s)")
            p_params += [like, like, like, like]
        p_clause = ("WHERE " + " AND ".join(p_where)) if p_where else ""
        cur.execute(f"SELECT COUNT(*)::int AS c FROM job_leads {p_clause};", tuple(p_params))
        permit_total = (cur.fetchone() or {}).get("c") or 0
        cur.execute(f"SELECT * FROM job_leads {p_clause} ORDER BY found_at DESC LIMIT %s OFFSET %s;",
                    tuple(p_params) + (permit_page_size, (page - 1) * permit_page_size))
        permits = cur.fetchall()
        # Every permit tally is recomputed here, from job_leads, on every page
        # load. Nothing is cached, so a status change from ANY source -- the
        # owner dragging a card, the Copilot, the voice agent, /job-leads/refresh,
        # or a manual SQL edit -- is reflected the next time this renders.
        pstats = permit_stats.permit_stats(cur)
        permit_counts = pstats["workable_by_status"]
        # The headline is distinct ACTIONABLE DOORS, not rows: one house often
        # has several permits, and 862 permits sat at 655 doors.
        permit_open = pstats["actionable_doors"]
        permit_doors_total = pstats["actionable_doors"]
        permit_permits_total = pstats["actionable_permits"]
        permit_use = pstats["by_use_class"]
        permit_no_address = pstats["no_address"]
        permit_commercial = pstats["commercial"]
        permit_unreviewed = pstats["unreviewed"]
        permit_untouched = pstats["untouched_doors"]
        permit_touched = pstats["touched_doors"]
        permit_by_city = pstats["by_city"]
        # Owner of record for every permit whose address we have already traced.
        # Read from skiptrace_cache, so it is free and it persists: without this
        # "Who owns this property?" only ever showed the answer until the page
        # was reloaded, because the lookup deliberately does not write to the
        # permit.
        permit_owners = skiptrace_service.owners_for_rows(cur, permits)
        # Contact details we already hold for these addresses. The assessor
        # record gives a name but no way to reach anyone, which made it look
        # like a paid vendor was the only route -- but some of these leads are
        # already enriched, and nothing on the card said so.
        permit_contacts = contacts_at_addresses(cur, permits)

    return templates.TemplateResponse(request=request, name="leads.html", context={
        "user": {"email": user_email},
        "buckets": buckets,
        "action_counts": action_counts,
        "action_labels": lead_lifecycle.ACTION_LABELS,
        "active_action": action,
        "closed": closed == "1",
        # The status control on a card is the canonical lifecycle stage, not the
        # old seven-value property status. Business state (a deposit, a project)
        # is tracked by its own control, not by overloading this column.
        "stages": list(lead_lifecycle.STAGES),
        "stage_labels": lead_lifecycle.STAGE_LABELS,
        "active_status": status_filter,
        "q": q,
        "page": page,
        "page_size": page_size,
        "total": total,
        "permit_total": permit_total,
        "permit_page_size": permit_page_size,
        "permit_pages": max(1, (permit_total + permit_page_size - 1) // permit_page_size),
        "pages": max(1, (total + page_size - 1) // page_size),
        "shown_from": (page - 1) * page_size + 1 if rows else 0,
        "shown_to": (page - 1) * page_size + len(rows),
        "draft_count": draft_count,
        "default_deposit": 0,
        "permits": permits,
        "permit_owners": permit_owners,
        "permit_contacts": permit_contacts,
        "permit_statuses": PERMIT_STATUSES,
        "permit_status_labels": PERMIT_STATUS_LABELS,
        "permit_status_colors": PERMIT_STATUS_COLORS,
        "permit_counts": permit_counts,
        "permit_use": permit_use,
        "permit_no_address": permit_no_address,
        "permit_open": permit_open,
        "permit_doors_total": permit_doors_total,
        "permit_permits_total": permit_permits_total,
        "permit_commercial": permit_commercial,
        "permit_unreviewed": permit_unreviewed,
        "permit_stale": pstats["stale"],
        "permit_untouched": permit_untouched,
        "permit_touched": permit_touched,
        "permit_by_city": permit_by_city,
        "shovels_configured": permit_service.is_configured(),
        "permit_status": _permit_status(),
        "lane": lane if lane in ("contactable", "permits") else "contactable",
    })


@app.get("/leads/{lead_id}", response_class=HTMLResponse)
async def lead_workspace_page(lead_id: int, request: Request, db=Depends(get_db)):
    """One workspace for a lead's sales activity and connected job."""
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    visibility = source_visibility_clause("l")
    visibility_params = tuple(source_visibility_params())
    with db.cursor() as cur:
        cur.execute(
            "SELECT l.* FROM leads l WHERE l.id = %s AND l.company = 'construction'"
            + visibility + ";",
            (lead_id,) + visibility_params,
        )
        lead = cur.fetchone()
        if not lead:
            raise HTTPException(status_code=404, detail="Lead not found")

        cur.execute(
            """SELECT p.*,
                      COALESCE((SELECT string_agg(c.name, ', ' ORDER BY c.name)
                                FROM project_assignments pa
                                JOIN crew c ON c.id = pa.crew_id
                                WHERE pa.project_id = p.id), '') AS crew_names,
                      (SELECT COUNT(*) FROM job_photos ph WHERE ph.project_id = p.id)
                          AS photo_count
               FROM projects p
               WHERE p.lead_id = %s
               ORDER BY p.created_at DESC
               LIMIT 1;""",
            (lead_id,),
        )
        project = cur.fetchone()

        cur.execute(
            "SELECT id, direction, channel, sender, recipient, message_body, created_at "
            "FROM comms_logs WHERE lead_id = %s "
            "OR (%s <> '' AND (LOWER(recipient) = LOWER(%s) OR LOWER(sender) = LOWER(%s))) "
            "OR (%s <> '' AND (LOWER(recipient) = LOWER(%s) OR LOWER(sender) = LOWER(%s))) "
            "ORDER BY created_at DESC LIMIT 30;",
            (
                lead_id,
                (lead.get("email") or "").strip(),
                (lead.get("email") or "").strip(),
                (lead.get("email") or "").strip(),
                (lead.get("phone") or "").strip(),
                (lead.get("phone") or "").strip(),
                (lead.get("phone") or "").strip(),
            ),
        )
        activity = cur.fetchall()

        cur.execute(
            "SELECT id, amount_cents, currency, status, created_at "
            "FROM payments WHERE lead_id = %s ORDER BY created_at DESC LIMIT 20;",
            (lead_id,),
        )
        payments = cur.fetchall()

    # Unified workspace: show the linked bid (if any) and its docs/portal.
    linked_bid = None
    with db.cursor() as cur:
        cur.execute(
            "SELECT * FROM bid_opportunities WHERE company = %s AND (lead_id = %s OR id = %s) "
            "ORDER BY CASE WHEN lead_id = %s THEN 0 ELSE 1 END, id DESC LIMIT 1;",
            (_BID_COMPANY, lead_id, lead.get("canonical_bid_id"), lead_id),
        )
        linked_bid = cur.fetchone()
    portal_bid_id = job_documents._synthetic_bid_id(db, lead_id)
    if not portal_bid_id and linked_bid:
        portal_bid_id = linked_bid["id"]
    documents = []
    if portal_bid_id:
        try:
            documents = [d for d in bid_opportunities.list_documents(
                db, portal_bid_id, _BID_COMPANY) if not d.get("superseded_at")]
        except Exception as exc:
            logger.warning("[leads] documents unavailable for lead %s: %s", lead_id, exc)

    bid_signature = {"signed": False}
    bid_signing_request = {"sent": False}
    bid_sign_link = ""
    bid_portal_account = None
    portal_card_pay_url = ""
    portal_card_pay_label = ""
    if linked_bid:
        try:
            bid_signing.ensure_schema(db)
            bid_signature = bid_signing.describe(bid_signing.latest(db, linked_bid["id"], _BID_COMPANY))
        except Exception:
            pass
        try:
            contract_signing.ensure_schema(db)
            bid_signing_request = contract_signing.describe(db, linked_bid["id"], _BID_COMPANY)
            if bid_signing_request.get("token"):
                bid_sign_link = f"https://{company()['domain']}/sign/{bid_signing_request['token']}"
        except Exception:
            pass
        try:
            bid_portal_account = portal_service.linked_client_for_bid(db, linked_bid["id"])
        except Exception:
            pass
        try:
            with db.cursor() as cur:
                cur.execute(
                    """SELECT id, invoice_number, COALESCE(amount,0)-COALESCE(amount_paid,0) AS due
                       FROM bid_invoices WHERE bid_id=%s AND company=%s AND status IN ('sent','overdue','partial')
                       ORDER BY id DESC LIMIT 1""",
                    (linked_bid["id"], _BID_COMPANY),
                )
                inv = cur.fetchone()
            if inv and float(inv.get("due") or 0) > 0:
                portal_card_pay_url = _portal_pay_link(db, linked_bid['id'], inv['id'])
                portal_card_pay_label = f"Invoice {inv.get('invoice_number') or inv['id']}"
        except Exception:
            pass

    return templates.TemplateResponse(
        request=request,
        name="lead_workspace.html",
        context={
            "user": {"email": user_email or ""},
            "lead": lead,
            "project": project,
            "activity": activity,
            "payments": payments,
            "documents": documents,
            "portal_bid_id": portal_bid_id,
            "linked_bid": linked_bid,
            "bid_signature": bid_signature,
            "bid_signing_request": bid_signing_request,
            "bid_sign_link": bid_sign_link,
            "bid_portal_account": bid_portal_account,
            "portal_card_pay_url": portal_card_pay_url,
            "portal_card_pay_label": portal_card_pay_label,
            "statuses": LEAD_STATUSES,
            "status_labels": STATUS_LABELS,
            "progress_statuses": [stage for stage in LEAD_STATUSES if stage != "lost"],
            "default_deposit": lead_deposit_cents(db, lead) / 100,
        },
    )



@app.get("/job-leads/{job_id}", response_class=HTMLResponse)
async def job_lead_workspace_page(job_id: int, request: Request, db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM job_leads WHERE id = %s;", (job_id,))
        job_lead = cur.fetchone()
    if not job_lead:
        raise HTTPException(status_code=404, detail="Permit lead not found")
    portal_bid_id = job_documents._synthetic_bid_id(db, job_id, "job_lead")
    documents = []
    if portal_bid_id:
        try:
            documents = [d for d in bid_opportunities.list_documents(db, portal_bid_id, _BID_COMPANY) if not d.get("superseded_at")]
        except Exception:
            documents = []
    bid_signature = {"signed": False}
    bid_signing_request = {"sent": False}
    bid_sign_link = ""
    bid_portal_account = None
    if portal_bid_id:
        try:
            bid_signing.ensure_schema(db)
            bid_signature = bid_signing.describe(bid_signing.latest(db, portal_bid_id, _BID_COMPANY))
        except Exception:
            pass
        try:
            contract_signing.ensure_schema(db)
            bid_signing_request = contract_signing.describe(db, portal_bid_id, _BID_COMPANY)
            if bid_signing_request.get("token"):
                bid_sign_link = f"https://{company()['domain']}/sign/{bid_signing_request['token']}"
        except Exception:
            pass
        try:
            bid_portal_account = portal_service.linked_client_for_bid(db, portal_bid_id)
        except Exception:
            pass
    return templates.TemplateResponse(request=request, name="permit_workspace.html", context={
        "user": {"email": user_email or ""}, "job_lead": job_lead, "documents": documents,
        "portal_bid_id": portal_bid_id, "bid_signature": bid_signature,
        "bid_signing_request": bid_signing_request, "bid_sign_link": bid_sign_link,
        "bid_portal_account": bid_portal_account, "request": request,
    })



@app.get("/api/job-leads/{job_id}/deposit-link")
async def job_lead_deposit_link(job_id: int, request: Request, amount: str = "", db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM job_leads WHERE id=%s;", (job_id,))
        jl = cur.fetchone()
    if not jl:
        return JSONResponse(content={"error": "Permit lead not found"}, status_code=404)
    try:
        amount_cents = int(float(amount) * 100) if str(amount).strip() else 0
    except ValueError:
        return JSONResponse(content={"error": "Invalid amount"}, status_code=400)
    if amount_cents <= 0:
        amount_cents = int(round(float(jl.get("estimated_value") or 0) * 100 * 0.30)) if jl.get("estimated_value") else 0
    if amount_cents <= 0:
        return JSONResponse(content={"error": "Enter a deposit amount first."}, status_code=400)
    pay = deposit_instructions.details(lambda k: _get_setting(db, k))
    if not pay["ready"]:
        return JSONResponse(content={"error": "No payment details saved on /settings yet."}, status_code=400)
    url = f"https://{company()['domain']}{deposit_instructions.link(job_id, kind='job_lead', amount_cents=amount_cents)}"
    return JSONResponse(content={"ok": True, "url": url, "amount_cents": amount_cents, "reference": deposit_instructions.reference(job_id, 'job_lead')})

@app.post("/api/job-leads/{job_id}/prepare-documents")
async def job_lead_prepare_documents(job_id: int, request: Request, db=Depends(get_db)):
    is_authed, _ = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM job_leads WHERE id = %s;", (job_id,))
        job_lead = cur.fetchone()
    if not job_lead:
        raise HTTPException(status_code=404, detail="Permit lead not found")
    job = lead_documents.job_for_job_lead(dict(job_lead))
    email = (job.get("contact_email") or "").strip()
    if not email or "@" not in email:
        return RedirectResponse(url=f"/job-leads/{job_id}?documents_error=" + urllib.parse.quote("Permit lead needs an owner email before documents/portal can be created")[:200], status_code=status.HTTP_303_SEE_OTHER)
    try:
        bid_id = job_documents.ensure_synthetic_bid(db, job["id"], job, source="job_lead")
        pdf_job = dict(job); pdf_job["id"] = bid_id
        sow = job_documents.generate_sow(pdf_job, lead_documents.COSTS)
        itemized = job_documents.generate_itemized_pricing(pdf_job, lead_documents.COSTS)
        owner_sig = job_documents.get_owner_signature(db, job["id"], "job_lead")
        contract = job_documents.generate_contract(pdf_job, lead_documents.COSTS, signature=owner_sig)
        sign = job_documents.create_signing_request(db, job, email, contract)
        for kind, filename, pdf in [("sow","01-Scope-of-Work.pdf",sow),("itemized","02-Itemized-Quote.pdf",itemized),("contract","03-Renovation-Agreement.pdf",contract)]:
            saved = photo_store.save(pdf, filename, key_prefix=f"bids/{bid_id}")
            bid_opportunities.add_document(db, bid_id, "construction", filename, saved["key"], url=saved.get("url"), content_type="application/pdf", bytes_count=len(pdf), uploaded_by="owner", document_type=kind, supersede=True)
        cred = job_documents.provision_portal_account(db, job)
    except Exception as exc:
        return RedirectResponse(url=f"/job-leads/{job_id}?documents_error=" + urllib.parse.quote(str(exc)[:180]), status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url=f"/job-leads/{job_id}?documents=3", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/job-leads/{job_id}/documents/{doc_id}")
async def job_lead_document_pdf(job_id: int, doc_id: int, request: Request, db=Depends(get_db)):
    is_authed, _ = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    bid_id = job_documents._synthetic_bid_id(db, job_id, "job_lead")
    if not bid_id:
        raise HTTPException(status_code=404, detail="Document not found")
    with db.cursor() as cur:
        cur.execute("SELECT filename, key FROM bid_documents WHERE id=%s AND bid_id=%s AND company=%s AND superseded_at IS NULL;", (doc_id, bid_id, _BID_COMPANY))
        doc = cur.fetchone()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    try:
        body, _content_type = photo_store.read(doc.get("key") or "")
    except Exception:
        raise HTTPException(status_code=404, detail="Document file missing")
    name = doc.get("filename") or "document.pdf"
    return Response(content=body, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="{name}"', "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})

@app.post("/api/leads/{lead_id}/prepare-documents")
async def lead_prepare_documents(lead_id: int, request: Request, db=Depends(get_db)):
    """Generate and attach SOW / quote / contract to a lead and its portal.

    Preparation only: this route sends no email, SMS or AI call. The documents
    land on the synthetic bid that already anchors the client portal, so the
    owner and the client see the same three files.
    """
    is_authed, _ = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    visibility = source_visibility_clause("l")
    with db.cursor() as cur:
        cur.execute(
            "SELECT l.* FROM leads l WHERE l.id = %s AND l.company = 'construction'"
            + visibility + ";",
            (lead_id,) + tuple(source_visibility_params()),
        )
        lead = cur.fetchone()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    try:
        result = lead_documents.attach_documents(db, lead)
    except Exception as exc:
        logger.warning("[leads] document preparation failed for lead %s: %s", lead_id, exc)
        return RedirectResponse(
            url=f"/leads/{lead_id}?documents_error=" + urllib.parse.quote(str(exc)[:200]),
            status_code=status.HTTP_303_SEE_OTHER)
    if not result.get("ok"):
        return RedirectResponse(
            url=f"/leads/{lead_id}?documents_error="
                + urllib.parse.quote(result.get("error", "Preparation failed")[:200]),
            status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(
        url=f"/leads/{lead_id}?documents=" + str(len(result.get("documents") or [])),
        status_code=status.HTTP_303_SEE_OTHER)


@app.get("/leads/{lead_id}/documents/{doc_id}")
async def lead_document_pdf(lead_id: int, doc_id: int, request: Request, db=Depends(get_db)):
    """Owner-only download of a document attached to this lead's portal bid."""
    is_authed, _ = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    bid_id = job_documents._synthetic_bid_id(db, lead_id)
    if not bid_id:
        raise HTTPException(status_code=404, detail="Document not found")
    with db.cursor() as cur:
        cur.execute(
            "SELECT filename, key FROM bid_documents "
            "WHERE id = %s AND bid_id = %s AND company = %s AND superseded_at IS NULL;",
            (doc_id, bid_id, _BID_COMPANY),
        )
        doc = cur.fetchone()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    try:
        body, _content_type = photo_store.read(doc.get("key") or "")
    except Exception:
        raise HTTPException(status_code=404, detail="Document file missing")
    name = doc.get("filename") or "document.pdf"
    return Response(content=body, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{name}"',
                             "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})


@app.get("/photo-quote", response_class=HTMLResponse)
async def photo_quote_page(request: Request):
    """Photo -> scope -> ballpark. Behind login.

    /api/vision/quote has existed since it was written but nothing in the
    templates referenced it, so it was reachable only by curl. The endpoint is
    left public on purpose -- its original design was a public upload, and
    gating it would remove a capability rather than add one.
    """
    is_authed, _ = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(request=request, name="photo_quote.html", context={})


@app.get("/skiptrace", response_class=HTMLResponse)
async def skiptrace_page(request: Request, permit_id: int = 0, db=Depends(get_db)):
    """Standalone owner-of-record lookup.

    The per-permit button on each card does the same thing, but it sits at the
    bottom of a collapsed card and was hard to find. This is one form, one URL.
    """
    is_authed, _ = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    # Addresses the permits lane already knows, so the form is a picker rather
    # than four text boxes. Populated after load by /api/skiptrace/addresses.
    with db.cursor() as cur:
        cur.execute(
            "SELECT count(*) AS c FROM job_leads "
            "WHERE NOT is_demo AND COALESCE(address,'') <> '';"
        )
        address_count = (cur.fetchone() or {}).get("c", 0)
        selected_permit_id = 0
        if permit_id > 0:
            cur.execute(
                "SELECT id FROM job_leads WHERE id = %s AND NOT is_demo "
                "AND COALESCE(address,'') <> '';",
                (permit_id,),
            )
            selected = cur.fetchone()
            selected_permit_id = int(selected["id"]) if selected else 0
    return templates.TemplateResponse(
        request=request, name="skiptrace.html",
        context={
            "address_count": address_count,
            "selected_permit_id": selected_permit_id,
        },
    )


@app.get("/inventory", response_class=HTMLResponse)
async def inventory_page(request: Request, company: str = "construction", db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    co = "construction"
    with db.cursor() as cur:
        cur.execute("SELECT * FROM supplies_inventory WHERE company = %s ORDER BY category, item_name;", (co,))
        rows = cur.fetchall()
    items = []
    for r in rows:
        qty = float(r.get("qty_on_hand") or 0)
        reorder = float(r.get("reorder_level") or 0)
        items.append({
            "id": r["id"], "item_name": r["item_name"], "category": r.get("category"),
            "qty_on_hand": qty, "unit": r.get("unit"), "reorder_level": reorder,
            "low": qty <= reorder,
        })
    return templates.TemplateResponse(request=request, name="inventory.html", context={
        "active_company": co, "items": items, "user": {"email": user_email},
    })


# --- Materials catalog (owner price book) ---------------------------------
# The supplier feeds are the destination, not the starting point: ABC Supply
# needs a credit account plus an approved enrollment, Lowe's a partner
# agreement, and Richards/Kempsville/Builders FirstSource have no feed at all.
# This page is how the price book gets real numbers before any of that lands.
# Prices are typed in dollars because that is what is printed on the receipt.


# --- Takeoffs: itemized material cost, owner's view only ---------------------
# Priced from every supplier including account-specific ones, which is the
# whole point. Everything here sits behind require_admin; the customer-facing
# half is material_picker and reads only public_ok suppliers.

@app.get("/api/takeoffs")
async def takeoffs_list(request: Request, bid_id: int = 0, db=Depends(get_db)):
    require_admin(request)
    takeoff.ensure_schema(conn=db)
    return JSONResponse(content={"sheets": takeoff.list_sheets(db, bid_id or None, _BID_COMPANY)})


@app.post("/api/takeoffs")
async def takeoff_create(request: Request, name: str = Form(...), bid_id: int = Form(0),
                         markup_pct: float = Form(0.0), notes: str = Form(""), db=Depends(get_db)):
    require_admin(request)
    takeoff.ensure_schema(conn=db)
    if not name.strip():
        raise HTTPException(status_code=400, detail="name is required")
    sid = takeoff.create_sheet(db, name, bid_id or None, markup_pct, notes, _BID_COMPANY)
    return JSONResponse(content={"id": sid})


@app.get("/api/takeoffs/{sheet_id}")
async def takeoff_get(sheet_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    takeoff.ensure_schema(conn=db)
    sheet = takeoff.get_sheet(db, sheet_id, _BID_COMPANY)
    if not sheet:
        raise HTTPException(status_code=404, detail="sheet not found")
    return JSONResponse(content={"sheet": {k: str(v) if hasattr(v, "isoformat") else v
                                           for k, v in sheet.items() if k != "lines"},
                                 "lines": [{k: str(v) if hasattr(v, "isoformat") else v
                                            for k, v in l.items()} for l in sheet["lines"]],
                                 "totals": takeoff.totals(sheet)})


@app.post("/api/takeoffs/{sheet_id}/lines")
async def takeoff_add_line(sheet_id: int, request: Request, description: str = Form(""),
                           qty: float = Form(1.0), item_number: str = Form(""),
                           uom: str = Form("each"), supplier: str = Form(""),
                           group_name: str = Form("other"), note: str = Form(""),
                           lookup: str = Form("0"), db=Depends(get_db)):
    """Add a line. lookup=1 fills the unit cost from the private price book."""
    require_admin(request)
    takeoff.ensure_schema(conn=db)
    if not takeoff.get_sheet(db, sheet_id, _BID_COMPANY):
        raise HTTPException(status_code=404, detail="sheet not found")
    cents, sup = 0, supplier
    if lookup.lower() in ("1", "true", "yes") and item_number.strip():
        hit = takeoff.cost_lookup(db, [item_number.strip()], _BID_COMPANY).get(item_number.strip())
        if hit:
            cents, sup = hit["unit_cost_cents"], hit["supplier"]
    lid = takeoff.add_line(db, sheet_id, description, qty, item_number, uom,
                           cents, sup, "book" if cents else "unknown", group_name, note)
    return JSONResponse(content={"id": lid, "unit_cost_cents": cents, "supplier": sup})


@app.delete("/api/takeoffs/{sheet_id}/lines/{line_id}")
async def takeoff_delete_line(sheet_id: int, line_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    takeoff.ensure_schema(conn=db)
    return JSONResponse(content={"ok": takeoff.delete_line(db, line_id, sheet_id)})


@app.get("/api/takeoffs/{sheet_id}/export.csv")
async def takeoff_export(sheet_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    takeoff.ensure_schema(conn=db)
    sheet = takeoff.get_sheet(db, sheet_id, _BID_COMPANY)
    if not sheet:
        raise HTTPException(status_code=404, detail="sheet not found")
    csv_text = takeoff.accounting_csv(sheet)
    return Response(content=csv_text, media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="takeoff-{sheet_id}.csv"'})


# --- Books: double-entry reporting and the queue that keeps it honest -------
# Everything here is read-only except the repair actions. The numbers come
# from ledger.py, which enforces that debits equal credits.

@app.get("/books", response_class=HTMLResponse)
async def books_page(request: Request, as_of: str = "", db=Depends(get_db)):
    """Trial balance, balance sheet, income statement and per-job P&L."""
    require_admin(request)
    ledger_sync.ensure_schema(db)
    tb = ledger.trial_balance(db, as_of=as_of or None, company=_BID_COMPANY)
    bs = ledger.balance_sheet(db, as_of=as_of or None, company=_BID_COMPANY)
    ist = ledger.income_statement(db, company=_BID_COMPANY)
    tax_years = _books_tax_years(db)
    return templates.TemplateResponse(
        request=request, name="books.html",
        context={"tb": tb, "bs": bs, "is": ist,
                 "jobs": ledger.job_pnl(db, company=_BID_COMPANY),
                 "accounts": ledger.accounts_with_balances(db, as_of=as_of or None,
                                                           company=_BID_COMPANY),
                 "entries": ledger.entries(db, 25, company=_BID_COMPANY),
                 "pending": ledger_sync.pending(db, company=_BID_COMPANY),
                 "legacy_unposted": [],
                 "tax_years": tax_years,
                 "tax_year": date.today().year,
                 "error": request.query_params.get("error", ""),
                 "notice": (request.query_params.get("saved", "")
                            or request.query_params.get("updated", "")
                            or request.query_params.get("reversed", "")
                            or request.query_params.get("deleted", "")),
                 "notice_action": ("saved" if request.query_params.get("saved")
                                   else "updated" if request.query_params.get("updated")
                                   else "reversed" if request.query_params.get("reversed")
                                   else "deleted" if request.query_params.get("deleted")
                                   else ""),
                 "as_of": as_of, "today": date.today()})


def _books_tax_years(db) -> list[int]:
    """Years that actually have posted activity, plus the current year."""
    with db.cursor() as cur:
        cur.execute("""
            SELECT DISTINCT EXTRACT(YEAR FROM e.entry_date)::int AS y
            FROM ledger_entries e
            WHERE e.company = %s
              AND EXISTS (SELECT 1 FROM ledger_lines l WHERE l.entry_id = e.id)
            ORDER BY y DESC
        """, (_BID_COMPANY,))
        years = [int(r["y"]) for r in cur.fetchall() if r["y"] is not None]
    current = date.today().year
    if current not in years:
        years.insert(0, current)
    return years


def _book_money_input(cents) -> str:
    return f"{(int(cents or 0) / 100):.2f}" if cents else ""


def _book_lines_for_editor(lines) -> list[dict]:
    """Normalise DB rows or submitted form lines for the entry form."""
    out = []
    for line in lines or []:
        if "account_code" in line:
            out.append({
                "account": line.get("account_code") or "",
                "description": line.get("description") or "",
                "debit": _book_money_input(line.get("debit_cents")),
                "credit": _book_money_input(line.get("credit_cents")),
                "bid_id": line.get("bid_id") or "",
            })
        else:
            out.append({
                "account": line.get("account") or "",
                "description": line.get("description") or "",
                "debit": str(line.get("debit") or ""),
                "credit": str(line.get("credit") or ""),
                "bid_id": line.get("bid_id") or "",
            })
    return out


def _book_form_rows(form) -> list[dict]:
    """Read the repeated line rows without judging them (for redisplay)."""
    accounts = form.getlist("account")
    descriptions = form.getlist("description")
    debits = form.getlist("debit")
    credits = form.getlist("credit")
    bid_ids = form.getlist("bid_id")
    rows = []
    for i, account in enumerate(accounts):
        description = str(descriptions[i] if i < len(descriptions) else "").strip()
        debit = str(debits[i] if i < len(debits) else "").strip()
        credit = str(credits[i] if i < len(credits) else "").strip()
        bid_id = str(bid_ids[i] if i < len(bid_ids) else "").strip()
        if not (str(account).strip() or description or debit or credit):
            continue
        rows.append({"account": str(account).strip(), "description": description,
                     "debit": debit, "credit": credit, "bid_id": bid_id or None})
    return rows


def _book_lines_from_form(form) -> list[dict]:
    """Validate the repeated line rows. Empty rows are ignored, not saved."""
    lines = _book_form_rows(form)
    for i, line in enumerate(lines):
        if not line["account"]:
            raise ledger.LedgerError(f"Line {i + 1}: choose an account.")
        if not line["debit"] and not line["credit"]:
            raise ledger.LedgerError(f"Line {i + 1}: enter a debit or a credit.")
    if not lines:
        raise ledger.LedgerError("Add at least one line.")
    return lines


def _book_entry_date(raw) -> date:
    text = str(raw or "").strip()
    if not text:
        raise ledger.LedgerError("Entry date is required.")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ledger.LedgerError("Entry date is not a valid date.") from None


def _book_entry_response(request: Request, *, entry=None, lines=None, entry_date=None,
                         memo: str = "", error: str = "", status_code: int = 200):
    if not lines:
        lines = (_book_lines_for_editor(entry.get("lines")) if entry and entry.get("lines") else
                 [{"account": "1010", "description": "", "debit": "", "credit": "", "bid_id": ""},
                  {"account": "4010", "description": "", "debit": "", "credit": "", "bid_id": ""}])
    if entry_date is None:
        entry_date = (entry["entry_date"].isoformat() if entry and entry.get("entry_date")
                      else date.today().isoformat())
    if not memo and entry:
        memo = entry.get("memo") or ""
    action = f"/books/entry/{entry['id']}/edit" if entry else "/books/entry/new"
    return templates.TemplateResponse(
        request=request, name="book_entry_form.html",
        context={"entry": entry, "lines": lines, "entry_date": entry_date,
                 "memo": memo, "action": action, "accounts": ledger.CHART,
                 "error": error, "today": date.today()},
        status_code=status_code)


@app.get("/books/entry/new", response_class=HTMLResponse)
async def books_entry_new(request: Request, db=Depends(get_db)):
    require_admin(request)
    ledger_sync.ensure_schema(db)
    return _book_entry_response(request)


@app.post("/books/entry/new")
async def books_entry_new_post(request: Request, db=Depends(get_db)):
    require_admin(request)
    ledger_sync.ensure_schema(db)
    form = await request.form()
    try:
        lines = _book_lines_from_form(form)
        result = ledger.post(
            db, lines, entry_date=_book_entry_date(form.get("entry_date")),
            memo=str(form.get("memo") or ""), source_type="manual_entry",
            company=_BID_COMPANY)
    except (ledger.LedgerError, ValueError) as exc:
        return _book_entry_response(
            request, lines=_book_lines_for_editor(_book_form_rows(form)),
            entry_date=form.get("entry_date"), memo=str(form.get("memo") or ""),
            error=str(exc), status_code=400)
    return RedirectResponse(url=f"/books?saved={result['entry_id']}",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.get("/books/entry/{entry_id}/edit", response_class=HTMLResponse)
async def books_entry_edit(entry_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    ledger_sync.ensure_schema(db)
    entry = ledger.get_entry(db, entry_id, company=_BID_COMPANY)
    if not entry:
        raise HTTPException(status_code=404, detail="Entry not found")
    return _book_entry_response(request, entry=entry)


@app.post("/books/entry/{entry_id}/edit")
async def books_entry_edit_post(entry_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    ledger_sync.ensure_schema(db)
    entry = ledger.get_entry(db, entry_id, company=_BID_COMPANY)
    if not entry:
        raise HTTPException(status_code=404, detail="Entry not found")
    form = await request.form()
    try:
        lines = _book_lines_from_form(form)
        ledger.update_entry(
            db, entry_id, lines,
            entry_date=_book_entry_date(form.get("entry_date")),
            memo=str(form.get("memo") or ""), company=_BID_COMPANY)
    except (ledger.LedgerError, ValueError) as exc:
        return _book_entry_response(
            request, entry=entry, lines=_book_lines_for_editor(_book_form_rows(form)),
            entry_date=form.get("entry_date"), memo=str(form.get("memo") or ""),
            error=str(exc), status_code=400)
    return RedirectResponse(url=f"/books?updated={entry_id}",
                            status_code=status.HTTP_303_SEE_OTHER)


def _book_tax_year(raw) -> int:
    try:
        year = int(raw or 0)
    except (TypeError, ValueError):
        year = 0
    return year if 2000 <= year <= 2100 else date.today().year


def _book_tax_package(db, raw_year):
    year = _book_tax_year(raw_year)
    rows = tax_export.summary_rows(db, year, company=_BID_COMPANY)
    detail = tax_export.detail_rows(db, year, company=_BID_COMPANY)
    return year, rows, detail


@app.get("/books/tax-export.zip")
async def books_tax_export_zip(request: Request, year: int = 0, db=Depends(get_db)):
    require_admin(request)
    ledger_sync.ensure_schema(db)
    tax_year, rows, detail = _book_tax_package(db, year)
    payload = tax_export.package_zip(rows, detail, tax_year)
    return Response(content=payload, media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="buildstack-{tax_year}-tax-package.zip"'})


@app.get("/books/tax-export.csv")
async def books_tax_export_csv(request: Request, year: int = 0, db=Depends(get_db)):
    require_admin(request)
    ledger_sync.ensure_schema(db)
    tax_year, rows, _detail = _book_tax_package(db, year)
    return Response(content=tax_export.summary_csv(rows, tax_year), media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="buildstack-{tax_year}-schedule-c.csv"'})


@app.get("/books/tax-export-detail.csv")
async def books_tax_export_detail_csv(request: Request, year: int = 0, db=Depends(get_db)):
    require_admin(request)
    ledger_sync.ensure_schema(db)
    tax_year, _rows, detail = _book_tax_package(db, year)
    return Response(content=tax_export.detail_csv(detail, tax_year), media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="buildstack-{tax_year}-ledger-detail.csv"'})


@app.get("/books/tax-export.pdf")
async def books_tax_export_pdf(request: Request, year: int = 0, db=Depends(get_db)):
    require_admin(request)
    ledger_sync.ensure_schema(db)
    tax_year, rows, detail = _book_tax_package(db, year)
    payload = tax_export.package_pdf(rows, detail, tax_year)
    return Response(content=payload, media_type="application/pdf", headers={
        "Content-Disposition": f'inline; filename="buildstack-{tax_year}-tax-package.pdf"'})


@app.post("/books/retry")
async def books_retry(request: Request, db=Depends(get_db)):
    """Re-attempt every queued posting. Idempotent, so safe to press twice."""
    require_admin(request)
    ledger_sync.ensure_schema(db)
    result = ledger_sync.retry_all(db, company=_BID_COMPANY)
    back = request.headers.get("referer") or "/books"
    return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)


@app.post("/books/rebuild")
async def books_rebuild(request: Request, db=Depends(get_db)):
    """Post every invoice, cost, payment and payroll run that is missing.

    The queue only retries what managed to record itself as failed. This is the
    repair for the other case: a posting that died before it could queue, which
    left the books short while /books still said they were clean. Idempotent on
    every source record, so pressing it more than once never double counts.
    """
    require_admin(request)
    ledger_sync.ensure_schema(db)
    result = ledger_sync.rebuild(db, company=_BID_COMPANY)
    if request.headers.get("accept", "").startswith("application/json"):
        return JSONResponse(content=result.as_dict())
    back = request.headers.get("referer") or "/books"
    sep = "&" if "?" in back else "?"
    return RedirectResponse(
        url=f"{back}{sep}rebuilt={result.posted}&queued={result.queued}",
        status_code=status.HTTP_303_SEE_OTHER)


@app.post("/books/entry/{entry_id}/reverse")
async def books_reverse_entry(entry_id: int, request: Request, db=Depends(get_db)):
    """Reverse a wrong/test entry. Append-only correction (never edits the original)."""
    require_admin(request)
    try:
        ledger.reverse_entry(db, entry_id, memo="Reversal — corrected on Books page", company=_BID_COMPANY)
        db.commit()
    except Exception as exc:
        logger.warning("reverse entry failed for %s: %s", entry_id, exc)
        return RedirectResponse(url="/books?error=" + urllib.parse.quote(str(exc)[:160]),
                                status_code=status.HTTP_303_SEE_OTHER)
    back = request.headers.get("referer") or "/books"
    sep = "&" if "?" in back else "?"
    return RedirectResponse(url=f"{back}{sep}reversed={entry_id}",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/books/entry/{entry_id}/delete")
async def books_delete_entry(entry_id: int, request: Request, db=Depends(get_db)):
    """Delete a junk/test entry and its lines. Admin-only cleanup tool."""
    require_admin(request)
    try:
        with db.cursor() as cur:
            cur.execute("DELETE FROM ledger_lines WHERE entry_id = %s AND EXISTS (SELECT 1 FROM ledger_entries e WHERE e.id = %s AND e.company = %s)", (entry_id, entry_id, _BID_COMPANY))
            cur.execute("DELETE FROM ledger_entries WHERE id = %s AND company = %s RETURNING id", (entry_id, _BID_COMPANY))
            row = cur.fetchone()
        if not row:
            return RedirectResponse(url="/books?error=" + urllib.parse.quote("Entry not found"),
                                    status_code=status.HTTP_303_SEE_OTHER)
        db.commit()
    except Exception as exc:
        logger.warning("delete entry failed for %s: %s", entry_id, exc)
        return RedirectResponse(url="/books?error=" + urllib.parse.quote(str(exc)[:160]),
                                status_code=status.HTTP_303_SEE_OTHER)
    back = request.headers.get("referer") or "/books"
    sep = "&" if "?" in back else "?"
    return RedirectResponse(url=f"{back}{sep}deleted={entry_id}",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.get("/books/jobs/{bid_id}", response_class=HTMLResponse)
async def books_job_sheet(bid_id: int, request: Request, db=Depends(get_db)):
    """One job's cost sheet: contract, budget vs actual, change orders, books."""
    require_admin(request)
    sheet = job_costing.cost_sheet(db, bid_id, _BID_COMPANY)
    if not sheet:
        raise HTTPException(status_code=404, detail="Job not found")
    return templates.TemplateResponse(
        request=request, name="job_cost_sheet.html",
        context={"job": sheet, "bid": sheet["bid"], "project": sheet["project"],
                 "co_categories": bid_costing.COST_CATEGORIES,
                 "saved": request.query_params.get("saved", ""),
                 "error": request.query_params.get("error", "")})


@app.post("/books/jobs/{bid_id}/expense")
async def books_job_expense(bid_id: int, request: Request,
                            category: str = Form("material"), vendor: str = Form(""),
                            description: str = Form(""), amount: str = Form(""),
                            incurred_on: str = Form(""), receipt: UploadFile | None = File(None),
                            db=Depends(get_db)):
    """Log a direct job cost, with the receipt photo attached to the line."""
    require_admin(request)
    back = f"/books/jobs/{bid_id}"
    try:
        amount_f = round(float((amount or "").replace("$", "").replace(",", "")), 2)
    except ValueError:
        return RedirectResponse(url=back + "?error=Amount+must+be+a+number",
                                status_code=status.HTTP_303_SEE_OTHER)
    if amount_f <= 0:
        return RedirectResponse(url=back + "?error=Amount+must+be+more+than+zero",
                                status_code=status.HTTP_303_SEE_OTHER)
    if category not in bid_costing.COST_CATEGORIES:
        category = "other"
    key = url = ""
    if receipt is not None and getattr(receipt, "filename", ""):
        try:
            data = await receipt.read()
            if data:
                key = photo_store.save(data, receipt.filename,
                                       key_prefix=f"receipts/bid-{bid_id}")
                url = photo_store.url_for(key)
        except Exception as exc:
            logger.warning("receipt upload failed for bid %s: %s", bid_id, exc)
            return RedirectResponse(url=back + "?error=Receipt+upload+failed",
                                    status_code=status.HTTP_303_SEE_OTHER)
    try:
        line_id = bid_costing.add_cost_line(
            db, bid_id, category=category,
            description=(description or vendor or "Job expense"),
            vendor=vendor, actual=amount_f, estimated=None,
            incurred_on=(incurred_on or None), receipt_key=key, receipt_url=url,
            company=_BID_COMPANY)
        ledger_sync.ensure_schema(db)
        ledger_sync.sync_cost_line(db, line_id, _BID_COMPANY)
    except Exception as exc:
        logger.warning("job expense failed for bid %s: %s", bid_id, exc)
        return RedirectResponse(url=back + "?error=" + urllib.parse.quote(str(exc)[:160]),
                                status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url=back + "?saved=expense", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/change-orders")
async def change_order_create(bid_id: int, request: Request, title: str = Form(""),
                              description: str = Form(""), amount: str = Form("0"),
                              cost_amount: str = Form("0"), schedule_days: str = Form("0"),
                              requested_by: str = Form(""), db=Depends(get_db)):
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    try:
        co = change_orders.create(
            db, bid_id, title=title, description=description, amount=amount,
            cost_amount=cost_amount, schedule_days=int(schedule_days or 0),
            requested_by=requested_by, company=_BID_COMPANY)
    except (ValueError, TypeError) as exc:
        return RedirectResponse(
            url=f"/books/jobs/{bid_id}?error=" + urllib.parse.quote(str(exc)[:160]),
            status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url=f"/books/jobs/{bid_id}?saved={co['number']}",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/change-orders/{co_id}/status")
async def change_order_status(co_id: int, request: Request, status: str = Form("sent"),
                              signature_name: str = Form(""), db=Depends(get_db)):
    require_admin(request)
    co = change_orders.get(db, co_id, _BID_COMPANY)
    if not co:
        raise HTTPException(status_code=404, detail="Change order not found")
    back = f"/books/jobs/{co['bid_id']}"
    try:
        change_orders.set_status(
            db, co_id, status, actor=admin_email(),
            signature_name=signature_name, company=_BID_COMPANY)
    except Exception as exc:
        return RedirectResponse(url=back + "?error=" + urllib.parse.quote(str(exc)[:160]),
                                status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url=back + "?saved=change-order", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/change-orders/{co_id}.pdf")
async def change_order_pdf(co_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    co = change_orders.get(db, co_id, _BID_COMPANY)
    if not co:
        raise HTTPException(status_code=404, detail="Change order not found")
    bid = bid_opportunities.get_bid(db, co["bid_id"], _BID_COMPANY)
    pdf = change_orders.build_pdf(co, bid or {})
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition":
                             f'inline; filename="{co["number"]}.pdf"',
                             "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})


@app.get("/letters", response_class=HTMLResponse)
async def letters_page(request: Request, db=Depends(get_db)):
    """Printed letter batches, and the "I delivered these" button.

    Printing is free, postage is not, and the walk is the owner's. So the page
    only records what was printed; the letter touch is written when the owner
    confirms the batch was actually delivered.
    """
    require_admin(request)
    letter_batches.ensure_schema(db)
    batches = letter_batches.list_batches(db, _BID_COMPANY)
    pending = [b for b in batches if int(b["delivered_count"] or 0) < int(b["item_count"] or 0)]
    total_delivered = sum(int(b["delivered_count"] or 0) for b in batches)
    return templates.TemplateResponse(
        request=request, name="letters.html",
        context={"batches": batches, "pending_count": len(pending),
                 "total_delivered": total_delivered,
                 "pending_letters": sum(int(b["item_count"] or 0) - int(b["delivered_count"] or 0)
                                        for b in pending),
                 "today": date.today()})


@app.post("/letters/{batch_id}/delivered")
async def letters_delivered(batch_id: int, request: Request, db=Depends(get_db)):
    """The owner says the batch reached the doors: record the touches."""
    require_admin(request)
    result = letter_batches.mark_delivered(db, batch_id, _BID_COMPANY)
    back = (request.headers.get("referer") or "/letters").split("?")[0]
    if not result.get("ok"):
        sep = "&" if "?" in back else "?"
        return RedirectResponse(url=f"{back}{sep}error={urllib.parse.quote(result.get('error', 'failed'))}",
                                status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(
        url=f"{back}?delivered={result['recorded']}"
            + (f"&failed={result['failed']}" if result.get("failed") else ""),
        status_code=status.HTTP_303_SEE_OTHER)


@app.post("/letters/{batch_id}/delete")
async def letters_delete(batch_id: int, request: Request, db=Depends(get_db)):
    """Remove a mis-printed batch. Refused once any letter is marked delivered."""
    require_admin(request)
    result = letter_batches.delete_batch(db, batch_id, _BID_COMPANY)
    back = (request.headers.get("referer") or "/letters").split("?")[0]
    if not result.get("ok"):
        sep = "&" if "?" in back else "?"
        return RedirectResponse(url=f"{back}{sep}error={urllib.parse.quote(result.get('error', 'failed'))}",
                                status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)


@app.post("/books/expense")
async def books_expense(request: Request, amount: str = Form(...), account: str = Form("6010"),
                        description: str = Form(...), when: str = Form(...),
                        db=Depends(get_db)):
    """Post one evidenced historical/operating expense with its actual date."""
    require_admin(request)
    ledger_sync.ensure_schema(db)
    try:
        result = ledger_bridge.record_operating_expense(
            db, account, amount, description.strip(), when=when, company=_BID_COMPANY)
        if not result.get("posted") and result.get("reason") != "already posted":
            raise HTTPException(status_code=400, detail=result.get("reason", "Expense was not posted"))
    except (ValueError, ledger.LedgerError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return RedirectResponse(url="/books", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/books/open")
async def books_open(request: Request, cash: str = Form(...), when: str = Form(""),
                     db=Depends(get_db)):
    """Post opening balances so the books start from a known position."""
    require_admin(request)
    ledger_sync.ensure_schema(db)
    try:
        ledger.open_books(db, float(cash.replace("$", "").replace(",", "")),
                          when=when or None, company=_BID_COMPANY)
    except ValueError:
        raise HTTPException(status_code=400, detail="Enter the opening cash amount.")
    except ledger.LedgerError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return RedirectResponse(url="/books", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/books/repair")
async def books_repair_bid(bid_id: int, request: Request, db=Depends(get_db)):
    """Re-post everything on one job. For when a posting failed and was queued."""
    require_admin(request)
    ledger_sync.ensure_schema(db)
    result = ledger_sync.sync_all_for_bid(db, bid_id, company=_BID_COMPANY)
    if request.headers.get("accept", "").startswith("application/json"):
        return JSONResponse(content=result.as_dict())
    return RedirectResponse(url="/books", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/api/bids/{bid_id}/invoices")
async def bid_invoices(bid_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    return JSONResponse(content={"invoices": bid_costing.list_invoices(db, bid_id, _BID_COMPANY),
                                 "summary": bid_costing.invoice_summary(db, bid_id, _BID_COMPANY)})


@app.post("/api/bids/{bid_id}/invoices")
async def bid_invoice_create(bid_id: int, request: Request, amount: str = Form(...),
                             description: str = Form(""), due_date: str = Form(""),
                             issue: int = Form(0), back: str = Form(""),
                             db=Depends(get_db)):
    """Raise an invoice. Posting to the ledger happens after the write and is
    queued rather than allowed to block the owner from billing a job."""
    require_admin(request)
    desc = (description or "").strip()
    target = back if back.startswith("/bids/") else f"/bids/{bid_id}"
    # A second click on "Raise custom invoice" used to create a second draft for
    # the same money, which then showed up in Billed forever. Refuse an exact
    # repeat (same amount, same description) while it is still live; void it
    # first or change the description if it really is a separate bill.
    if desc:
        try:
            wanted = float(str(amount).replace("$", "").replace(",", "").strip())
        except (TypeError, ValueError):
            wanted = None
        if wanted:
            for inv in bid_costing.list_invoices(db, bid_id, _BID_COMPANY):
                if inv.get("status") == "void":
                    continue
                same_amount = abs(float(inv.get("amount") or 0) - wanted) < 0.01
                same_desc = (inv.get("description") or "").strip().lower() == desc.lower()
                if same_amount and same_desc:
                    msg = (f"{inv.get('invoice_number') or 'An invoice'} already bills "
                           f"${wanted:,.2f} for \u201c{desc}\u201d. Void that one first if it "
                           "is wrong, or give this invoice a different description.")
                    return RedirectResponse(url=f"{target}?error={urllib.parse.quote(msg)}",
                                            status_code=status.HTTP_303_SEE_OTHER)
    try:
        inv = bid_costing.create_invoice(db, bid_id, amount, _BID_COMPANY, description,
                                         due_date=due_date)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    ledger_sync.ensure_schema(db)
    sync = ledger_sync.Sync()
    if issue:
        bid_costing.set_invoice_status(db, inv["id"], "sent", _BID_COMPANY)
        sync = ledger_sync.sync_invoice(db, inv["id"], _BID_COMPANY)

    # Push the invoice to Zoho Books so the site and Zoho Books stay in step.
    # Idempotent: if a zoho_invoice_id is already stored, nothing is re-created.
    try:
        full_inv = None
        for i in bid_costing.list_invoices(db, bid_id, _BID_COMPANY):
            if i["id"] == inv["id"]:
                full_inv = i
                break
        if full_inv:
            bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
            zoho_books_sync.push_invoice_to_zoho(db, bid_id, {**full_inv, "bid": bid or {}})
    except Exception as e:
        print(f"[zoho_books_sync] invoice push failed for bid {bid_id}: {e}", flush=True)

    if back.startswith("/bids/"):
        return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url=f"/bids?invoiced={inv['id']}", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/invoices/{invoice_id}/status")
async def bid_invoice_status(bid_id: int, invoice_id: int, request: Request,
                             new_status: str = Form(..., alias="status"),
                             collected: str = Form(""),
                             back: str = Form(""), db=Depends(get_db)):
    # The form field is ``status``, but the parameter cannot be called that:
    # a parameter named ``status`` shadows fastapi.status and the redirect below
    # raised "'str' object has no attribute 'HTTP_303_SEE_OTHER'".
    require_admin(request)
    if not bid_costing.set_invoice_status(db, invoice_id, new_status, _BID_COMPANY,
                                          collected or None):
        raise HTTPException(status_code=404, detail="Invoice not found")
    ledger_sync.ensure_schema(db)
    ledger_sync.sync_invoice_status(db, invoice_id, _BID_COMPANY)
    if back.startswith("/bids/"):
        return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url="/books", status_code=status.HTTP_303_SEE_OTHER)


# --- Bid invoicing: the 30 / 40 / 30 payment schedule ------------------------
# Deposit (30%) is handled by bid_deposit. These two raise the progress (40%)
# and final (30%) invoices, and the pay endpoint records money collected against
# any invoice. Each is idempotent: a kind that already has a live invoice is a
# no-op redirect rather than a duplicate bill.


def _contract_amount(bid: dict) -> float:
    try:
        return float(bid.get("contract_value") or bid.get("bid_amount") or 0)
    except (TypeError, ValueError):
        return 0.0


def _billed_excluding_void(conn, bid_id: int) -> float:
    total = 0.0
    for inv in bid_costing.list_invoices(conn, bid_id, _BID_COMPANY):
        # Match invoice_summary: drafts have never been sent so they cannot be
        # part of what the customer owes, and counting them made a duplicated
        # custom invoice look like a real receivable.
        if inv.get("status") not in ("void", "draft"):
            total += float(inv.get("amount") or 0)
    return total


@app.post("/api/bids/{bid_id}/invoices/progress")
async def bid_invoice_progress(bid_id: int, request: Request, db=Depends(get_db)):
    """Raise the 40% progress invoice (rough-in, drywall, substrate complete)."""
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    contract = _contract_amount(bid)
    if contract <= 0:
        raise HTTPException(status_code=400, detail="Set the bid amount before billing progress.")
    for inv in bid_costing.list_invoices(db, bid_id, _BID_COMPANY):
        if inv.get("kind") == "progress" and inv.get("status") != "void":
            return RedirectResponse(url=f"/bids/{bid_id}", status_code=status.HTTP_303_SEE_OTHER)
    amount = round(contract * bid_package_pdf.PROGRESS_PCT / 100.0, 2)
    try:
        inv = bid_costing.create_invoice(
            db, bid_id, amount, _BID_COMPANY,
            description=(f"{bid_package_pdf.PROGRESS_PCT}% progress invoice — "
                         "rough-in, drywall and substrate complete"),
            kind="progress",
        )
    except UniqueViolation:
        # Concurrent double-click: the unique index on (bid_id, kind) for live
        # invoices caught the race. Treat it the same as the pre-check above.
        return RedirectResponse(url=f"/bids/{bid_id}", status_code=status.HTTP_303_SEE_OTHER)
    bid_costing.set_invoice_status(db, inv["id"], "sent", _BID_COMPANY)
    ledger_sync.ensure_schema(db)
    ledger_sync.sync_invoice(db, inv["id"], _BID_COMPANY)
    return RedirectResponse(url=f"/bids/{bid_id}", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/invoices/final")
async def bid_invoice_final(bid_id: int, request: Request, db=Depends(get_db)):
    """Raise the 30% final invoice (due on final walkthrough and acceptance)."""
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    contract = _contract_amount(bid)
    if contract <= 0:
        raise HTTPException(status_code=400, detail="Set the bid amount before billing final.")
    # Approved change orders have already posted their amount as revenue at
    # approval time and also bumped contract_value, so subtract them here to
    # avoid billing the same money twice (once as CO revenue, once via final).
    co_total = float(change_orders.approved_total(db, bid_id, _BID_COMPANY))
    remaining = round(max(0.0, contract - _billed_excluding_void(db, bid_id) - co_total), 2)
    if remaining <= 0:
        raise HTTPException(status_code=400, detail="Everything on this bid is already billed.")
    for inv in bid_costing.list_invoices(db, bid_id, _BID_COMPANY):
        if inv.get("kind") == "final" and inv.get("status") != "void":
            return RedirectResponse(url=f"/bids/{bid_id}", status_code=status.HTTP_303_SEE_OTHER)
    try:
        inv = bid_costing.create_invoice(
            db, bid_id, remaining, _BID_COMPANY,
            description=(f"{bid_package_pdf.FINAL_PCT}% final invoice — "
                         "due on final walkthrough and acceptance"),
            kind="final",
        )
    except UniqueViolation:
        # Concurrent double-click: the unique index on (bid_id, kind) caught it.
        return RedirectResponse(url=f"/bids/{bid_id}", status_code=status.HTTP_303_SEE_OTHER)
    bid_costing.set_invoice_status(db, inv["id"], "sent", _BID_COMPANY)
    ledger_sync.ensure_schema(db)
    ledger_sync.sync_invoice(db, inv["id"], _BID_COMPANY)
    return RedirectResponse(url=f"/bids/{bid_id}", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/invoices/{invoice_id}/pay")
async def bid_invoice_pay(bid_id: int, invoice_id: int, request: Request,
                          amount: str = Form(""), method: str = Form("ach"),
                          db=Depends(get_db)):
    """Record money collected against an invoice and post it to the books."""
    require_admin(request)
    inv = None
    for i in bid_costing.list_invoices(db, bid_id, _BID_COMPANY):
        if i["id"] == invoice_id:
            inv = i
            break
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found")
    inv_amt = float(inv.get("amount") or 0)
    try:
        pay = max(0.0, min(float(amount or inv_amt), inv_amt))
    except (TypeError, ValueError):
        pay = inv_amt
    if pay <= 0:
        pay = inv_amt
    new_status = "paid" if pay >= inv_amt else "partial"
    bid_costing.set_invoice_status(db, invoice_id, new_status, _BID_COMPANY, pay)
    ledger_sync.ensure_schema(db)
    ledger_sync.sync_invoice_status(db, invoice_id, _BID_COMPANY)

    # Record the payment in Zoho Books so Zoho Books shows the same paid status.
    try:
        zoho_books_sync.record_payment_in_zoho(db, inv, pay, method)
    except Exception as e:
        print(f"[zoho_books_sync] payment push failed for invoice {invoice_id}: {e}", flush=True)

    return RedirectResponse(url=f"/bids/{bid_id}", status_code=status.HTTP_303_SEE_OTHER)


# --- Bid documents: SOW / itemized / contract as web PDFs ---------------------
# The CLI script in build_bid_documents.py builds all three. These routes expose
# the same documents so the owner can download them from the bid card, with
# walkthrough photos embedded in the SOW and contract.


def _project_photo_paths(db, bid_id: int) -> list:
    """Local temp file paths for the walkthrough photos on this bid's project."""
    import tempfile
    project = bid_costing.open_job_for_bid(db, bid_id, _BID_COMPANY)
    if not project:
        return []
    with db.cursor() as cur:
        cur.execute("SELECT filename, caption FROM job_photos WHERE project_id = %s "
                    "ORDER BY created_at DESC", (project["id"],))
        rows = cur.fetchall()
    paths = []
    tmpdir = tempfile.mkdtemp(prefix=f"buildstack-bid-{bid_id}-")
    for i, r in enumerate(rows):
        try:
            body, content_type = photo_store.read(r["filename"])
        except (FileNotFoundError, Exception):
            continue
        ext = os.path.splitext(r["filename"] or "")[1] or ".jpg"
        path = os.path.join(tmpdir, f"photo-{i:03d}{ext}")
        with open(path, "wb") as fh:
            fh.write(body)
        paths.append((path, r["caption"] or f"Walkthrough photo {i + 1}"))
    return paths


def _bid_drawing_paths(db, bid_id: int, limit: int = 12) -> list:
    """Uploaded plan/drawing images for a bid, as temp files for the PDFs.

    Until now the documents only carried job_photos, which require an open job
    card, so a bid with drawings attached produced a scope of work with no
    drawings at all. Images are embedded; a PDF drawing cannot be embedded by
    fpdf, so those are skipped here (they are still listed on the bid card).
    """
    import tempfile
    try:
        bid_opportunities.ensure_schema(db)
        docs = bid_opportunities.list_documents(db, bid_id, _BID_COMPANY)
    except Exception:
        return []
    wanted = []
    for d in docs:
        if d.get("superseded_at"):
            continue
        kind = str(d.get("document_type") or "").lower()
        ctype = str(d.get("content_type") or "").lower()
        if kind in ("plans", "drawing", "drawings") and ctype.startswith("image/"):
            wanted.append(d)
    if not wanted:
        return []
    tmpdir = tempfile.mkdtemp(prefix=f"buildstack-drawings-{bid_id}-")
    paths = []
    for i, d in enumerate(wanted[:limit]):
        try:
            body, _ctype = photo_store.read(d.get("key") or "")
        except Exception:
            continue
        ext = os.path.splitext(d.get("filename") or "")[1] or ".png"
        path = os.path.join(tmpdir, f"drawing-{i:03d}{ext}")
        with open(path, "wb") as fh:
            fh.write(body)
        paths.append((path, f"Drawing: {d.get('filename') or f'sheet {i + 1}'}"))
    return paths


@app.get("/bids/{bid_id}/sow.pdf")
async def bid_sow_pdf(bid_id: int, request: Request, db=Depends(get_db)):
    """Scope of Work PDF, with walkthrough photos and drawings embedded."""
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    try:
        bid_costing.ensure_accounting_schema(db)
        costs = bid_costing.cost_lines(db, bid_id, _BID_COMPANY)
    except Exception:
        costs = []
    photos = _project_photo_paths(db, bid_id) + _bid_drawing_paths(db, bid_id)
    pdf = build_bid_documents.build_scope_of_work(dict(bid), costs, [p for p, _ in photos])
    name = f"BuildStack-SOW-Bid-{bid_id}.pdf"
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{name}"',
                             "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})


@app.get("/bids/{bid_id}/itemized.pdf")
async def bid_itemized_pdf(bid_id: int, request: Request, db=Depends(get_db)):
    """Itemized Pricing PDF: every line in job order with quantities and rates."""
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    try:
        bid_costing.ensure_accounting_schema(db)
        costs = bid_costing.cost_lines(db, bid_id, _BID_COMPANY)
    except Exception:
        costs = []
    pdf = build_bid_documents.build_itemized_pricing(dict(bid), costs)
    name = f"BuildStack-Itemized-Bid-{bid_id}.pdf"
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{name}"',
                             "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})


@app.get("/bids/{bid_id}/contract.pdf")
async def bid_contract_pdf(bid_id: int, request: Request, db=Depends(get_db)):
    """Renovation Agreement PDF: full legal terms, payment schedule, signature."""
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    try:
        bid_costing.ensure_accounting_schema(db)
        costs = bid_costing.cost_lines(db, bid_id, _BID_COMPANY)
    except Exception:
        costs = []
    photos = _project_photo_paths(db, bid_id) + _bid_drawing_paths(db, bid_id)
    try:
        bid_signing.ensure_schema(db)
        signature = bid_signing.describe(
            bid_signing.latest(db, bid_id, _BID_COMPANY))
    except Exception:
        signature = {"signed": False}
    sig_png = None
    if signature.get("signed"):
        try:
            sig_row = bid_signing.latest(db, bid_id, _BID_COMPANY)
            sig_png = bid_signing.image_png(db, int(sig_row["id"]))
        except Exception:
            sig_png = None
    sig = {"png": sig_png, "name": signature.get("name") or "",
           "date": signature.get("signed_at") or ""} if sig_png else None
    pdf = build_bid_documents.build_contract(dict(bid), costs,
                                             [p for p, _ in photos],
                                             signature=sig,
                                             client_signature=_client_signature(db, bid_id))
    name = f"BuildStack-Contract-Bid-{bid_id}.pdf"
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{name}"',
                             "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})


def _recalc_bid_amount(db, bid_id: int):
    """Keep the bid total equal to the card's own lines after a revision.

    Runs on every cost add, edit, removal and restore, so the line list, the
    total, the generated Scope of Work / itemized pricing / contract and the
    deposit schedule cannot disagree. A won bid with a signed ``contract_value``
    is deliberately left alone -- that number is the agreement, not a total.
    """
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        return None
    if bid.get("contract_value") and bid.get("status") == "won":
        return None
    try:
        total, base, _markup = bid_costing.quote_total(db, bid_id, _BID_COMPANY)
    except Exception:
        return None
    if base <= 0:
        return None
    bid_opportunities.set_bid_amount(db, bid_id, total, _BID_COMPANY)
    return total


def _cost_number(raw):
    value = (raw or "").strip().replace(",", "").replace("$", "")
    return float(value) if value else None


@app.post("/api/bids/{bid_id}/costs")
async def bid_cost_create(bid_id: int, request: Request, description: str = Form(""),
                          category: str = Form("material"), vendor: str = Form(""),
                          estimated: str = Form(""), actual: str = Form(""),
                          qty: str = Form(""), unit: str = Form(""), unit_cost: str = Form(""),
                          back: str = Form(""),
                          db=Depends(get_db)):
    """Add a takeoff line.

    description used to be Form(...) while the input carried no `required`
    attribute, so pressing "Add takeoff line" with only a quantity and rate
    returned a raw 422 JSON page and the line never landed. The input is
    required in the browser now; the route stays tolerant so an empty post
    still records the numbers instead of losing them.
    """
    require_admin(request)
    try:
        qty_f = _cost_number(qty)
        rate_f = _cost_number(unit_cost)
        est_f = _cost_number(estimated)
        if qty_f is not None and rate_f is not None:
            est_f = round(qty_f * rate_f, 2)
        if qty_f is None and rate_f is None and est_f is None and not (actual or "").strip():
            raise ValueError("Enter a quantity × unit cost, a line total, or an actual cost.")
        lid = bid_costing.add_cost_line(db, bid_id, category, description, vendor,
                                        qty=qty_f, unit_cost=rate_f,
                                        estimated=est_f, actual=actual or None,
                                        unit=unit, company=_BID_COMPANY)
    except ValueError as e:
        message = urllib.parse.quote(str(e)[:200])
        if back.startswith("/bids/"):
            return RedirectResponse(url=f"{back}?error={message}",
                                    status_code=status.HTTP_303_SEE_OTHER)
        raise HTTPException(status_code=400, detail=str(e))
    ledger_sync.ensure_schema(db)
    if actual:
        ledger_sync.sync_cost_line(db, lid, _BID_COMPANY)
    _recalc_bid_amount(db, bid_id)
    # A cost entered from the bid page belongs to that bid, so put the owner
    # back where they were. Only ever follow a same-site path.
    if back.startswith("/bids/"):
        return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url="/books", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/takeoff/from-specs")
async def bid_takeoff_from_specs(bid_id: int, request: Request, db=Depends(get_db)):
    """Add one unpriced line per trade the uploaded spec book covers.

    Brooke White's scope note on the Chase job was explicit that a bid off the
    demo plan alone is short: flooring, walls and finishes are in. Rather than
    retyping a trade list, this reads the CSI section numbers on the files the
    owner already dropped in. It adds nothing else -- no quantities, no rates,
    no recalculated bid amount -- and it only ever inserts, so a re-run cannot
    undo a line that was priced or taken out.
    """
    require_admin(request)
    if not bid_opportunities.get_bid(db, bid_id, _BID_COMPANY):
        raise HTTPException(status_code=404, detail="Bid not found")
    try:
        result = bid_scope_skeleton.seed_bid(db, bid_id, _BID_COMPANY)
    except Exception as exc:
        db.rollback()
        message = urllib.parse.quote(f"Could not build the takeoff: {str(exc)[:160]}")
        return RedirectResponse(url=f"/bids/{bid_id}?error={message}",
                                status_code=status.HTTP_303_SEE_OTHER)
    if not result["added"]:
        note = ("Nothing to add: the skeleton is already on this bid."
                if result["skipped"] else
                "No spec sections found on this bid. Upload the spec book to the "
                "File Cabinet first, or add lines by hand.")
        return RedirectResponse(
            url=f"/bids/{bid_id}?takeoff_note={urllib.parse.quote(note)}#takeoff",
            status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(
        url=f"/bids/{bid_id}?takeoff_seeded={result['added']}"
            f"&takeoff_skipped={result['skipped']}#takeoff",
        status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/takeoff/extract")
async def bid_takeoff_extract(bid_id: int, request: Request, db=Depends(get_db)):
    """Extract line items from uploaded PDFs using AI/OCR.

    Reads text from every PDF in the bid's file cabinet, sends it to OpenAI
    to parse into structured line items (quantities, materials, units, costs),
    and inserts them as bid_costs rows. Complements the filename-based CSI
    section parsing in /takeoff/from-specs — that seeds a trade checklist;
    this fills in quantities and pricing from the document content.
    """
    require_admin(request)
    if not bid_opportunities.get_bid(db, bid_id, _BID_COMPANY):
        raise HTTPException(status_code=404, detail="Bid not found")

    # Collect PDF file paths from the bid's file cabinet
    _bid_files_ensure_schema(db)
    file_paths = []
    try:
        with db.cursor() as cur:
            cur.execute(
                "SELECT file_path FROM bid_files WHERE bid_id = %s "
                "AND LOWER(filename) LIKE '%%.pdf' ORDER BY uploaded_at DESC;",
                (bid_id,),
            )
            for row in cur.fetchall():
                full_path = os.path.join(_BID_FILES_ROOT, row["file_path"])
                if os.path.isfile(full_path):
                    file_paths.append(full_path)
    except Exception as exc:
        print(f"[takeoff] file lookup failed for bid {bid_id}: {exc}", flush=True)

    # Also check bid_documents for uploaded PDFs
    try:
        docs = bid_opportunities.list_documents(db, bid_id, _BID_COMPANY)
        for doc in docs:
            fpath = doc.get("file_path") or ""
            if fpath.lower().endswith(".pdf") and os.path.isfile(fpath):
                if fpath not in file_paths:
                    file_paths.append(fpath)
    except Exception:
        pass

    if not file_paths:
        return RedirectResponse(
            url=f"/bids/{bid_id}?takeoff_note=" + urllib.parse.quote(
                "No PDF documents found. Upload spec books or bid documents to the "
                "File Cabinet first, then run the AI takeoff."),
            status_code=status.HTTP_303_SEE_OTHER)

    try:
        result = bid_takeoff.extract_and_seed(db, bid_id, _BID_COMPANY, file_paths)
    except Exception as exc:
        db.rollback()
        return RedirectResponse(
            url=f"/bids/{bid_id}?error=" + urllib.parse.quote(
                f"AI takeoff extraction failed: {str(exc)[:160]}"),
            status_code=status.HTTP_303_SEE_OTHER)

    # Recalculate the bid total from the new cost lines
    _recalc_bid_amount(db, bid_id)

    extracted = result.get("extracted", 0)
    inserted = result.get("inserted", 0)
    errors = result.get("errors", [])

    if not extracted:
        return RedirectResponse(
            url=f"/bids/{bid_id}?takeoff_note=" + urllib.parse.quote(
                "AI could not extract line items from the uploaded documents. "
                "The documents may be image-only scans (no text layer) or may not "
                "contain itemized quantities. Add lines manually or upload clearer documents."),
            status_code=status.HTTP_303_SEE_OTHER)

    note = f"AI extracted {extracted} line items ({inserted} added to the bid)."
    if errors:
        note += f" ({len(errors)} error(s): {'; '.join(errors[:3])})"
    return RedirectResponse(
        url=f"/bids/{bid_id}?takeoff_extracted={inserted}#"
            f"takeoff",
        status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/costs/{line_id}/update")
async def bid_cost_update(bid_id: int, line_id: int, request: Request,
                          description: str = Form(""), category: str = Form(""),
                          vendor: str = Form(""), estimated: str = Form(""),
                          actual: str = Form(""), qty: str = Form(""),
                          unit: str = Form(""), unit_cost: str = Form(""),
                          back: str = Form(""), db=Depends(get_db)):
    """Correct a line in place: a changed quantity, a new find, a dropped item."""
    require_admin(request)
    try:
        qty_f = _cost_number(qty)
        rate_f = _cost_number(unit_cost)
        est_f = _cost_number(estimated)
        if qty_f is not None and rate_f is not None:
            est_f = round(qty_f * rate_f, 2)
        ok = bid_costing.update_cost_line(
            db, line_id, bid_id, _BID_COMPANY, category=category,
            description=description, vendor=vendor,
            estimated=est_f, actual=actual or None,
            qty=qty_f, unit_cost=rate_f, unit=unit)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not ok:
        raise HTTPException(status_code=404, detail="Cost line not found")
    if actual:
        ledger_sync.ensure_schema(db)
        ledger_sync.sync_cost_line(db, line_id, _BID_COMPANY)
    _recalc_bid_amount(db, bid_id)
    if back.startswith("/bids/"):
        return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url="/books", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/costs/{line_id}/delete")
async def bid_cost_delete(bid_id: int, line_id: int, request: Request,
                          back: str = Form(""), note: str = Form(""),
                          db=Depends(get_db)):
    """Remove one cost line from the price but keep it on the card as history."""
    require_admin(request)
    if not bid_costing.delete_cost_line(db, line_id, bid_id, _BID_COMPANY, note=note):
        raise HTTPException(status_code=404, detail="Cost line not found")
    # The row now has ``removed_at`` set so sync_cost_line would skip it.
    # Reverse whatever was previously posted for this line so the books
    # reflect the deletion.
    ledger_sync.ensure_schema(db)
    ledger_sync.reverse_cost_line(db, line_id, _BID_COMPANY)
    _recalc_bid_amount(db, bid_id)
    if back.startswith("/bids/"):
        return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url="/books", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/costs/{line_id}/restore")
async def bid_cost_restore(bid_id: int, line_id: int, request: Request,
                           back: str = Form(""), db=Depends(get_db)):
    """Put a removed line back into the price."""
    require_admin(request)
    if not bid_costing.restore_cost_line(db, line_id, bid_id, _BID_COMPANY):
        raise HTTPException(status_code=404, detail="Removed cost line not found")
    # Fresh post with the current amount (the idempotency key includes the
    # amount, so a re-restored line whose amount has not changed is a safe
    # no-op, and one whose amount did change posts a new entry).
    ledger_sync.ensure_schema(db)
    ledger_sync.sync_cost_line(db, line_id, _BID_COMPANY)
    _recalc_bid_amount(db, bid_id)
    if back.startswith("/bids/"):
        return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url="/books", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/api/materials-picker/quote")
async def materials_picker_quote_form(request: Request):
    """The quote form, served inside the sandbox. Public."""
    return templates.TemplateResponse(
        request=request, name="quote_form.html",
        context={"project_types": INSTANT_PROJECT_TYPES})


@app.post("/api/materials-picker/quote")
async def materials_picker_quote(request: Request, items: str = Form("[]"),
                                address: str = Form(""), project_type: str = Form(""),
                                sqft: str = Form(""), db=Depends(get_db)):
    """Price the picked materials and estimate the labour around them.

    This is the sandbox's answer to the question a customer is actually
    asking: what does my project cost. It reuses the same engine as
    /instant-quote rather than inventing a second one, so a number from the
    sandbox and a number from the quote page are computed identically.
    """
    try:
        chosen = json.loads(items) if items else []
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="items must be a JSON array")
    if not isinstance(chosen, list):
        raise HTTPException(status_code=400, detail="items must be a JSON array")

    priced = material_picker.price_list(chosen)
    est = None
    try:
        manual = float(sqft or 0)
    except ValueError:
        manual = 0.0
    prop = property_service.lookup_address(address) if address.strip() else None
    if project_type.strip() and (prop or manual > 0):
        try:
            # Feed the picked items into the estimate as material-grade
            # choices. estimating_service already models a supplies premium
            # per grade, so a list of architectural shingles or premium
            # counters moves the labour-and-supplies number. Without this the
            # customer gets a supplies figure that ignores what they just
            # picked, which is exactly the number they are questioning.
            supplies = [ln.get("description") for ln in priced["lines"]
                        if ln.get("description")][:25]
            est = estimating_service.estimate(
                project_type.strip(), prop, manual or 0,
                materials=supplies or None)
        except Exception as e:
            logger.warning("sandbox estimate failed: %s", e)
            est = None

    estimate = _jsonable_estimate(est)
    if estimate:
        # quote_form.html reads low/high/total_low/total_high (cents) and
        # confidence. estimating_service names them low_cents/high_cents and
        # has no confidence field, so the card rendered nothing but
        # "Confidence: ballpark" -- the one number the visitor came for was
        # computed and then dropped on the floor.
        subtotal = int(priced.get("subtotal") or 0)
        low, high = estimate.get("low_cents"), estimate.get("high_cents")
        estimate.setdefault("low", low)
        estimate.setdefault("high", high)
        if low is not None and high is not None and subtotal:
            estimate.setdefault("total_low", int(low) + subtotal)
            estimate.setdefault("total_high", int(high) + subtotal)
        estimate.setdefault(
            "confidence",
            "property-based" if prop else ("square-footage" if manual > 0 else "ballpark"),
        )

    return JSONResponse(content={
        "materials_subtotal": priced["subtotal"],
        "lines": priced["lines"],
        "count": priced["count"],
        "estimate": estimate,
        "address": address.strip(),
        "project_type": project_type.strip(),
    })


def _jsonable_estimate(est):
    """The estimate is a nested model dict; make it survive JSON.

    Estimated totals are labelled as estimates everywhere they appear. A
    sandbox number that reads like a quote is how a homeowner ends up
    believing a range is a price.
    """
    if not est:
        return None
    if hasattr(est, "model_dump"):
        est = est.model_dump()
    elif not isinstance(est, dict):
        try:
            est = dict(est)
        except (TypeError, ValueError):
            return None

    def walk(v, depth=0):
        if depth > 4:
            return None
        if isinstance(v, dict):
            return {k: walk(x, depth + 1) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [walk(x, depth + 1) for x in v[:40]]
        if isinstance(v, (int, float, str, bool)) or v is None:
            return v
        return str(v)
    return walk(est)


@app.get("/materials-picker", response_class=HTMLResponse)
async def materials_picker_page(request: Request, search: str = "", category: str = ""):
    """Public material sandbox. No login.

    Reads only suppliers flagged public_ok, so an account price cannot reach
    this page. There is no parameter that changes that.
    """
    items = material_picker.browse(search=search, category=category)
    return templates.TemplateResponse(
        request=request, name="materials_picker.html",
        context={"items": items, "categories": material_picker.categories(),
                 "sel_cat": category or "all", "q": search,
                 "empty": not items})


@app.post("/api/materials-picker/price")
async def materials_picker_price(request: Request, items: str = Form("[]")):
    """Price a chosen list. Public, no login, no lead created."""
    try:
        chosen = json.loads(items) if items else []
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="items must be a JSON array")
    if not isinstance(chosen, list) or len(chosen) > 300:
        raise HTTPException(status_code=400, detail="send a list of at most 300 items")
    clean = []
    for it in chosen[:300]:
        if not isinstance(it, dict):
            continue
        clean.append({"item_number": str(it.get("item_number", ""))[:80],
                      "description": str(it.get("description", ""))[:300],
                      "uom": str(it.get("uom", "each"))[:40],
                      "qty": it.get("qty", 1)})
    return JSONResponse(content=material_picker.price_list(clean))


def _estimate_source(lines: list[dict]) -> str:
    """Classify what priced a list, from the suppliers that actually priced it.

    EstimationPro rows are published under a supplier row named for it, and
    those are a public benchmark, not a price anyone paid. Anything else came
    from a real supplier feed. Mixed lists are treated as the weaker of the
    two, because a document must not call a benchmark a real price.
    """
    names = [str(ln.get("supplier") or "").lower() for ln in lines if ln.get("extended")]
    if not names:
        return quoting.PRICE_SOURCE_ESTIMATE
    if all("estimationpro" in n for n in names):
        return quoting.PRICE_SOURCE_ESTIMATIONPRO
    if all("estimationpro" not in n for n in names):
        return quoting.PRICE_SOURCE_SUPPLIER
    return quoting.PRICE_SOURCE_ESTIMATIONPRO


@app.post("/api/materials-picker/submit")
async def materials_picker_submit(request: Request, name: str = Form(""),
                                  email: str = Form(""), phone: str = Form(""),
                                  notes: str = Form(""), items: str = Form("[]"),
                                  project_type: str = Form(""),
                                  width_ft: str = Form(""), length_ft: str = Form(""),
                                  sqft: str = Form(""),
                                  photo: str = Form(""),
                                  db=Depends(get_db)):
    """Hand the chosen list over. Creates a lead, and a quote when it can.

    The chosen list is also saved as a real quote with its pricing provenance
    recorded, so the customer's account has something to open and the number
    can be reproduced later. A quote that cannot be priced is not created and
    the reason is returned -- an unpriced quote is worse than none.
    """
    priced = material_picker.price_list(json.loads(items) if items else [])
    if not priced["lines"]:
        raise HTTPException(status_code=400, detail="Pick at least one material.")
    if not (name.strip() or email.strip() or phone.strip()):
        raise HTTPException(status_code=400, detail="Leave a name, email or phone number.")
    if email.strip() and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}", email.strip()):
        raise HTTPException(status_code=400, detail="That email does not look right.")
    made_lead = False
    lead_id = None
    # Email OR phone raises a lead. This used to require an email, so a
    # homeowner who left only a phone number got "Got it -- we'll be in touch"
    # and was never recorded anywhere. The quote below still needs an email
    # (it has to be findable from the account page), but the lead does not.
    if material_picker.submission_creates_lead() and (email.strip() or phone.strip()):
        lines = priced["lines"]
        summary = "; ".join(
            f"{(ln.get('description') or ln.get('item_number') or '?')}"
            f" x{ln.get('qty', 1)}"
            for ln in lines[:8]
        )
        if len(lines) > 8:
            summary += f"; +{len(lines) - 8} more"
        try:
            # price_list() already returns cents (customer_price() does), so the
            # old `* 100` stored every sandbox estimate at 100x.
            subtotal_cents = int(priced["subtotal"] or 0)
            res = lead_intake.intake_lead(
                db, company="construction", source="sandbox",
                name=name.strip(), phone=phone.strip(), email=email.strip(),
                description=f"Material list ({priced['count']} items): {summary}",
                project_type="materials",
                # Reuses existing columns rather than adding new ones.
                # store.insert_lead silently DROPS any field that is not already
                # a leads column, so a new key here would vanish with no error
                # and the selection would be lost. intake_lead has no `notes`
                # parameter -- it is a column, so it rides in `extra`.
                extra={
                    "notes": notes.strip()[:2000],
                    "estimate_low_cents": subtotal_cents,
                    "estimate_high_cents": subtotal_cents,
                    "estimate_json": json.dumps({
                        "kind": "sandbox_materials",
                        "count": priced["count"],
                        "subtotal_cents": subtotal_cents,
                        "lines": lines,
                    })[:8000],
                },
            )
            lead_id, made_lead = res["lead_id"], res["created"]
        except Exception as e:
            # A failed write must not lose their selection.
            print(f"⚠️ materials sandbox lead save failed: {e}", flush=True)
            made_lead = False
        if made_lead:
            try:
                zoho_sync.after_intake(db, lead_id)
            except Exception as e:
                print(f"⚠️ materials zoho sync failed: {e}", flush=True)
            # Every other public form tells the owner. A picked materials list
            # is the strongest buying signal the site collects, and it was the
            # one submission that notified nobody.
            try:
                auto_reply.notify_owner_email(
                    "construction", lead_id=lead_id, name=name.strip(),
                    phone=phone.strip(), email=email.strip(), service="materials",
                    message=f"Material list ({priced['count']} items, "
                            f"{_money(subtotal_cents)} est.): {summary}",
                    source="sandbox",
                )
            except Exception as e:
                print(f"⚠️ materials sandbox owner notify failed: {e}", flush=True)

    # A quote needs an email to be findable later, and needs a price to be a
    # quote at all. Lines that could not be priced are carried through as None
    # rather than zero, so the total is never quietly short.
    quote_id = quote_no = None
    quote_error = None
    priced_cents = sum(int(ln["extended"] or 0) for ln in priced["lines"])
    unpriced = sum(1 for ln in priced["lines"] if not ln.get("extended"))

    def _num(v):
        try:
            f = float(str(v or "").replace(",", "").strip())
            return f if f > 0 else None
        except (TypeError, ValueError):
            return None

    w, l = _num(width_ft), _num(length_ft)
    # Width x length is the more specific claim, so it is not overridden by a
    # typed square footage. Implausible dimensions are refused rather than
    # written into a quote: a 900x900 ft property is a typo, not a job.
    bad_dims = bool(w and l and (w > 500 or l > 500))
    area = round(w * l, 2) if (w and l) else _num(sqft)

    if lead_id and priced_cents > 0 and bad_dims:
        quote_error = ("Those dimensions are over 500 ft, so no estimate was "
                       "created. Check the width and length and send again.")
    elif lead_id and priced_cents > 0:
        try:
            prov = quoting.price_provenance()
            body = quoting.build_quote(
                quoting.normalize_trade(project_type) or "materials",
                area, scope_text=notes.strip()[:2000],
                materials_tier="sandbox picks")
            # The customer's chosen list is the quote, not the band model, so
            # the model total is replaced by what they actually picked.
            body["job_price_cents"] = priced_cents
            body["deposit_cents"] = quoting.deposit_for(priced_cents)
            lines = []
            for ln in priced["lines"]:
                if not ln.get("extended"):
                    continue
                lines.append({"item_number": ln.get("item_number", ""),
                              "description": ln.get("description", ""),
                              "category": "material", "qty": ln.get("qty", 1),
                              "unit": ln.get("uom", "each"),
                              "unit_price_cents": int(ln.get("unit_price") or 0),
                              "total_cents": int(ln["extended"]),
                              "supplier": ln.get("supplier") or ""})
            saved = quoting.save_quote(
                db, lead_id, body, lines,
                customer_email=email.strip(), customer_name=name.strip(),
                width_ft=w, length_ft=l, photo_path=photo.strip()[:500],
                # Read the source off the lines rather than guessing from a
                # global flag: the line already knows which supplier priced it,
                # and that alone settles whether this is a real price or a
                # benchmark.
                price_source=_estimate_source(priced["lines"]),
                bls_series=prov.get("bls_series", ""),
                bls_period=prov.get("bls_period", ""),
                escalated=bool(prov.get("escalated")))
            quote_id, quote_no = saved["quote_id"], saved["quote_no"]
        except Exception as e:
            quote_error = str(e)[:200]
            print(f"⚠️ materials sandbox quote save failed: {e}", flush=True)
    elif lead_id and unpriced:
        quote_error = "None of the chosen items could be priced, so no quote was created."
    elif not priced_cents and priced["lines"]:
        quote_error = "The chosen items are not priced yet, so no quote was created."

    return JSONResponse(content={"ok": True, "count": priced["count"],
                                 "subtotal": priced["subtotal"],
                                 "lead": made_lead, "lead_id": lead_id,
                                 "quote_id": quote_id, "quote_no": quote_no,
                                 "quote_error": quote_error})


@app.get("/materials", response_class=HTMLResponse)
async def materials_page(request: Request, search: str = "", store: str = "",
                         category: str = "", notice: str = "", error: str = "",
                         db=Depends(get_db)):
    require_admin(request)
    materials_service.seed_materials_catalog(db)
    return templates.TemplateResponse(request=request, name="materials.html", context={
        "rows": materials_service.catalog_rows(
            db, search=search, store=store, category=category),
        "facets": materials_service.catalog_facets(db),
        "search": search, "store": store, "category": category,
        "notice": notice, "error": error,
        "abc_configured": abc_supply.configured(),
        "lowes_configured": lowes_api.configured(),
    })


@app.get("/account", response_class=HTMLResponse)
async def account_page(request: Request, notice: str = "", db=Depends(get_db)):
    """A customer's own quotes and documents.

    Scoped by the signed-in email. Admins see the same page for a customer by
    passing ?email=, which is how the owner looks up what someone was sent
    without opening their inbox.
    """
    actor = current_actor(request)
    email = (actor or {}).get("email") or ""
    is_admin = bool(actor and actor.get("role") == "admin")
    if is_admin and request.query_params.get("email"):
        email = request.query_params.get("email", "").strip().lower()
    if not email:
        return RedirectResponse(url="/login?next=/account",
                                status_code=status.HTTP_303_SEE_OTHER)

    try:
        quoting.ensure_schema(db)
        quotes = quoting.quotes_for_customer(db, email, limit=50)
    except Exception as e:
        print(f"⚠️ account page quotes failed: {e}", flush=True)
        quotes = []

    docs = []
    for q in quotes:
        for kind, label in (("estimate", "Estimate"),
                            ("bill_of_sale", "Bill of sale"),
                            ("receipt", "Receipt")):
            docs.append({"quote_id": q["id"], "quote_no": q["quote_no"],
                         "kind": kind, "label": label,
                         "url": f"/account/quotes/{q['id']}/{kind}"})

    return templates.TemplateResponse(request=request, name="account.html", context={
        "email": email,
        "quotes": quotes,
        "documents": docs,
        "notice": notice,
        "price_basis": quote_documents.PRICE_BASIS,
    })


@app.get("/account/quotes/{quote_id}/{kind}")
async def account_quote_document(request: Request, quote_id: int, kind: str,
                                  fmt: str = "pdf", db=Depends(get_db)):
    """Download one document for a quote the caller is entitled to."""
    actor = current_actor(request)
    is_admin = bool(actor and actor.get("role") == "admin")
    email = (actor or {}).get("email") or ""
    if not is_admin and not email:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    quoting.ensure_schema(db)
    quote = quoting.quote_with_lines(db, quote_id)
    if not quote:
        raise HTTPException(status_code=404, detail="No such quote")
    if not is_admin and (quote.get("customer_email") or "").lower() != email.lower():
        raise HTTPException(status_code=403, detail="That quote is not yours")

    values = (quote_documents.values_from_payment({"id": quote_id,
                                                    "amount_cents": quote.get("deposit_cents") or 0,
                                                    "customer_name": quote.get("customer_name"),
                                                    "customer_email": quote.get("customer_email"),
                                                    "reference": quote.get("quote_no")},
                                                   quote)
              if kind == "receipt" else quote_documents.values_from_quote(quote))
    try:
        data = quote_documents.render(kind, values, fmt if fmt in ("pdf", "docx") else "pdf")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    label = {"estimate": "Estimate", "bill_of_sale": "Bill-of-sale",
             "receipt": "Receipt"}.get(kind, kind)
    ext = "docx" if fmt == "docx" else "pdf"
    return Response(
        content=data,
        media_type=("application/vnd.openxmlformats-officedocument."
                    "wordprocessingml.document" if ext == "docx" else "application/pdf"),
        headers={"Content-Disposition":
                 f'attachment; filename="{quote.get("quote_no") or quote_id}-{kind}.{ext}"'})


@app.get("/materials/suppliers", response_class=HTMLResponse)
async def materials_suppliers(request: Request, db=Depends(get_db)):
    """What can be pulled right now, and what is waiting on credentials.

    Exists because every supplier client in this tree is correct but has no
    trigger: without a reachable entry point a working adapter is just code
    that looks wired.
    """
    require_admin(request)
    supplier_prices.ensure_schema(db)
    # A blank table reads as a broken page, so put the known yards in the
    # first time somebody looks. Seeding writes supplier records, never
    # prices -- a seeded yard still says "0 items" until a real price lands.
    try:
        supplier_prices.seed_default_suppliers(db)
    except Exception as e:
        print(f"[suppliers] seed skipped: {e}")
    with db.cursor() as cur:
        cur.execute("""
            SELECT s.id, s.name, s.kind, s.public_ok, s.category, s.last_synced_at,
                   s.last_sync_note,
                   (SELECT COUNT(*) FROM material_supplier_prices p
                     WHERE p.supplier_id = s.id) AS price_count
              FROM material_suppliers s
             WHERE s.company = 'construction'
          ORDER BY s.name;
        """)
        rows = [dict(r) for r in cur.fetchall()]
    return templates.TemplateResponse(request=request, name="material_suppliers.html", context={
        "suppliers": rows,
        "prices": supplier_prices.recent_prices(db, limit=40),
        "adapters": supplier_adapters.status(),
        "estimates": materials_service.bls_escalation(),
    })


@app.post("/materials/suppliers/add")
async def materials_supplier_add(request: Request, name: str = Form(""),
                                 category: str = Form(""), default_uom: str = Form("each"),
                                 public_ok: str = Form(""), feed_url: str = Form(""),
                                 feed_auth_header: str = Form(""), feed_token: str = Form(""),
                                 sheet_text: str = Form(""),
                                 sheet_file: UploadFile | None = File(None),
                                 cart_url: str = Form(""),
                                 db=Depends(get_db)):
    """Register a supplier and load its prices in one step.

    This is the form that was missing. supplier_prices could parse a yard's
    CSV/TSV export and publish it to the customer picker since the module was
    written, but nothing on any page reached register_sheet_supplier() -- the
    only UI was a Sync button for suppliers that did not exist, and the help
    text pointed at /materials/import, which writes materials_catalog (the
    phone bot's table), not material_supplier_prices (the picker's). So the
    public picker stayed empty no matter what was pasted where.

    Two ways in: a pasted or uploaded price sheet (kind=manual, loaded now),
    or a feed URL that returns CSV (kind=feed, fetched now and on every Sync).
    """
    require_admin(request)
    supplier_prices.ensure_schema(db)
    name = (name or "").strip()
    if not name:
        return RedirectResponse(url="/materials/suppliers?error=supplier name is required",
                                status_code=status.HTTP_303_SEE_OTHER)
    text = (sheet_text or "").strip()
    if sheet_file is not None and getattr(sheet_file, "filename", ""):
        try:
            raw = await sheet_file.read()
            text = raw.decode("utf-8-sig", errors="replace").strip() or text
        except Exception as e:
            return RedirectResponse(url=f"/materials/suppliers?error=could not read file: {str(e)[:120]}",
                                    status_code=status.HTTP_303_SEE_OTHER)
    if not text and (cart_url or "").strip():
        try:
            import homedepot_scraper
            scraped = homedepot_scraper.scrape_homedepot_cart_to_csv(cart_url.strip())
            if scraped.startswith("Error"):
                return RedirectResponse(url=f"/materials/suppliers?error={scraped[:200]}",
                                        status_code=status.HTTP_303_SEE_OTHER)
            text = scraped.strip()
        except Exception as e:
            return RedirectResponse(url=f"/materials/suppliers?error={str(e)[:200]}",
                                    status_code=status.HTTP_303_SEE_OTHER)
    is_public = (public_ok or "").lower() in ("1", "on", "true", "yes")
    try:
        if text:
            res = supplier_adapters.register_sheet_supplier(
                db, name, text, category=category, default_uom=default_uom or "each",
                public_ok=is_public)
        elif (feed_url or "").strip():
            sid = supplier_prices.upsert_supplier(
                db, name, kind="feed", feed_url=feed_url, default_uom=default_uom or "each",
                feed_auth_header=feed_auth_header, feed_token=feed_token,
                public_ok=is_public, category=category)
            res = supplier_prices.sync_supplier(db, sid)
        else:
            return RedirectResponse(
                url="/materials/suppliers?error=paste or upload a price sheet, or give a cart URL or feed URL",
                status_code=status.HTTP_303_SEE_OTHER)
    except Exception as e:
        return RedirectResponse(url=f"/materials/suppliers?error={str(e)[:200]}",
                                status_code=status.HTTP_303_SEE_OTHER)
    loaded = res.get("priced", res.get("rows", 0))
    notice = f"{name}: {loaded} priced item(s) loaded"
    if res.get("unpriced"):
        notice += f", {res['unpriced']} without a price"
    if is_public and loaded:
        notice += " — now live on /materials-picker"
    return RedirectResponse(url=f"/materials/suppliers?notice={notice}",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/materials/suppliers/sync")
async def materials_supplier_sync(request: Request, supplier_id: int = Form(0),
                                  db=Depends(get_db)):
    """Run one supplier's sync. The trigger supplier_prices.sync_supplier needed."""
    require_admin(request)
    if not supplier_id:
        return RedirectResponse(url="/materials/suppliers?error=no supplier selected",
                                status_code=status.HTTP_303_SEE_OTHER)
    try:
        res = supplier_prices.sync_supplier(db, supplier_id)
        notice = f"{res['supplier']}: {res.get('priced', res.get('rows', 0))} priced"
        if res.get("unpriced"):
            notice += f", {res['unpriced']} could not be priced"
        return RedirectResponse(url=f"/materials/suppliers?notice={notice}",
                                status_code=status.HTTP_303_SEE_OTHER)
    except Exception as e:
        return RedirectResponse(url=f"/materials/suppliers?error={str(e)[:200]}",
                                status_code=status.HTTP_303_SEE_OTHER)


@app.post("/materials/suppliers/price")
async def materials_supplier_price(request: Request, supplier_id: int = Form(0),
                                   item_number: str = Form(""),
                                   description: str = Form(""),
                                   uom: str = Form("each"),
                                   price: str = Form(""),
                                   db=Depends(get_db)):
    """Record one price by hand -- a receipt, a quote, a shelf tag.

    This is the path that needs no credential, and it is the only one that
    can produce a price today: every supplier API in this tree wants a
    partner key the business does not have, the yards publish no feed, and
    Home Depot answers an unauthenticated product fetch with 403. A receipt
    is a real observation with a real date, which is what the table stores.
    """
    require_admin(request)
    supplier_prices.ensure_schema(db)
    if not supplier_id:
        return RedirectResponse(url="/materials/suppliers?error=pick a supplier first",
                                status_code=status.HTTP_303_SEE_OTHER)
    raw = (price or "").strip().replace("$", "").replace(",", "")
    try:
        if not raw:
            raise ValueError("a price is required")
        try:
            cents = int(round(float(raw) * 100))
        except ValueError:
            raise ValueError(f"'{price.strip()}' is not a price — enter a number like 4.28")
        supplier_prices.add_price(db, supplier_id, item_number=item_number,
                                  description=description, uom=uom, price_cents=cents)
    except Exception as e:
        return RedirectResponse(url=f"/materials/suppliers?error={str(e)[:200]}",
                                status_code=status.HTTP_303_SEE_OTHER)
    label = (item_number or description or "item").strip()
    return RedirectResponse(
        url=f"/materials/suppliers?notice={label}: ${cents / 100:,.2f} recorded",
        status_code=status.HTTP_303_SEE_OTHER)


@app.post("/materials/suppliers/price/delete")
async def materials_supplier_price_delete(request: Request, price_id: int = Form(0),
                                          db=Depends(get_db)):
    """Remove a price entered against the wrong item -- the usual typo."""
    require_admin(request)
    if not price_id or not supplier_prices.delete_price(db, price_id):
        return RedirectResponse(url="/materials/suppliers?error=price not found",
                                status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url="/materials/suppliers?notice=price removed",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/materials/suppliers/delete")
async def materials_supplier_delete(request: Request, supplier_id: int = Form(0),
                                    db=Depends(get_db)):
    """Drop a supplier and every price loaded against it."""
    require_admin(request)
    if not supplier_id or not supplier_prices.delete_supplier(db, supplier_id):
        return RedirectResponse(url="/materials/suppliers?error=supplier not found",
                                status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url="/materials/suppliers?notice=supplier removed",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/materials/save")
async def materials_save(
    request: Request,
    item_id: int = Form(0),
    name: str = Form(""),
    price: str = Form(""),
    store: str = Form(""),
    brand: str = Form(""),
    category: str = Form(""),
    model: str = Form(""),
    sku: str = Form(""),
    unit: str = Form("each"),
    notes: str = Form(""),
    db=Depends(get_db),
):
    require_admin(request)
    res = materials_service.upsert_catalog_item(
        db, name=name, price_dollars=price, store=store, brand=brand,
        category=category, model=model, sku=sku, unit=unit, notes=notes,
        item_id=item_id or None)
    if res.get("ok"):
        return RedirectResponse(url="/materials?notice=Saved", status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url=f"/materials?error={res.get('error','could not save')}",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/materials/import")
async def materials_import(request: Request, text: str = Form(""),
                           default_store: str = Form(""), db=Depends(get_db)):
    """Bulk paste. A single bad line rejects the whole batch -- see
    materials_service.bulk_import_catalog for why it is all-or-nothing."""
    require_admin(request)
    res = materials_service.bulk_import_catalog(db, text, default_store=default_store)
    if res.get("imported"):
        notice = f"Imported {res['imported']} item(s)"
        if res.get("skipped"):
            notice += f", skipped {res['skipped']}"
        return RedirectResponse(url=f"/materials?notice={notice}",
                                status_code=status.HTTP_303_SEE_OTHER)
    err = "; ".join(res.get("errors") or ["nothing imported"]) or "nothing imported"
    return RedirectResponse(url=f"/materials?error={err}",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/materials/delete")
async def materials_delete(request: Request, item_id: int = Form(0),
                           db=Depends(get_db)):
    """Disable, never delete -- a wrong price should not erase the fact that
    the item was quoted."""
    require_admin(request)
    materials_service.delete_catalog_item(db, item_id)
    return RedirectResponse(url="/materials?notice=Removed", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/inventory/update")
async def inventory_update(
    request: Request,
    item_id: int = Form(0),
    item_name: str = Form(""),
    company: str = Form("construction"),
    delta: str = Form(""),
    quantity: str = Form(""),
    reorder_level: str = Form(""),
    category: str = Form(""),
    db=Depends(get_db),
):
    is_authed, _ = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    co = "construction"
    try:
        change = float(delta or quantity or "0")
    except ValueError:
        change = 0.0
    try:
        reorder_f = float(reorder_level) if reorder_level else None
    except ValueError:
        reorder_f = None
    with db.cursor() as cur:
        if item_id:
            cur.execute("SELECT * FROM supplies_inventory WHERE id = %s;", (item_id,))
            row = cur.fetchone()
        elif item_name.strip():
            cur.execute("SELECT * FROM supplies_inventory WHERE company = %s AND item_name ILIKE %s;", (co, item_name.strip()))
            row = cur.fetchone()
            if not row:
                cur.execute(
                    "INSERT INTO supplies_inventory (company, item_name, category, reorder_level) VALUES (%s, %s, %s, %s) RETURNING *;",
                    (co, item_name.strip(), category or "general", reorder_f or 0),
                )
                row = cur.fetchone()
        else:
            row = None
        if not row:
            return RedirectResponse(url=f"/inventory?company={co}", status_code=303)
        new_qty = float(row.get("qty_on_hand") or 0) + change
        if reorder_f is not None:
            cur.execute(
                "UPDATE supplies_inventory SET qty_on_hand = %s, reorder_level = %s, category = COALESCE(NULLIF(%s,''), category), updated_at = NOW() WHERE id = %s;",
                (new_qty, reorder_f, category or "", row["id"]),
            )
        else:
            cur.execute("UPDATE supplies_inventory SET qty_on_hand = %s, updated_at = NOW() WHERE id = %s;", (new_qty, row["id"]))
        db.commit()
    return RedirectResponse(url=f"/inventory?company={co}", status_code=303)


# --- Inventory JSON API (for inventory-tracker React SPA) --------------------
@app.get("/api/inventory")
async def inventory_api(request: Request, company: str = "construction", db=Depends(get_db)):
    """JSON endpoint for the inventory-tracker React SPA."""
    is_authed, _ = require_auth(request)
    if not is_authed:
        raise HTTPException(status_code=401, detail="Authentication required")
    co = company or "construction"
    with db.cursor() as cur:
        cur.execute(
            "SELECT id, item_name, category, qty_on_hand, unit, reorder_level, updated_at "
            "FROM supplies_inventory WHERE company = %s ORDER BY category, item_name;",
            (co,),
        )
        rows = cur.fetchall()
    items = []
    for r in rows:
        qty = float(r.get("qty_on_hand") or 0)
        reorder = float(r.get("reorder_level") or 0)
        items.append({
            "id": r["id"],
            "item_name": r["item_name"],
            "category": r.get("category") or "general",
            "qty_on_hand": qty,
            "unit": r.get("unit") or "each",
            "reorder_level": reorder,
            "status": "low" if qty <= reorder else ("out_of_stock" if qty == 0 else "optimal"),
            "lastUpdated": r["updated_at"].isoformat() if r.get("updated_at") else None,
        })
    return JSONResponse(content={"items": items, "company": co})


@app.post("/api/inventory/update")
async def inventory_update_api(
    request: Request,
    item_id: int = 0,
    item_name: str = "",
    company: str = "construction",
    delta: float = 0,
    quantity: float = 0,
    reorder_level: float = None,
    category: str = "",
    db=Depends(get_db),
):
    """JSON endpoint for inventory updates from the React SPA."""
    is_authed, _ = require_auth(request)
    if not is_authed:
        raise HTTPException(status_code=401, detail="Authentication required")
    co = company or "construction"
    change = delta or quantity or 0
    with db.cursor() as cur:
        if item_id:
            cur.execute("SELECT * FROM supplies_inventory WHERE id = %s;", (item_id,))
            row = cur.fetchone()
        elif item_name.strip():
            cur.execute(
                "SELECT * FROM supplies_inventory WHERE company = %s AND item_name ILIKE %s;",
                (co, item_name.strip()),
            )
            row = cur.fetchone()
            if not row:
                cur.execute(
                    "INSERT INTO supplies_inventory (company, item_name, category, reorder_level) "
                    "VALUES (%s, %s, %s, %s) RETURNING *;",
                    (co, item_name.strip(), category or "general", reorder_level or 0),
                )
                row = cur.fetchone()
        else:
            row = None
        if not row:
            raise HTTPException(status_code=404, detail="Item not found")
        new_qty = float(row.get("qty_on_hand") or 0) + change
        if reorder_level is not None:
            cur.execute(
                "UPDATE supplies_inventory SET qty_on_hand = %s, reorder_level = %s, "
                "category = COALESCE(NULLIF(%s,''), category), updated_at = NOW() WHERE id = %s;",
                (new_qty, reorder_level, category or "", row["id"]),
            )
        else:
            cur.execute(
                "UPDATE supplies_inventory SET qty_on_hand = %s, updated_at = NOW() WHERE id = %s;",
                (new_qty, row["id"]),
            )
        db.commit()
        cur.execute("SELECT * FROM supplies_inventory WHERE id = %s;", (row["id"],))
        updated = cur.fetchone()
    return JSONResponse(content={
        "ok": True,
        "item": {
            "id": updated["id"],
            "item_name": updated["item_name"],
            "qty_on_hand": float(updated.get("qty_on_hand") or 0),
            "reorder_level": float(updated.get("reorder_level") or 0),
        },
    })


@app.post("/api/inventory/create")
async def inventory_create_api(
    request: Request,
    item_name: str = Form(...),
    category: str = Form("general"),
    qty_on_hand: float = Form(0),
    unit: str = Form("each"),
    reorder_level: float = Form(0),
    company: str = Form("construction"),
    db=Depends(get_db),
):
    """JSON endpoint to create a new inventory item."""
    is_authed, _ = require_auth(request)
    if not is_authed:
        raise HTTPException(status_code=401, detail="Authentication required")
    co = company or "construction"
    if not item_name.strip():
        raise HTTPException(status_code=400, detail="item_name is required")
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO supplies_inventory (company, item_name, category, qty_on_hand, unit, reorder_level) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING *;",
            (co, item_name.strip(), category, qty_on_hand, unit, reorder_level),
        )
        row = cur.fetchone()
        db.commit()
    return JSONResponse(content={
        "ok": True,
        "item": {
            "id": row["id"],
            "item_name": row["item_name"],
            "category": row.get("category"),
            "qty_on_hand": float(row.get("qty_on_hand") or 0),
            "unit": row.get("unit"),
            "reorder_level": float(row.get("reorder_level") or 0),
        },
    })


@app.delete("/api/inventory/{item_id}")
async def inventory_delete_api(item_id: int, request: Request, db=Depends(get_db)):
    """JSON endpoint to delete (or disable) an inventory item."""
    is_authed, _ = require_auth(request)
    if not is_authed:
        raise HTTPException(status_code=401, detail="Authentication required")
    with db.cursor() as cur:
        cur.execute("SELECT id FROM supplies_inventory WHERE id = %s;", (item_id,))
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail="Item not found")
        cur.execute("DELETE FROM supplies_inventory WHERE id = %s;", (item_id,))
        db.commit()
    return JSONResponse(content={"ok": True, "id": item_id})


@app.post("/api/leads/{lead_id}/status")
async def update_lead_status_route(lead_id: int, request: Request, status_val: str = Form("new"), db=Depends(get_db)):
    require_admin(request)
    stage = lead_lifecycle.to_stage(status_val)
    if stage not in lead_lifecycle.STAGES:
        raise HTTPException(status_code=400, detail="Unknown status")
    store = lead_store.get_lead(db, lead_id, company="construction")
    if not store:
        raise HTTPException(status_code=404, detail="No such lead")
    with db.cursor() as cur:
        allowed = lead_store._columns(cur, "leads")
        if "status" in allowed:
            cur.execute("UPDATE leads SET status = %s WHERE id = %s;", (stage, lead_id))
            db.commit()
            try:
                zoho_sync.sync_status(db, lead_id)
            except Exception as e:
                print(f"⚠️ zoho status sync failed for {lead_id}: {e}", flush=True)
        db.commit()
    lead_store.recompute(db, lead_id)
    return RedirectResponse(url=request.headers.get("referer") or "/leads", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/quotes/{quote_id}/accept")
async def accept_quote(quote_id: int, request: Request, db=Depends(get_db)):
    """Accept a quote and trigger project creation + payment flow."""
    require_admin(request)
    try:
        quoting.ensure_schema(db)
        quote_result = quoting.set_status(db, quote_id, quoting.STATUS_ACCEPTED)
        if not quote_result.get("ok"):
            raise HTTPException(status_code=400, detail=quote_result.get("error"))
        
        # CASCADE: Quote accepted → Project created
        project_result = lead_pipeline.on_quote_accepted(db, quote_id)
        if project_result.get("project_created"):
            print(f"✅ Quote {quote_id} accepted → Project {project_result['project_id']} created", flush=True)
        
        return JSONResponse(content={"status": "success", "quote_id": quote_id, "project_id": project_result.get("project_id")})
    except Exception as e:
        logger.error(f"Quote accept failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/bids/{bid_id}/won")
async def mark_bid_won(bid_id: int, request: Request, db=Depends(get_db)):
    """Mark a bid won and trigger project creation."""
    require_admin(request)
    try:
        import bid_opportunities
        bid_opportunities.set_status(db, bid_id, "won", "construction")
        
        # CASCADE: Bid won → Project created. (This route 500'd on every
        # click: project_result was never assigned.)
        project_result = lead_pipeline.on_bid_won(db, bid_id) or {}
        if project_result.get("project_created"):
            print(f"✅ Bid {bid_id} won → Project {project_result['project_id']} created", flush=True)
        
        return JSONResponse(content={"status": "success", "bid_id": bid_id, "project_id": project_result.get("project_id")})
    except Exception as e:
        logger.error(f"Bid won failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/leads/{lead_id}/pipeline-trigger")
async def trigger_lead_pipeline(lead_id: int, request: Request, db=Depends(get_db)):
    """Manually trigger pipeline for a single lead (enrich → contact → quote)."""
    require_admin(request)
    try:
        result = await asyncio.to_thread(lead_pipeline.on_lead_created, db, lead_id)
        return JSONResponse(content={"status": "success", "cascaded": True})
    except Exception as e:
        logger.error(f"Pipeline trigger failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# --- Pipeline board ---------------------------------------------------------
# One visual board across the three streams the owner actually works:
# contactable leads, address-only permits, and backlog jobs. Each stream keeps
# its own status vocabulary (a permit has no phone, so it can never be "quoted"
# in the lead sense), so the board renders one column set per stream.

# Board rendering limits. The previous code used a single `LIMIT 400` across
# all columns plus a `cards[:60]` slice, so 1,516 permits and 417 leads were
# absent with nothing on the page saying so. Cards are now fetched PER STATUS
# and the true per-status totals are counted separately, so a column header can
# honestly read "1,846" while showing 60 and offering a link to the rest.
CARD_FETCH_PER_STATUS = 80
CARD_RENDER_CAP = 60

PIPELINE_STREAMS = ("leads", "permits", "backlog")


@app.get("/pipeline", response_class=HTMLResponse)
async def pipeline_page(request: Request, db=Depends(get_db)):
    """The one page that answers: who do I call, and what is it worth?

    Replaces a 3-stream x 7-column kanban. That board was impressive and
    unusable: every permit row in the county appeared as a card, most of them
    had no contact, and a "won" column was populated by fabricated demo jobs.
    The shared lead lifecycle already knows the single next action for every
    lead, so this page is built around that instead of around column-dragging.

    Nothing here writes. It reads the queue, the canonical stages, and the
    permit counts, and links into the existing work surfaces.
    """
    # Redirect to /login like the other owner pages. require_admin() raises a
    # bare 401, which showed the signed-out user a dead end instead of a login.
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    vis = source_visibility_clause()
    vis_where = vis[len(" AND "):] if vis.startswith(" AND ") else vis.strip()
    vis_params = tuple(source_visibility_params())

    queue_where = "source <> 'backlog'"
    if vis_where:
        queue_where += " AND " + vis_where
    rows = lead_store.list_leads(
        db, "construction", limit=1000, include_closed=False,
        where_extra=queue_where, extra_params=vis_params,
    )
    buckets = lead_queue.group(rows)
    action_counts = lead_queue.action_counts(buckets)

    def _real_value_cents(lead) -> int:
        """The lead's dollar value, but only when it is not an assumed ballpark.

        48 permit leads carry a whole-home quote built from an *assumed* 1,750
        sqft. Every one of them is exactly $306,250, so the call list showed the
        same invented number twelve times and "Open pipeline" summed them into
        $49M. A ballpark with a guessed square footage is not a pipeline value.
        The permit's own declared job value has no `estimate_json`, so it still
        shows.
        """
        cents = int(lead.get("estimate_high_cents")
                    or lead.get("estimate_low_cents") or 0)
        if not cents:
            return 0
        raw = lead.get("estimate_json")
        if raw:
            try:
                meta = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                meta = {}
            if isinstance(meta, dict) and meta.get("assumed_sqft"):
                return 0
        return cents

    # The call list. Phone first because a phone call is the only channel that
    # reliably closes a remodel; email-only leads follow, marked as such. The
    # selection alternates first-touch and follow-up leads: a long follow-up
    # backlog must never hide the people nobody has called yet, because those
    # are the only calls that move a lead out of "New".
    def _dialable(lead) -> bool:
        phone = (lead.get("phone") or "").strip()
        email = (lead.get("email") or "").strip()
        if email.lower().endswith("@lead.local"):
            email = ""
        return bool(phone or email)

    call_list = []
    for lead in lead_queue.call_candidates(buckets, limit=12, keep=_dialable):
        phone = (lead.get("phone") or "").strip()
        email = (lead.get("email") or "").strip()
        if email.lower().endswith("@lead.local"):
            email = ""
        action = lead.get("next_action") or lead_lifecycle.ACTION_FIRST_TOUCH
        call_list.append({
            "id": lead["id"],
            "name": lead.get("name") or "(no name)",
            "address": lead.get("address") or "",
            "project_type": lead.get("project_type") or "",
            "source": lead.get("source") or "",
            "phone": phone,
            "email": email,
            "action": action,
            "action_label": lead_lifecycle.ACTION_LABELS.get(action, action),
            "value_cents": _real_value_cents(lead),
        })

    # Canonical stage funnel. Raw status values still include the legacy
    # vocabulary (quoted/deposit/in_progress/completed), so translate rather
    # than pretending the column is clean.
    with db.cursor() as cur:
        cur.execute(
            "SELECT status, count(*)::int AS c FROM leads "
            "WHERE company = 'construction' AND source <> 'backlog'" + vis +
            " GROUP BY status;",
            vis_params,
        )
        stage_counts = {stage: 0 for stage in lead_lifecycle.STAGES}
        for r in cur.fetchall():
            stage_counts[lead_lifecycle.to_stage(r["status"])] += int(r["c"])

        # "Work in play" is money attached to a lead we have actually spoken to,
        # and only real values: a whole-home ballpark from an assumed square
        # footage is excluded above, and untouched permit supply is not a deal
        # yet. Summing every open estimate produced $49M of fiction.
        cur.execute(
            "SELECT estimate_low_cents, estimate_high_cents, estimate_json "
            "FROM leads WHERE company = 'construction'"
            " AND status NOT IN ('new', 'won', 'lost', 'cancelled', 'canceled', 'closed', 'archived')"
            " AND source <> 'backlog'" + vis + ";",
            vis_params,
        )
        work_in_play_cents = sum(_real_value_cents(r) for r in cur.fetchall())

        cur.execute(
            "SELECT count(*)::int AS c FROM comms_logs "
            "WHERE direction = 'outbound' AND created_at >= NOW() - INTERVAL '7 days';"
        )
        touches_this_week = int(cur.fetchone()["c"] or 0)

        # Supply, by source, so the page says where the work is coming from.
        cur.execute(
            "SELECT COALESCE(NULLIF(source, ''), 'unknown') AS source, count(*)::int AS c, "
            "count(*) FILTER (WHERE COALESCE(phone, '') <> '' "
            "  OR (COALESCE(email, '') <> '' AND email NOT LIKE '%%@lead.local'))::int AS reachable "
            "FROM leads WHERE company = 'construction' AND status <> ALL(%s)" + vis +
            " GROUP BY 1 ORDER BY c DESC;",
            (list(lead_lifecycle.CLOSED_STAGES), *vis_params),
        )
        sources = cur.fetchall()

        pstats = permit_stats.permit_stats(cur)

    stage_rows = []
    max_stage = max(stage_counts.values()) or 1
    for stage in lead_lifecycle.STAGES:
        count = stage_counts.get(stage, 0)
        stage_rows.append({
            "key": stage,
            "label": lead_lifecycle.STAGE_LABELS[stage],
            "count": count,
            "pct": round(count / max_stage * 100),
        })

    # The rest of the home screen: money (any method), the few things only a
    # person can do, and what the bot did while nobody was looking. Each
    # helper swallows its own failure so one missing table cannot blank the
    # page.
    today.ensure_schema(db)
    money = today.money_this_month(db)
    health = {
        "openai": settings_status.openai_health(),
        "email": settings_status.email_status(_mail_status_safe()),
        "phone": settings_status.phone_status(vapi.is_configured(), signalwire.is_configured()),
        "jobs": settings_status.background_jobs(),
        "review_mode": auto_reply._review_mode(),
    }
    return templates.TemplateResponse(request=request, name="today.html", context={
        "user": {"email": user_email},
        "saved": request.query_params.get("saved", ""),
        "error": request.query_params.get("error", ""),
        "call_list": call_list,
        "action_counts": action_counts,
        "action_labels": lead_lifecycle.ACTION_LABELS,
        "stage_rows": stage_rows,
        "work_in_play_cents": work_in_play_cents,
        "touches_this_week": touches_this_week,
        "sources": sources,
        "permits": pstats,
        "permit_status": _permit_status(),
        "money": money,
        "deposits_pending": today.deposits_pending(db),
        "quotes_out": today.quotes_out(db),
        "bids_due": today.bids_due(db),
        "jobs_week": today.jobs_this_week(db),
        "activity": today.bot_activity(db),
        "health": health,
        "payment_methods": today.PAYMENT_METHODS,
        "payment_kinds": today.PAYMENT_KINDS,
        "today": date.today(),
    })


@app.post("/api/payments/record")
async def payments_record(request: Request, lead_id: str = Form(""), amount: str = Form(""),
                          method: str = Form("cash"), kind: str = Form("deposit"),
                          memo: str = Form(""), received_on: str = Form(""),
                          db=Depends(get_db)):
    """A customer paid by cash / check / Zelle / Venmo / ACH / card.

    The owner rarely uses Stripe; until now the only way a payment reached
    the books was the Stripe webhook, so most of the money the business took
    in never appeared anywhere. One form: payments row, ledger entry, lead
    marked paid/won.
    """
    require_admin(request)
    try:
        cents = int(round(float((amount or "0").replace("$", "").replace(",", "")) * 100))
    except ValueError:
        return RedirectResponse(url="/pipeline?error=Enter+an+amount+like+1500", status_code=status.HTTP_303_SEE_OTHER)
    lid = int(lead_id) if (lead_id or "").strip().isdigit() else None
    try:
        when = date.fromisoformat(received_on) if received_on.strip() else None
    except ValueError:
        when = None
    actor = current_actor(request) or {}
    try:
        res = today.record_payment(db, lead_id=lid, amount_cents=cents, method=method, kind=kind,
                                   memo=memo, received_on=when, recorded_by=str(actor.get("email") or ""))
    except ValueError as e:
        return RedirectResponse(url=f"/pipeline?error={urllib.parse.quote(str(e))}", status_code=status.HTTP_303_SEE_OTHER)
    note = f"Recorded {_money(cents)} {method} {kind}"
    if not (res.get("ledger") or {}).get("posted", True):
        note += " (books: " + str((res.get("ledger") or {}).get("reason", "not posted"))[:80] + ")"

    # Sync the payer's contact to Zoho Books so future invoices have a customer.
    try:
        if lid:
            with db.cursor() as cur:
                cur.execute("SELECT name, email, phone, address FROM leads WHERE id = %s AND company = 'construction';", (lid,))
                lrow = cur.fetchone()
            if lrow:
                zoho_books_sync.sync_customer_to_zoho(db, {
                    "id": lid, "name": lrow.get("name"), "email": lrow.get("email"),
                    "phone": lrow.get("phone"), "address": lrow.get("address"),
                })
    except Exception as e:
        print(f"[zoho_books_sync] customer sync failed for lead {lid}: {e}", flush=True)

    return RedirectResponse(url=f"/pipeline?saved={urllib.parse.quote(note)}", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/pipeline/move")
async def pipeline_move(
    request: Request,
    stream: str = Form(...),
    item_id: int = Form(...),
    status: str = Form(...),
    db=Depends(get_db),
):
    """Move a card between columns. Used by the board's drag/drop."""
    require_admin(request)
    if stream == "permits":
        if status not in PERMIT_STATUSES:
            raise HTTPException(status_code=400, detail="Unknown permit status")
        with db.cursor() as cur:
            cur.execute("UPDATE job_leads SET status = %s WHERE id = %s;", (status, item_id))
    elif stream == "backlog":
        stage = lead_lifecycle.to_stage(status)
        if stage not in lead_lifecycle.STAGES:
            raise HTTPException(status_code=400, detail="Unknown status")
        with db.cursor() as cur:
            cur.execute("UPDATE leads SET status = %s WHERE id = %s AND source = 'backlog' AND company = 'construction';",
                        (stage, item_id))
    elif stream == "leads":
        stage = lead_lifecycle.to_stage(status)
        if stage not in lead_lifecycle.STAGES:
            raise HTTPException(status_code=400, detail="Unknown status")
        with db.cursor() as cur:
            cur.execute("UPDATE leads SET status = %s WHERE id = %s AND company = 'construction';",
                        (stage, item_id))
    else:
        raise HTTPException(status_code=400, detail="Unknown stream")
    db.commit()
    return JSONResponse(content={"ok": True})


@app.post("/api/skiptrace")
async def api_skiptrace(request: Request, street: str = Form(""), city: str = Form(""),
                       state: str = Form(""), zip_code: str = Form(""),
                       db=Depends(get_db)):
    """Look up the owner of record for an address. Admin-only, cache-first.

    POST rather than GET so the address never lands in access logs, browser
    history, or a Referer header. It is homeowner PII either way.
    """
    require_admin(request)
    _, user_email = require_auth(request)
    return await _skiptrace_result(db, street, city, state, zip_code, user_email)


@app.post("/api/bids/{bid_id}/owner")
async def api_bid_owner(bid_id: int, request: Request, db=Depends(get_db)):
    """Owner of record for the property on a bid card.

    Same waterfall, same cache and same audit as /api/skiptrace -- the address
    just comes off the bid instead of a form. A bid arriving from a property
    manager names the manager, not the owner, and "who actually owns this" is
    the first question worth answering before the price goes out.

    This deliberately does NOT create a lead. Lead sourcing is business contacts
    only (copilot_ops._BLOCKED_CONTACT_DOMAINS); putting a homeowner in the call
    queue because we priced their kitchen would breach that, and the answer here
    is diligence on a bid, not a new prospect.
    """
    require_admin(request)
    _, user_email = require_auth(request)

    bid = bid_opportunities.get_bid(db, bid_id)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")

    parsed = skiptrace_service.parse_address(bid.get("location") or "")
    if not parsed.get("ok"):
        return JSONResponse(status_code=400, content={
            "ok": False, "error": "no_address",
            "detail": "This bid has no street address on it yet. Add one under Location.",
        })

    return await _skiptrace_result(db, parsed["street"], parsed["city"],
                                   parsed["state"], parsed["zipcode"], user_email)


@app.post("/api/bids/{bid_id}/owner/save")
async def api_bid_owner_save(bid_id: int, request: Request,
                             contact_name: str = Form(...),
                             db=Depends(get_db)):
    """Save the looked-up owner of record onto the bid so it shows on the card.

    Writes the assessor's owner to ``owner_of_record``. The ``owner`` column is
    the GC / inviting contractor and is only filled when it is still empty: a
    parcel record names the property owner, which is a different party and must
    never replace the GC who sent the invitation.
    """
    require_admin(request)
    name = (contact_name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="owner name is required")
    with db.cursor() as cur:
        cur.execute("""
            UPDATE bid_opportunities
               SET owner_of_record = %s,
                   owner = CASE WHEN owner IS NULL OR BTRIM(owner) = ''
                                THEN %s ELSE owner END,
                   updated_at = now()
             WHERE id = %s AND company = %s
        """, (name, name, bid_id, _BID_COMPANY))
        ok = cur.rowcount > 0
    db.commit()
    if not ok:
        raise HTTPException(status_code=404, detail="Bid not found")
    return JSONResponse(content={"ok": True})


@app.get("/api/leads/search")
async def lead_search(request: Request, q: str = "", db=Depends(get_db)):
    """Typeahead for the bid card's manual lead link. Admin only."""
    require_admin(request)
    term = (q or "").strip()
    if len(term) < 2:
        return JSONResponse(content={"leads": []})
    like = f"%{term}%"
    with db.cursor() as cur:
        cur.execute(
            "SELECT id, name, email, phone, address, status, project_type "
            "FROM leads WHERE company = 'construction' AND ("
            "  name ILIKE %s OR email ILIKE %s OR phone ILIKE %s OR address ILIKE %s"
            ") ORDER BY created_at DESC LIMIT 12;",
            (like, like, like, like),
        )
        rows = cur.fetchall()
    return JSONResponse(content={"leads": [dict(r) for r in rows]})


@app.post("/api/bids/{bid_id}/link-lead")
async def bid_link_lead(bid_id: int, request: Request, lead_id: str = Form(""),
                        db=Depends(get_db)):
    """Attach (or detach) the customer lead for a bid.

    Imported bids often have no lead row. This is the manual bridge so the bid,
    the project, the portal and the lead timeline point at the same customer.
    Contact fields are filled only where the bid is blank; an existing contact
    is never overwritten.
    """
    require_admin(request)
    bid_opportunities.ensure_schema(db)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")

    raw = (lead_id or "").strip()
    if not raw:
        with db.cursor() as cur:
            cur.execute(
                "UPDATE bid_opportunities SET lead_id = NULL, updated_at = now() "
                "WHERE id = %s AND company = %s;",
                (bid_id, _BID_COMPANY),
            )
        db.commit()
        return JSONResponse(content={"ok": True, "bid_id": bid_id, "linked": None})

    try:
        lid = int(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="lead_id must be a number")

    try:
        bid_costing.ensure_accounting_schema(db)
    except Exception as exc:
        db.rollback()
        print(f"[bids] accounting schema unavailable for lead link: {exc}", flush=True)

    with db.cursor() as cur:
        cur.execute(
            "SELECT id, name, email, phone, address, status "
            "FROM leads WHERE id = %s AND company = 'construction';",
            (lid,),
        )
        lead = cur.fetchone()
        if not lead:
            raise HTTPException(status_code=404, detail="Lead not found")

        cur.execute(
            """UPDATE bid_opportunities SET
                   lead_id = %s,
                   contact_name = COALESCE(NULLIF(contact_name, ''), %s),
                   contact_email = COALESCE(NULLIF(contact_email, ''), %s),
                   contact_phone = COALESCE(NULLIF(contact_phone, ''), %s),
                   updated_at = now()
                 WHERE id = %s AND company = %s;""",
            (lid, lead.get("name") or "", lead.get("email") or "",
             lead.get("phone") or "", bid_id, _BID_COMPANY),
        )
        if (bid.get("status") or "").lower() == "won":
            cur.execute(
                "UPDATE leads SET status = 'won' WHERE id = %s "
                "AND company = 'construction' AND COALESCE(status, '') <> 'lost';",
                (lid,),
            )
        cur.execute(
            "UPDATE projects SET lead_id = %s WHERE bid_id = %s "
            "AND (lead_id IS NULL OR lead_id = %s);",
            (lid, bid_id, lid),
        )
    db.commit()
    return JSONResponse(content={"ok": True, "bid_id": bid_id,
                                 "linked": lid, "lead": dict(lead)})


async def _skiptrace_result(db, street: str, city: str, state: str,
                            zip_code: str, user_email: str) -> JSONResponse:
    """Cache-first owner lookup, shared by the address form and the bid card.

    Cache-first is not an optimisation here, it is the whole design: RentCast's
    free plan allows 50 calls per MONTH, so every repeat lookup -- including a
    repeat miss -- has to come out of the database rather than the provider.
    """
    key = skiptrace_service.normalize_address(street, city, state, zip_code)
    if not key:
        raise HTTPException(status_code=400, detail="street and city are required")

    with db.cursor() as cur:
        skiptrace_service.ensure_schema(cur)

    cached = None
    with db.cursor() as cur:
        cached = skiptrace_service.cache_get(cur, key)
    if cached is not None and (
        cached.get("found") or cached.get("_cache_source") == "hrgeo"
    ):
        cached["found"] = bool(cached.get("found"))
        cached["contact_lookup_available"] = skip_sherpa_service.configured()
        cached["pdl_contact_available"] = pdl_contact_service.configured()
        with db.cursor() as cur:
            skiptrace_service.audit(cur, user_email, key, cached, cached=True)
            cached["known_contacts"] = _known_contacts_for(cur, street, city, state, zip_code)
        db.commit()
        return JSONResponse(content=cached)

    try:
        result = await asyncio.to_thread(
            skiptrace_service.trace_address, street, city, state, zip_code)
    except skiptrace_service.ProviderError as exc:
        logger.warning("Owner lookup provider failure status=%s detail=%s", exc.status, exc.message)
        db.rollback()
        return JSONResponse(status_code=exc.status, content={
            "ok": False, "error": "provider_error", "detail": exc.message,
        })

    with db.cursor() as cur:
        skiptrace_service.cache_put(cur, key, result)
        skiptrace_service.audit(cur, user_email, key, result, cached=False)
        result["known_contacts"] = _known_contacts_for(cur, street, city, state, zip_code)
    result["contact_lookup_available"] = skip_sherpa_service.configured()
    result["pdl_contact_available"] = pdl_contact_service.configured()
    db.commit()
    return JSONResponse(content=result)


@app.post("/api/leads/{lead_id}/notes")
async def update_lead_notes(lead_id: int, request: Request, notes: str = Form(""), db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("UPDATE leads SET notes = %s WHERE id = %s;", (notes, lead_id))
        db.commit()
    return JSONResponse(content={"status": "success"})


@app.post("/api/leads/{lead_id}/touch")
async def record_lead_touch(lead_id: int, request: Request, channel: str = Form(""),
                            detail: str = Form(""), db=Depends(get_db)):
    require_admin(request)
    ch = channel.strip().lower() if channel else "sms"
    if ch not in {"letter", "door-knock", "phone", "sms", "in-person", "email"}:
        ch = "sms"
    if ch == "text":
        ch = "sms"
    detail = (detail or "").strip()
    lead = lead_store.get_lead(db, lead_id, company="construction")
    if not lead:
        return JSONResponse({"ok": False, "error": "Not found"}, status_code=404)
    # Use the package's touch recorder so comms_logs and touch_count stay in
    # sync, then recompute the queue state (first_touch -> contacted/waiting).
    lead_store.record_touch(db, lead_id, ch, detail)
    lead_store.recompute(db, lead_id)
    if request.headers.get("hx-request"):
        return JSONResponse({"ok": True})
    return RedirectResponse(url=request.headers.get("referer") or "/leads",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.get("/api/skiptrace/zip")
async def api_skiptrace_zip(request: Request, street: str = "", city: str = "",
                            state: str = ""):
    """Fill in the ZIP for an address, so the owner lookup stops matching city-wide.

    The page refuses a skip trace without a ZIP because a street-only match can
    resolve to the wrong house and still bill. This uses Census first and ArcGIS
    second, both free and keyless, so it keeps working now that Google geocoding
    returns REQUEST_DENIED. It never guesses: no street-level match means an
    empty zipcode and ok=false, never a city-level fallback.
    """
    require_admin(request)
    import zip_lookup

    try:
        result = zip_lookup.lookup_zip(street, city, state)
    except zip_lookup.ZipLookupError as exc:
        return JSONResponse({"ok": False, "zipcode": "", "error": str(exc)[:300]}, status_code=502)
    return JSONResponse(result)


@app.get("/api/skiptrace/addresses", response_class=HTMLResponse)
async def skiptrace_addresses(request: Request, q: str = "", db=Depends(get_db)):
    """Recent addresses to pick from, so nobody retypes a permit address.

    The per-permit button on the board already knows the address; this is the
    same list for the standalone page. Deliberately a PAGE and not JSON: it
    renders into the form via innerHTML, and every value below is escaped by
    the caller before interpolation.
    """
    require_admin(request)
    with db.cursor() as cur:
        cur.execute(
            "SELECT id, address, city, state, postal_code FROM job_leads "
            "WHERE NOT is_demo AND COALESCE(address,'') <> '' "
            "ORDER BY found_at DESC LIMIT 60;"
        )
        rows = cur.fetchall()
    term = (q or "").strip().lower()
    items = []
    for r in rows:
        parts = _permit_address_parts(r)
        if not parts["ok"]:
            continue
        addr = parts["formatted"]
        if term and term not in addr.lower():
            continue
        items.append(
            f'<option value="{html.escape(str(r["id"]))}" '
            f'data-street="{html.escape(parts["street"], quote=True)}" '
            f'data-city="{html.escape(parts["city"], quote=True)}" '
            f'data-state="{html.escape(parts["state"], quote=True)}" '
            f'data-zip="{html.escape(parts["zipcode"], quote=True)}">'
                     f'{html.escape(addr)}</option>')
    return HTMLResponse(content="".join(items) or
                        '<option value="">No addresses match</option>')


@app.post("/api/job-leads/{permit_id}/skiptrace")
async def permit_skiptrace(permit_id: int, request: Request, db=Depends(get_db)):
    """Look up the owner of record for a permit's address. Admin-only, cache-first.

    The address is read from the permit row rather than posted by the browser.
    The permit feeds never publish an applicant name, so this is the only way a
    permit lead gets one -- and reading the address server-side keeps it out of
    the browser's hands entirely.

    Does not write to the permit. Resolving who owns the house is not the same
    as reaching them, and auto-filling contractor_name here would make an
    unverified owner look like an applied-for permit.
    """
    require_admin(request)
    _, user_email = require_auth(request)

    with db.cursor() as cur:
        cur.execute(
            "SELECT address, city, state, postal_code FROM job_leads WHERE id = %s;",
            (permit_id,),
        )
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="No such permit")
    parsed = _permit_address_parts(row)
    if not parsed["ok"]:
        raise HTTPException(status_code=400,
                            detail=f"Cannot read this permit address ({parsed['why']}).")
    # parsed["zipcode"] is legitimately empty: 217 of 500 permit rows have no
    # ZIP and the provider still resolves them. The response flags that case as
    # low confidence rather than hiding it.

    key = skiptrace_service.normalize_address(parsed["street"], parsed["city"],
                                              parsed["state"], parsed["zipcode"])
    with db.cursor() as cur:
        skiptrace_service.ensure_schema(cur)
        cached = skiptrace_service.cache_get(cur, key)
    if cached is not None and (
        cached.get("found") or cached.get("_cache_source") == "hrgeo"
    ):
        cached["found"] = bool(cached.get("found"))
        cached["contact_lookup_available"] = skip_sherpa_service.configured()
        cached["pdl_contact_available"] = pdl_contact_service.configured()
        with db.cursor() as cur:
            skiptrace_service.audit(cur, user_email, key, cached, cached=True)
        db.commit()
        return JSONResponse(content=cached)

    try:
        result = await asyncio.to_thread(
            skiptrace_service.trace_address,
            parsed["street"], parsed["city"], parsed["state"], parsed["zipcode"])
    except skiptrace_service.ProviderError as exc:
        logger.warning("Owner lookup provider failure status=%s detail=%s", exc.status, exc.message)
        db.rollback()
        return JSONResponse(status_code=exc.status, content={
            "ok": False, "error": "provider_error", "detail": exc.message,
        })

    with db.cursor() as cur:
        skiptrace_service.cache_put(cur, key, result)
        skiptrace_service.audit(cur, user_email, key, result, cached=False)
    result["contact_lookup_available"] = skip_sherpa_service.configured()
    result["pdl_contact_available"] = pdl_contact_service.configured()
    db.commit()
    return JSONResponse(content=result)


@app.post("/api/skiptrace/enrich")
async def skiptrace_enrich(request: Request, company: str = Form("construction"),
                           source: str = Form("permit_finder"),
                           db=Depends(get_db)):
    """Fill in the owner name on every address-only lead, from the cache first.

    Defaults to source='permit_finder'. The first version ran unfiltered over
    every address-only lead, spent 25 of the 50 monthly calls and updated
    nothing: the loose population is mostly completed jobs and the owner's own
    STR properties, which RentCast has no record of. Pass source= for the old
    behaviour.

    Bounded per run because RentCast allows 50 calls per MONTH and that budget is
    shared with instant-quote. Repeat runs are free: a cached address is a table
    read, and a cached MISS is cached too, so a known-empty address is never
    re-spent on.
    """
    require_admin(request)

    def run(cur):
        # `source` used to be dropped here, so the Form field was accepted and
        # then ignored. Passing it through is what the signature and the
        # docstring always described.
        return skiptrace_service.enrich_address_only_leads(cur, company, source=source)

    summary = await asyncio.to_thread(run_with_cursor, db, run)
    db.commit()
    return JSONResponse(content=summary)


def _zoho_mail_status() -> dict:
    """What is actually delivering mail right now, and what is missing.

    Outbound has three possible paths, in the order documents_service tries
    them: the Zoho Mail REST API (needs the mail OAuth scope), the Gmail API
    (works today), then SMTP (usually blocked -- cloud hosts close 25/465/587).
    Inbound is separate: replies land in Zoho because that is where MX points,
    and only IMAP or the Mail API can read them.
    """
    transport = (os.getenv("EMAIL_TRANSPORT") or "gmail").strip().lower()
    api = False
    try:
        import zoho_mail
        api = bool(zoho_mail.available())
    except Exception:
        api = False
    inbox: dict = {"ok": False, "reason": "", "mailbox": ""}
    if api:
        try:
            inbox = zoho_mail.inbox_status()
        except Exception as exc:
            inbox = {"ok": False, "reason": str(exc)[:120], "mailbox": ""}
    if not inbox.get("ok"):
        try:
            import zoho_imap
            imap = zoho_imap.status()
            if imap.get("ok") or not inbox.get("reason"):
                inbox = imap
        except Exception as exc:
            inbox = {"ok": False, "reason": str(exc)[:120], "mailbox": ""}
    sending = "Zoho Mail API" if api else ("Gmail API" if transport in ("gmail", "auto") else "SMTP")
    return {
        "transport": transport,
        "sending": sending,
        "api_ready": api,
        "imap_ok": bool(inbox.get("ok")),
        "imap_via": inbox.get("via") or "IMAP",
        "imap_reason": inbox.get("reason") or "",
        "mailbox": inbox.get("mailbox") or (os.getenv("SMTP_FROM") or ""),
        "smtp_from": os.getenv("SMTP_FROM") or "",
    }


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, db=Depends(get_db)):
    require_admin(request)
    getter = lambda key: _get_setting(db, key)
    configured = resimply_service.configured(getter)
    resimply_status = None
    if configured:
        resimply_status = await asyncio.to_thread(resimply_service.verify, getter)
    # Status probes run off the loop: the OpenAI check is a real (cached)
    # request, and the mail preflight may refresh a token.
    openai_health, mail = await asyncio.gather(
        asyncio.to_thread(settings_status.openai_health),
        asyncio.to_thread(_mail_status_safe),
    )
    is_authed, user_email = require_auth(request)
    otp_env = (os.getenv("OTP_ENABLED") or "").strip().lower()
    banking = settings_status.banking_status(
        direct_deposit.missing(), direct_deposit.enabled(),
        deposit_instructions.details(lambda k: _get_setting(db, k)),
    )
    # Zoho Books status for the settings card: configured, org id set, connected.
    try:
        import zoho_books as _zb
        zoho_books_status = {
            "configured": _zb.zoho_client.is_configured(),
            "org_id": bool(os.getenv("ZOHO_BOOKS_ORG_ID", "").strip()),
            "connected": _zb.zoho_client.is_configured() and bool(os.getenv("ZOHO_BOOKS_ORG_ID", "").strip()),
        }
    except Exception:
        zoho_books_status = {"configured": False, "org_id": False, "connected": False}
    # Zoho Payments webhook status for the settings card.
    zoho_payments_status = {
        "configured": bool(ZOHO_PAYMENTS_WEBHOOK_KEY),
        "webhook_url": f"https://{os.getenv('COMPANY_DOMAIN', 'construction.bizstackperks.com')}/api/payments/zoho/webhook",
        "card_ready": zoho_payments.configured(getter),
        "account_id": bool(zoho_payments.account_id(getter)),
        "widget_key": bool(zoho_payments.api_key(getter)),
        "account_value": zoho_payments.account_id(getter),
        "domain": zoho_payments.domain(getter),
    }
    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        context={
            "user": {"email": user_email},
            "saved": request.query_params.get("saved", ""),
            "error": request.query_params.get("error", ""),
            "skip_sherpa_configured": skip_sherpa_service.configured(),
            "tracerfy_balance": skip_sherpa_service.tracerfy_balance(),
            "docs_email": _docs_recipient(db),
            "resimply_configured": configured,
            "resimply_status": resimply_status,
            "resimply_missing": resimply_service.missing_ids(getter),
            "openai": openai_health,
            "email": settings_status.email_status(mail),
            "phone": settings_status.phone_status(vapi.is_configured(), signalwire.is_configured()),
            "banking": banking,
            "jobs": settings_status.background_jobs(),
            "guardrails": settings_status.outbound_guardrails(),
            "otp_on": _otp_enabled(db),
            "portal_otp_on": portal_service.otp_enabled(db),
            "otp_env_locked": otp_env in ("0", "false", "no", "off", "1", "true", "yes", "on"),
            "zoho": zoho_oauth.status(),
            "zoho_scope_string": ",".join(zoho_oauth.SCOPES),
            "zoho_mail_status": _zoho_mail_status(),
            "zoho_books_status": zoho_books_status,
            "zoho_payments_status": zoho_payments_status,
            "zoho_lists": await asyncio.to_thread(zoho_campaigns.mailing_lists),
            "zoho_list_key": zoho_campaigns.list_key(),
            "call_forwarding": {
                "enabled": (_get_setting(db, "call_forwarding_enabled") or "").lower() in ("1", "true", "yes"),
                "owner_cell": _get_setting(db, "owner_personal_cell") or "",
            },
        },
    )


def _mail_status_safe() -> dict:
    try:
        import loan_outreach
        return loan_outreach.mail_status()
    except Exception as exc:
        return {"ok": False, "detail": f"preflight failed: {exc}", "checked_at": ""}


# --- Live activity monitor ----------------------------------------------------
# One page that shows what every bot is doing right now: phone, text, Copilot,
# background loops, permit intake, and lead flow. Read-only, cheap queries only.


@app.get("/monitor", response_class=HTMLResponse)
async def monitor_page(request: Request, db=Depends(get_db)):
    require_admin(request)
    is_authed, user_email = require_auth(request)
    now = datetime.now(timezone.utc)
    day_ago = now - timedelta(days=1)

    with db.cursor() as cur:
        # Comms activity (phone, text, email) — last 24h
        cur.execute("""
            SELECT channel, direction, count(*) AS c,
                   max(created_at) AS last_at
            FROM comms_logs
            WHERE created_at >= %s
            GROUP BY channel, direction
            ORDER BY channel, direction
        """, (day_ago,))
        comms_by_channel = cur.fetchall()

        # Most recent inbound/outbound voice call
        cur.execute("""
            SELECT channel, direction, sender, recipient, message_body, created_at
            FROM comms_logs
            WHERE channel = 'voice'
            ORDER BY created_at DESC LIMIT 8
        """)
        recent_voice = cur.fetchall()

        # Most recent SMS
        cur.execute("""
            SELECT channel, direction, sender, recipient, message_body, created_at
            FROM comms_logs
            WHERE channel = 'sms'
            ORDER BY created_at DESC LIMIT 8
        """)
        recent_sms = cur.fetchall()

        # Most recent email
        cur.execute("""
            SELECT channel, direction, sender, recipient, message_body, created_at
            FROM comms_logs
            WHERE channel = 'email'
            ORDER BY created_at DESC LIMIT 8
        """)
        recent_email = cur.fetchall()

        # Copilot tool calls — last 24h
        cur.execute("""
            SELECT tool_name, ok, error, called_at
            FROM copilot_tool_log
            WHERE called_at >= %s
            ORDER BY called_at DESC LIMIT 25
        """, (day_ago,))
        copilot_tools = cur.fetchall()

        # Copilot tool summary — counts by tool, last 24h
        cur.execute("""
            SELECT tool_name, count(*) AS calls,
                   count(*) FILTER (WHERE NOT ok) AS failures,
                   max(called_at) AS last_at
            FROM copilot_tool_log
            WHERE called_at >= %s
            GROUP BY tool_name
            ORDER BY calls DESC
        """, (day_ago,))
        copilot_summary = cur.fetchall()

        # Lead counts by status
        cur.execute("""
            SELECT status, count(*) AS c
            FROM leads
            WHERE company = 'construction'
            GROUP BY status
        """)
        leads_by_status = {r["status"]: int(r["c"]) for r in cur.fetchall()}

        # New leads in last 24h
        cur.execute("""
            SELECT count(*) AS c FROM leads
            WHERE company = 'construction' AND created_at >= %s
        """, (day_ago,))
        new_leads_24h = int(cur.fetchone()["c"] or 0)

        # Bid autopilot — last 10 log entries
        cur.execute("""
            SELECT bid_id, kind, ok, note, ran_at
            FROM bid_autopilot_log
            ORDER BY ran_at DESC LIMIT 10
        """)
        bid_autopilot_recent = cur.fetchall()

        # Lead enrichment last run
        cur.execute("""
            SELECT value FROM app_settings WHERE key = 'lead_enrich_last_run'
        """)
        row = cur.fetchone()
        lead_enrich_last_run = row["value"] if row else None

        # Permit stats
        pstats = permit_stats.permit_stats(cur)

    # In-memory background job status (not in DB)
    try:
        import lead_sources
        lead_source_status = dict(_lead_source_status)
    except Exception:
        lead_source_status = {"running": False, "last_run": None, "found": 0, "created": 0, "pushed": 0, "errors": ""}

    try:
        radar_jobs = dict(_radar_jobs)
    except Exception:
        radar_jobs = {}

    # OpenAI health
    openai_h = settings_status.openai_health()

    return templates.TemplateResponse(
        request=request,
        name="monitor.html",
        context={
            "user": {"email": user_email},
            "comms_by_channel": comms_by_channel,
            "recent_voice": recent_voice,
            "recent_sms": recent_sms,
            "recent_email": recent_email,
            "copilot_tools": copilot_tools,
            "copilot_summary": copilot_summary,
            "leads_by_status": leads_by_status,
            "new_leads_24h": new_leads_24h,
            "bid_autopilot_recent": bid_autopilot_recent,
            "lead_enrich_last_run": lead_enrich_last_run,
            "permit_stats": pstats,
            "lead_source_status": lead_source_status,
            "radar_jobs": radar_jobs,
            "openai": openai_h,
            "now": now.isoformat(),
        },
    )


@app.post("/api/settings/security")
async def settings_security(request: Request, otp_enabled: str = Form(""),
                            portal_otp_enabled: str = Form(""),
                            db=Depends(get_db)):
    """Master switches for emailed sign-in codes.

    Owner login and the client portal are separate switches: the portal needs
    its code on by default even if the owner's own login is handled another way.
    """
    require_admin(request)
    _set_setting(db, "otp_enabled", "true" if otp_enabled.lower() in ("on", "1", "true", "yes") else "false")
    _set_setting(db, "portal_otp_enabled",
                 "true" if portal_otp_enabled.lower() in ("on", "1", "true", "yes") else "false")
    return RedirectResponse(url="/settings?saved=security#security", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/settings/zoho-payments")
async def settings_zoho_payments(request: Request, account_id: str = Form(""),
                                 api_key: str = Form(""), domain: str = Form("US"),
                                 clear: str = Form(""), db=Depends(get_db)):
    """Store the Zoho Payments widget credentials without editing Render.

    The widget key is public: it can create a checkout on our page but cannot
    move money or read the account. The account id is not a secret either. The
    server-side OAuth token is separate and still has to be reconnected under
    Settings → Zoho after the ZohoPay scopes are added.
    """
    require_admin(request)
    if (clear or "").strip():
        with db.cursor() as cur:
            cur.execute("DELETE FROM app_settings WHERE key IN "
                        "('zoho_payments_account_id', 'zoho_payments_api_key', "
                        "'zoho_payments_domain');")
        db.commit()
        return RedirectResponse(url="/settings?saved=zoho-payments#zoho-payments",
                                status_code=status.HTTP_303_SEE_OTHER)
    if (account_id or "").strip():
        _set_setting(db, "zoho_payments_account_id", (account_id or "").strip())
    if (api_key or "").strip():
        _set_setting(db, "zoho_payments_api_key", (api_key or "").strip())
    if (domain or "").strip():
        _set_setting(db, "zoho_payments_domain", (domain or "US").strip().upper())
    return RedirectResponse(url="/settings?saved=zoho-payments#zoho-payments",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/settings/tracerfy")
async def settings_tracerfy(request: Request, api_key: str = Form(""),
                            clear: str = Form(""), db=Depends(get_db)):
    """Save the Tracerfy key without editing the server environment.

    The env var still wins if set; this is the in-app fallback and the only
    place the owner needs to touch. Instant lookup needs no webhook.
    """
    require_admin(request)
    if (clear or "").strip():
        with db.cursor() as cur:
            cur.execute("DELETE FROM app_settings WHERE key = 'tracerfy_api_key';")
        db.commit()
    elif (api_key or "").strip():
        _set_setting(db, "tracerfy_api_key", (api_key or "").strip())
    skip_sherpa_service._KEY_CACHE.update({"at": 0.0, "value": ""})
    skip_sherpa_service._BALANCE_CACHE.update({"at": 0.0, "value": None})
    return RedirectResponse(url="/settings?saved=tracerfy#owner-lookup",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/settings/resimply")
async def save_resimply_settings(request: Request, db=Depends(get_db)):
    require_admin(request)
    form = await request.form()
    fields = {
        "resimply_api_token": resimply_service.TOKEN_SETTING,
        "resimply_campaign_id": "resimply_campaign_id",
        "resimply_market_id": "resimply_market_id",
        "resimply_pipeline_id": "resimply_pipeline_id",
        "resimply_status_id": "resimply_status_id",
    }
    for field, key in fields.items():
        value = (form.get(field) or "").strip()
        if value:
            _set_setting(db, key, value)
    if form.get("clear_resimply"):
        with db.cursor() as cur:
            cur.execute("DELETE FROM app_settings WHERE key = ANY(%s);",
                        (list(fields.values()),))
            db.commit()
    return RedirectResponse(url="/settings", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/settings/banking")
async def save_banking_settings(request: Request, pnc_account_last4: str = Form(""),
                                pnc_routing_number: str = Form(""),
                                zelle_handle: str = Form(""), pnc_account_number: str = Form(""),
                                pnc_docs_email: str = Form(""),
                                db=Depends(get_db)):
    """Store what clients are told to pay, and the account payroll leaves from.

    Zelle handle first, ACH second: both land in the same PNC business checking
    account, so a client whose bank caps Zelle can still pay. The routing number
    goes through the same ABA checksum as crew accounts, and the account number
    is stored Fernet-encrypted under BANK_ENCRYPTION_KEY. The owner UI only ever
    shows the last four digits; the full number appears on the client's deposit
    page, which is the whole reason it is stored.
    """
    require_admin(request)
    digits = lambda raw: "".join(ch for ch in (raw or "") if ch.isdigit())
    last4 = digits(pnc_account_last4)[-4:]
    routing = digits(pnc_routing_number)
    account = digits(pnc_account_number)
    zelle = (zelle_handle or "").strip()
    if last4 and len(last4) != 4:
        return RedirectResponse(url="/settings?error=Last+four+must+be+4+digits#banking",
                                status_code=status.HTTP_303_SEE_OTHER)
    if routing and not direct_deposit.valid_routing(routing):
        return RedirectResponse(
            url="/settings?error=That+routing+number+isn%27t+valid.+It%27s+the+9-digit+number+on+the+bottom-left+of+a+check.#banking",
            status_code=status.HTTP_303_SEE_OTHER)
    if zelle and not deposit_instructions.normalize_zelle(zelle):
        return RedirectResponse(
            url="/settings?error=Zelle+handle+must+be+a+phone+number+or+an+email+address#banking",
            status_code=status.HTTP_303_SEE_OTHER)
    if account and not (4 <= len(account) <= 17):
        return RedirectResponse(
            url="/settings?error=Account+number+should+be+4+to+17+digits#banking",
            status_code=status.HTTP_303_SEE_OTHER)
    if account and not routing:
        return RedirectResponse(
            url="/settings?error=Add+the+routing+number+with+the+account+number#banking",
            status_code=status.HTTP_303_SEE_OTHER)
    docs_email = (pnc_docs_email or "").strip()
    if docs_email and ("@" not in docs_email or " " in docs_email):
        return RedirectResponse(
            url="/settings?error=The+documents+email+must+be+a+single+email+address#banking",
            status_code=status.HTTP_303_SEE_OTHER)
    try:
        deposit_instructions.save(lambda k, v: _set_setting(db, k, v), zelle, routing, account)
    except deposit_instructions.NotConfigured as e:
        return RedirectResponse(url=f"/settings?error={urllib.parse.quote(str(e))}#banking",
                                status_code=status.HTTP_303_SEE_OTHER)
    if docs_email:
        _set_setting(db, PNC_DOCS_EMAIL_KEY, docs_email)
    if last4:
        _set_setting(db, "pnc_account_last4", last4)
    return RedirectResponse(url="/settings?saved=banking#banking", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/settings/call-forwarding")
async def save_call_forwarding_settings(request: Request,
                                        call_forwarding_enabled: str = Form(""),
                                        owner_personal_cell: str = Form(""),
                                        db=Depends(get_db)):
    """Store call forwarding preferences.

    When enabled, inbound calls during business hours (8am-7pm ET, Mon-Sat) are
    forwarded to the owner's personal cell. After hours, the AI assistant handles
    all calls 24/7. The owner can toggle this on/off from the dashboard.
    """
    require_admin(request)
    
    # Parse forwarding enabled (checkbox sends "on" when checked, nothing when unchecked)
    forwarding_enabled = (call_forwarding_enabled or "").lower() in ("1", "true", "yes", "on")
    _set_setting(db, "call_forwarding_enabled", "true" if forwarding_enabled else "false")
    
    # Store owner's personal cell number (strip non-digits, ensure E.164 format)
    cell_digits = "".join(ch for ch in (owner_personal_cell or "") if ch.isdigit())
    if cell_digits:
        if len(cell_digits) == 10:
            cell_e164 = f"+1{cell_digits}"
        elif len(cell_digits) == 11 and cell_digits.startswith("1"):
            cell_e164 = f"+{cell_digits}"
        else:
            cell_e164 = f"+{cell_digits}"
        _set_setting(db, "owner_personal_cell", cell_e164)
    
    status_msg = "enabled" if forwarding_enabled else "disabled"
    return RedirectResponse(
        url=f"/settings?saved=call-forwarding ({status_msg})#call-forwarding",
        status_code=status.HTTP_303_SEE_OTHER,
    )


# --- Admin: lead inbox (SQLite-backed) --------------------------------------
@app.get("/admin/leads", response_class=HTMLResponse)
async def admin_leads_page(request: Request, status: str = ""):
    """Owner-only lead inbox. Reads from the SQLite mirror so it works even
    when Postgres is unreachable."""
    require_admin(request)
    leads = leads_db.list_leads(status=status or None, limit=500)
    counts = {
        "total": leads_db.count_leads(),
        "new": leads_db.count_leads(status="new"),
        "read": leads_db.count_leads(status="read"),
    }
    return templates.TemplateResponse(request=request, name="admin_leads.html", context={
        "leads": leads, "counts": counts, "status_filter": status,
    })


@app.post("/api/admin/leads/{lead_id}/read")
async def admin_mark_lead_read(lead_id: int, request: Request):
    require_admin(request)
    leads_db.mark_read(lead_id)
    return JSONResponse(content={"ok": True})


@app.post("/api/admin/leads/mark-all-read")
async def admin_mark_all_read(request: Request):
    require_admin(request)
    leads_db.mark_all_read()
    return JSONResponse(content={"ok": True})


# --- Admin: PNC Bank CSV importer ------------------------------------------
import base64 as _b64

@app.get("/admin/tax/import", response_class=HTMLResponse)
async def admin_tax_import_get(request: Request, db=Depends(get_db)):
    """Upload page for the PNC PINACLE CSV → transactions pipeline."""
    require_admin(request)
    return templates.TemplateResponse(request=request, name="admin_tax_import.html", context={
        "error": None, "success": False, "inserted_count": 0,
        "skipped_duplicate": 0, "skipped_transfer": 0, "skipped_payout": 0,
        "preview_rows": [], "counts": {}, "csv_base64": "",
    })


@app.post("/admin/tax/import", response_class=HTMLResponse)
async def admin_tax_import_post(request: Request, db=Depends(get_db)):
    """Two-stage: ``action=preview`` parses and classifies rows without writing;
    ``action=commit`` re-parses from a base64 cache (the browser cannot hold
    the original UploadFile across a submit) and writes the rows the owner
    left marked as 'new'. Owner overrides to ``business_unit`` come back as
    ``tag_<tx_hash>`` form fields.
    """
    require_admin(request)
    ctx_base = {
        "error": None, "success": False, "inserted_count": 0,
        "skipped_duplicate": 0, "skipped_transfer": 0, "skipped_payout": 0,
        "preview_rows": [], "counts": {}, "csv_base64": "",
    }

    form = await request.form()
    action = (form.get("action") or "").strip()

    # --- Commit path: rehydrate the bytes from the hidden base64 field ------
    if action == "commit":
        raw_b64 = (form.get("csv_base64") or "").strip()
        if not raw_b64:
            ctx_base["error"] = "Session expired — re-upload the CSV."
            return templates.TemplateResponse(request=request, name="admin_tax_import.html", context=ctx_base)
        try:
            raw_bytes = _b64.b64decode(raw_b64)
        except Exception:
            ctx_base["error"] = "Corrupt upload cache — re-upload the CSV."
            return templates.TemplateResponse(request=request, name="admin_tax_import.html", context=ctx_base)

        rows, parse_errors = pnc_importer.parse_csv(raw_bytes)
        if parse_errors and not rows:
            ctx_base["error"] = "; ".join(parse_errors)
            return templates.TemplateResponse(request=request, name="admin_tax_import.html", context=ctx_base)

        preview = pnc_importer.classify_for_preview(rows, db)

        # Collect owner overrides: any form field starting with ``tag_`` is a
        # hash→business_unit override.
        forced_tags: dict[str, str] = {}
        for key, value in form.multi_items():
            if key.startswith("tag_") and value:
                forced_tags[key[4:]] = str(value)

        inserted = pnc_importer.save_rows(db, preview["rows"], forced_tags=forced_tags)
        ctx_base.update({
            "success": True,
            "inserted_count": inserted,
            "skipped_duplicate": preview["counts"].get("duplicate", 0),
            "skipped_transfer": preview["counts"].get("internal_transfer", 0),
            "skipped_payout": preview["counts"].get("website_payout", 0),
        })
        return templates.TemplateResponse(request=request, name="admin_tax_import.html", context=ctx_base)

    # --- Preview path: read the uploaded file and classify ------------------
    upload = form.get("csv_file")
    if not upload or not hasattr(upload, "read"):
        ctx_base["error"] = "No CSV file uploaded."
        return templates.TemplateResponse(request=request, name="admin_tax_import.html", context=ctx_base)

    raw_bytes = await upload.read()
    if not raw_bytes:
        ctx_base["error"] = "Uploaded file is empty."
        return templates.TemplateResponse(request=request, name="admin_tax_import.html", context=ctx_base)

    rows, parse_errors = pnc_importer.parse_csv(raw_bytes)
    if parse_errors and not rows:
        ctx_base["error"] = "; ".join(parse_errors)
        return templates.TemplateResponse(request=request, name="admin_tax_import.html", context=ctx_base)

    preview = pnc_importer.classify_for_preview(rows, db)
    ctx_base.update({
        "preview_rows": preview["rows"],
        "counts": preview["counts"],
        "csv_base64": _b64.b64encode(raw_bytes).decode("ascii"),
    })
    return templates.TemplateResponse(request=request, name="admin_tax_import.html", context=ctx_base)


def _actor_label(request: Request) -> str:
    """Who to record in an audit row. Best-effort; never raises.

    The audit trail is what makes holding homeowner contact details defensible,
    so the actor has to be recorded even when the session carries no email. The
    fallback is the request IP -- real but less useful -- rather than a blank
    or a fabricated identity.
    """
    # require_admin already proved an admin session exists, so an email is
    # normally available here. The cookie is the fallback for the older admin
    # path; the IP is the last resort.
    try:
        actor = current_actor(request)
        if actor and actor.get("email"):
            return str(actor["email"])[:255]
        legacy = request.cookies.get("user_email")
        if legacy:
            return str(legacy)[:255]
    except Exception:
        pass
    client = getattr(request, "client", None)
    host = getattr(client, "host", "") if client else ""
    return f"ip:{host}" if host else "unknown"


@app.get("/api/skiptrace/pdl-status")
async def skiptrace_pdl_status(request: Request):
    """Is the PDL contact layer usable? Admin-only, and spends nothing.

    The page needs this to decide whether to offer the button at all, so a
    misconfigured key shows as "not available" rather than a failed click.
    """
    require_admin(request)
    return JSONResponse(content={
        "pdl_configured": pdl_contact_service.configured(),
        "rentcast_configured": property_service.is_configured(),
        "skip_sherpa_configured": skip_sherpa_service.configured(),
    })


@app.post("/api/skiptrace/pdl-contact")
async def skiptrace_pdl_contact(request: Request, street: str = Form(""),
                                city: str = Form(""), state: str = Form(""),
                                zip_code: str = Form(""), permit_id: str = Form(""),
                                db=Depends(get_db)):
    """Email/phone for one address via PDL, after an explicit click.

    The counterpart to /api/skiptrace/contact. That route bills Skip Sherpa per
    lookup; this one uses the PDL key that is already configured, which is what
    the parcel lookup cannot supply and what commit c4a77ae removed by accident.

    One address per click, no batch path: PDL bills per person search. A ZIP is
    required, because without one PDL can match at city level and hand back a
    neighbour's contact details.
    """
    require_admin(request)
    if permit_id:
        try:
            selected_id = int(permit_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid permit selection")
        with db.cursor() as cur:
            cur.execute(
                "SELECT address, city, state, postal_code FROM job_leads "
                "WHERE id = %s AND NOT is_demo;",
                (selected_id,),
            )
            row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="No such permit")
        parsed = _permit_address_parts(row)
        if not parsed["ok"]:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot read that permit's address ({parsed['why']}).",
            )
        street, city = parsed["street"], parsed["city"]
        state, zip_code = parsed["state"], parsed["zipcode"]

    if not pdl_contact_service.configured():
        return JSONResponse(status_code=400, content={
            "ok": False, "error": "pdl_not_configured",
            "detail": ("Email/phone lookup needs PDL_API_KEY. Owner names are still "
                       "available from free public parcels. No lookup was made."),
        })

    def run(cur):
        # The owner name is free (HRGEO/RentCast) and tells a human whose door
        # this is before spending a PDL search on it. Best-effort: if the parcel
        # layer is down the PDL search is still worth making.
        owner_name = ""
        try:
            trace = skiptrace_service.trace_address(
                street.strip(), city.strip(), state.strip().upper(), zip_code.strip()
            )
            if trace.get("found"):
                owner_name = trace.get("owner_of_record") or ""
        except Exception:
            owner_name = ""

        result = pdl_contact_service.lookup(
            street.strip(), city.strip(), state.strip().upper(), zip_code.strip(),
            owner_name=owner_name, cur=cur,
            requested_by=_actor_label(request),
        )
        return result

    try:
        result = await asyncio.to_thread(lambda: run_with_cursor(db, run))
    except Exception as exc:
        logger.warning("PDL contact lookup failed: %s", exc)
        db.rollback()
        return JSONResponse(status_code=502, content={
            "ok": False, "error": "pdl_lookup_failed", "detail": str(exc)[:300],
        })
    db.commit()
    return JSONResponse(content=result)


@app.post("/api/skiptrace/contact")
async def skiptrace_contact(request: Request, street: str = Form(""),
                            city: str = Form(""), state: str = Form(""),
                            zip_code: str = Form(""), permit_id: str = Form(""),
                            db=Depends(get_db)):
    """Find contact channels only after an explicit user click."""
    require_admin(request)
    if permit_id:
        try:
            selected_id = int(permit_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid permit selection")
        with db.cursor() as cur:
            cur.execute(
                "SELECT address, city, state, postal_code FROM job_leads "
                "WHERE id = %s AND NOT is_demo;",
                (selected_id,),
            )
            row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="No such permit")
        parsed = _permit_address_parts(row)
        if not parsed["ok"]:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot read that permit's address ({parsed['why']}).",
            )
        street, city = parsed["street"], parsed["city"]
        state, zip_code = parsed["state"], parsed["zipcode"]

    if not skip_sherpa_service.configured():
        return JSONResponse(status_code=400, content={
            "ok": False,
            "error": "contact_lookup_not_configured",
            "detail": (
                "Owner names are available from free public parcels. Phone and email "
                "lookup needs TRACERFY_API_KEY; no contact lookup was made."
            ),
        })
    if not (street or "").strip() or not (city or "").strip():
        raise HTTPException(status_code=400, detail="Street and city are required")
    if not (zip_code or "").strip():
        return JSONResponse(status_code=400, content={
            "ok": False,
            "error": "zip_required",
            "detail": (
                "Phone/email lookup needs the full address including ZIP to avoid "
                "matching the wrong property. No credit was spent."
            ),
            "credit_spent": False,
        })
    try:
        result = await asyncio.to_thread(
            skip_sherpa_service.trace,
            street.strip(), city.strip(), state.strip().upper(), zip_code.strip(),
        )
    except skip_sherpa_service.ProviderError as exc:
        logger.warning("Owner contact provider failure status=%s detail=%s", exc.status, exc.message)
        db.rollback()
        return JSONResponse(status_code=exc.status, content={
            "ok": False,
            "error": "contact_provider_error",
            "detail": exc.message,
            "credit_spent": exc.spendable,
        })
    return JSONResponse(content=result)


@app.post("/api/skiptrace/parcel-contact")
async def skiptrace_parcel_contact(request: Request, parcel_id: str = Form(""),
                                   county: str = Form(""), state: str = Form(""),
                                   permit_id: str = Form(""), db=Depends(get_db)):
    """Tracerfy APN lookup. 5 credits per hit, free on a miss.

    County + state are required by the provider; the APN's # prefix is optional.
    A permit id is only used to fill a missing state, never to change the APN.
    """
    require_admin(request)
    if not skip_sherpa_service.configured():
        return JSONResponse(status_code=400, content={
            "ok": False, "error": "contact_lookup_not_configured",
            "detail": "APN lookup needs Tracerfy. Save the API key in Settings → Owner lookup.",
        })
    apn = (parcel_id or "").strip().lstrip("#").strip()
    county = (county or "").strip()
    state = (state or "").strip().upper()
    if permit_id and not state:
        try:
            with db.cursor() as cur:
                cur.execute("SELECT state FROM job_leads WHERE id = %s AND NOT is_demo;",
                            (int(permit_id),))
                row = cur.fetchone()
            state = ((row or {}).get("state") or "").strip().upper()
        except Exception:
            db.rollback()
    if not apn or not county or len(state) != 2:
        return JSONResponse(status_code=400, content={
            "ok": False, "error": "parcel_fields_required",
            "detail": "APN, county and a 2-letter state are required. No lookup was made.",
        })
    try:
        result = await asyncio.to_thread(
            skip_sherpa_service.trace_parcel, apn, county, state)
    except skip_sherpa_service.ProviderError as exc:
        logger.warning("APN contact provider failure status=%s detail=%s", exc.status, exc.message)
        db.rollback()
        return JSONResponse(status_code=exc.status, content={
            "ok": False, "error": "contact_provider_error",
            "detail": exc.message, "credit_spent": exc.spendable,
        })
    return JSONResponse(content=result)


def _owner_draft_body(owner: str, address: str, property_data: dict) -> str:
    first = (owner or "there").split()[0]
    detail = []
    if property_data.get("year_built"):
        detail.append(f"built in {property_data['year_built']}")
    if property_data.get("square_footage"):
        detail.append(f"{int(property_data['square_footage']):,} sq ft")
    listed_property = (
        "The public assessor record lists it as " + ", ".join(detail) + ".\n\n"
        if detail else ""
    )
    return (
        f"Hi {first},\n\n"
        f"I'm reaching out about the property at {address}. I'm a local contractor "
        "and wanted to introduce myself in case you need help with a renovation "
        f"or repair.\n\n{listed_property}"
        "If this is not relevant, let me know and I won't follow up.\n\n"
        f"Thanks,\n{brand.short_name()}"
    )


def _matching_construction_lead(cur, address: str, street: str, city: str,
                                state: str, zip_code: str, source_address: str = ""):
    """Match an existing lead by parsed situs address, not display formatting."""
    number = (street.split() or [""])[0]
    if not number:
        return None
    if source_address:
        cur.execute(
            "SELECT id, name, email, phone, status, address FROM leads "
            "WHERE company = 'construction' AND status <> 'lost' "
            "AND LOWER(BTRIM(COALESCE(address,''))) = LOWER(BTRIM(%s)) "
            "ORDER BY id LIMIT 2;",
            (source_address,),
        )
        exact_matches = cur.fetchall()
        if len(exact_matches) == 1:
            return exact_matches[0]
    cur.execute(
        "SELECT id, name, email, phone, status, address FROM leads "
        "WHERE company = 'construction' AND status <> 'lost' "
        "AND address IS NOT NULL AND POSITION(%s IN LOWER(address)) > 0 "
        "ORDER BY id LIMIT 250;",
        (number.lower(),),
    )
    expected = skiptrace_service.normalize_address(street, city, state)
    expected_zip = (zip_code or "").strip()[:5]
    for lead in cur.fetchall():
        parsed = skiptrace_service.parse_address(lead.get("address") or "")
        if not parsed.get("ok"):
            continue
        candidate = skiptrace_service.normalize_address(
            parsed["street"], parsed["city"], parsed["state"]
        )
        candidate_zip = parsed.get("zipcode", "")[:5]
        if candidate == expected and (
            not expected_zip or not candidate_zip or candidate_zip == expected_zip
        ):
            return lead
    return None


@app.post("/api/skiptrace/save")
async def skiptrace_save(request: Request, owner_name: str = Form(""),
                         email: str = Form(""), phone: str = Form(""),
                         street: str = Form(""), city: str = Form(""),
                         state: str = Form(""), zip_code: str = Form(""),
                         permit_id: str = Form(""), property_json: str = Form(""),
                         push_resimply: str = Form(""),
                         db=Depends(get_db)):
    """Save reviewed owner details to a lead and stage, but never send, email."""
    require_admin(request)
    owner, email, phone = (owner_name or "").strip(), (email or "").strip(), (phone or "").strip()
    if not owner:
        raise HTTPException(status_code=400, detail="No owner name to save")
    if not email and not phone:
        raise HTTPException(status_code=400, detail="Save requires an email address or phone number")

    try:
        property_data = json.loads(property_json) if property_json else {}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Property details were malformed") from exc
    if not isinstance(property_data, dict):
        raise HTTPException(status_code=400, detail="Property details were malformed")

    source_address = ""
    address = ""
    if permit_id:
        try:
            selected_id = int(permit_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid permit selection")
        with db.cursor() as cur:
            cur.execute(
                "SELECT address, city, state, postal_code, permit_number, work_type, job_description "
                "FROM job_leads WHERE id = %s AND NOT is_demo;",
                (selected_id,),
            )
            permit = cur.fetchone()
        if not permit:
            raise HTTPException(status_code=404, detail="No such permit")
        parsed = _permit_address_parts(permit)
        if not parsed["ok"]:
            raise HTTPException(status_code=400, detail="The selected permit has no usable address")
        street, city = parsed["street"], parsed["city"]
        state, zip_code = parsed["state"], parsed["zipcode"]
        source_address = (permit.get("address") or "").strip()
        address = parsed["formatted"]
    else:
        address = ", ".join(part for part in [
            street.strip(), city.strip(),
            " ".join(value for value in [state.strip(), zip_code.strip()] if value),
        ] if part)
    parsed = skiptrace_service.parse_address(address)
    if not parsed["ok"]:
        raise HTTPException(status_code=400, detail="Enter a complete property address")

    existing = None
    with db.cursor() as cur:
        existing = _matching_construction_lead(
            cur, address, parsed["street"], parsed["city"], parsed["state"],
            parsed["zipcode"], source_address=source_address,
        )
        if existing:
            replace_name = skiptrace_service.is_placeholder_name(existing.get("name"))
            cur.execute(
                "UPDATE leads SET "
                "name = CASE WHEN %s THEN %s ELSE name END, "
                "email = CASE WHEN %s <> '' AND (BTRIM(COALESCE(email,'')) = '' "
                "OR LOWER(COALESCE(email,'')) LIKE '%%@lead.local') THEN %s ELSE email END, "
                "phone = CASE WHEN %s <> '' AND BTRIM(COALESCE(phone,'')) = '' "
                "THEN %s ELSE phone END "
                "WHERE id = %s RETURNING id, name, email, phone, status, address;",
                (replace_name, owner, email, email, phone, phone, existing["id"]),
            )
            lead = cur.fetchone()
            created = False
        else:
            description = (
                "Owner/contact details researched from the public parcel record "
                "and the selected contact lookup."
            )
            cur.execute(
                "INSERT INTO leads (name, phone, email, project_type, address, description, "
                "source, status, company) "
                "VALUES (%s, %s, %s, 'Property inquiry', %s, %s, 'permit_finder', "
                "'new', 'construction') "
                "RETURNING id, name, email, phone, status, address;",
                (owner, phone, email, address, description),
            )
            lead = cur.fetchone()
            created = True
        db.commit()

    draft_staged = False
    if (lead.get("email") or "").strip():
        draft_staged = auto_reply._stage_draft(
            db, lead["id"], "construction", "email", lead["email"],
            _owner_draft_body(owner, address, property_data),
        )

    pushed = None
    if push_resimply:
        try:
            pushed = resimply_service.push_lead(
                name=owner, email=lead.get("email") or email,
                phone=lead.get("phone") or phone, address=lead.get("address") or address,
                comment="Owner details reviewed from a public parcel record.",
                get_setting=lambda key: _get_setting(db, key),
            )
        except resimply_service.ResimplyError as exc:
            pushed = {"ok": False, "error": exc.message, "auth": exc.auth}

    return JSONResponse(content={
        "ok": True,
        "created": created,
        "lead_id": lead["id"],
        "saved": {
            "name": lead.get("name"), "email": lead.get("email"),
            "phone": lead.get("phone"), "address": lead.get("address"),
        },
        "status": lead.get("status"),
        "draft_staged": draft_staged,
        "note": (
            "Added to Leads and staged an email draft for your review. Nothing was sent."
            if created and draft_staged else
            "Contact saved to Leads. Nothing was sent."
        ),
        "resimply": pushed,
    })


@app.post("/api/permit/enrich")
async def permit_enrich_endpoint(request: Request, email: str = Form(""), db=Depends(get_db)):
    """Enrich a permit tracking email into permit details. Admin-only."""
    require_admin(request)
    result = permit_enricher.enrich((email or "").strip())
    return JSONResponse(content=result)


def run_with_cursor(db, fn):
    """Run fn(cur) on a fresh cursor and return its result.

    The trace blocks on urllib, so it cannot run on the event loop; the cursor
    is created here because a psycopg connection is not safe to share across
    threads.
    """
    with db.cursor() as cur:
        return fn(cur)


@app.post("/api/email/fetch")
async def email_fetch(request: Request, cap: int = Form(0),
                      commit: str = Form(""), db=Depends(get_db)):
    """Look up a published email for named leads that have none.

    Admin only, DRY RUN unless commit=1, and off entirely unless
    EMAIL_FETCH_MAX > 0 is set as a service variable. That triple gate is
    deliberate: this walks out to public web pages, so it must be a
    conscious act, not something a stray scheduler can start.

    Returns the leads it examined, the ones it could resolve, and the ones
    with no public footprint -- the miss list matters as much as the hits.
    """
    require_admin(request)
    actor = current_actor(request) or {}
    dry = (commit or "").strip().lower() not in ("1", "true", "yes", "on")

    def run(cur):
        return email_fetcher.fetch_for_leads(
            cur, requested_by=actor.get("email") or "owner",
            cap=(cap or None), dry_run=dry,
        )

    summary = await asyncio.to_thread(run_with_cursor, db, run)
    db.commit()
    return JSONResponse(content=summary)


@app.post("/api/leads/{lead_id}/draft-email")
async def draft_email_route(lead_id: int, request: Request, db=Depends(get_db)):
    """Stage a ready-to-send draft on a lead, using its traced owner name.

    Staging only -- it does not send. Pressing send is a separate, explicit call
    to send-once, because a draft that sends itself on generation is one more
    step from the three-emails-in-thirty-seconds incident in 76d6a01.
    """
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT id, name, email, address FROM leads WHERE id = %s;", (lead_id,))
        lead = cur.fetchone()
    if not lead:
        raise HTTPException(status_code=404, detail="No such lead")
    if not (lead.get("email") or "").strip():
        raise HTTPException(status_code=400,
                            detail="This lead has no email address yet. Add one before drafting.")

    owner = (lead.get("name") or "").strip() or "there"
    first = owner.split()[0] if owner else "there"
    subject = f"Hello from {brand.short_name()}"
    body = (
        f"Hi {first},\n\n"
        f"I hope this message finds you well! I'm reaching out from Buildstack "
        f"Construction, as we noticed your property at {lead.get('address') or ''}. "
        f"If you're considering any renovations or improvements, we'd love to help "
        f"you with your project.\n\n"
        f"Feel free to reply to this email or give us a call at "
        f"+1 (757) 846-9275 to discuss your ideas!\n\n"
        f"Best regards,\n"
        f"{brand.short_name()}"
    )
    with db.cursor() as cur:
        cur.execute("UPDATE leads SET draft_reply = %s WHERE id = %s;",
                    (f"{subject}\n{body}", lead_id))
        db.commit()
    return JSONResponse(content={"ok": True, "staged": True, "lead_id": lead_id,
                                 "subject": subject, "to": lead.get("email")})


@app.post("/api/leads/{lead_id}/clear-draft")
async def clear_draft_route(lead_id: int, request: Request, db=Depends(get_db)):
    """Discard a staged draft without sending it.

    send-once stages the text into draft_reply before firing. If the send is
    blocked -- no transport, cap reached, lead already contacted -- the draft
    stays behind, and fire-all-drafts would later try to send it. That is how a
    half-finished send turns into an unexpected one. This is the manual undo.
    """
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("UPDATE leads SET draft_reply = NULL WHERE id = %s RETURNING id;", (lead_id,))
        row = cur.fetchone()
        db.commit()
    if not row:
        raise HTTPException(status_code=404, detail="No such lead")
    return JSONResponse(content={"ok": True, "cleared": True, "lead_id": lead_id})


@app.post("/api/leads/{lead_id}/send-once")
async def send_once_route(lead_id: int, request: Request, subject: str = Form(""),
                          body: str = Form(""), db=Depends(get_db)):
    """Send one owner-written email to one lead. Admin-only.

    This is the "send a specific message I typed" capability that did not exist.
    fire_lead_draft could only send a draft the automated sweep had staged, and
    nothing could stage one by hand, so a hand-written message had no way out.

    It stages the text into draft_reply and then calls fire_lead_draft rather
    than sending directly. That is deliberate: every guard lives in
    fire_lead_draft -- contact_policy_allows (one touch per lead, across
    channels), _channel_allowed (daily caps), the recipient scrub, and the
    comms_logs write. Reusing it means this route cannot drift from the policy
    the rest of the bot obeys, which is exactly how the send path in 76d6a01
    came to be unguarded in the first place.

    force is NOT passed. A lead that already ignored us, or that has had its
    one timed follow-up, stays blocked here the same as anywhere else.
    """
    require_admin(request)
    subject = (subject or "").strip()
    body = (body or "").strip()
    if not subject or not body:
        raise HTTPException(status_code=400, detail="subject and body are both required")
    if len(body) > 15000:
        raise HTTPException(status_code=400, detail="body is too long")

    with db.cursor() as cur:
        cur.execute("SELECT id, name, email FROM leads WHERE id = %s;", (lead_id,))
        lead = cur.fetchone()
    if not lead:
        raise HTTPException(status_code=404, detail="No such lead")
    if not (lead.get("email") or "").strip():
        raise HTTPException(status_code=400, detail="That lead has no email address")

    # draft_reply is "subject\nbody"; fire_lead_draft splits on the first
    # newline to recover the two.
    with db.cursor() as cur:
        cur.execute("UPDATE leads SET draft_reply = %s WHERE id = %s;", (f"{subject}\n{body}", lead_id))
        db.commit()

    result = await asyncio.to_thread(auto_reply.fire_lead_draft, db, "construction", lead_id)

    # fire_lead_draft only clears draft_reply on a real send. If it was blocked
    # -- no transport, cap reached, lead already contacted -- the text is left
    # sitting on the lead, and fire-all-drafts would later send it as if the
    # owner had staged it. Clear it here so a blocked send leaves no trace.
    if not result.get("sent"):
        try:
            with db.cursor() as cur:
                cur.execute("UPDATE leads SET draft_reply = NULL WHERE id = %s;", (lead_id,))
                db.commit()
        except Exception as exc:
            print(f"[send-once] could not clear staged draft on lead {lead_id}: {exc}", flush=True)

    return JSONResponse(content={
        "sent": bool(result.get("sent")),
        "channel": result.get("channel"),
        "why": result.get("why", ""),
        "to": lead.get("email"),
        "draft_cleared": not result.get("sent"),
    })


@app.post("/api/leads/{lead_id}/fire-draft")
async def fire_lead_draft_route(lead_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    # Off the event loop: one send can pay a full transport timeout, and a
    # blocked mailbox made those long enough to freeze every other page.
    result = await asyncio.to_thread(auto_reply.fire_lead_draft, db, "construction", lead_id)
    if request.headers.get("hx-request"):
        return JSONResponse(content={"status": "fired" if result.get("sent") else "blocked", "why": result.get("why", "")})
    return RedirectResponse(url=request.headers.get("referer") or "/leads", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/api/bot/health")
async def bot_health_route(request: Request, db=Depends(get_db)):
    """Owner glance: bot activity right now as JSON (no log scrolling).

    Admin-only: the response names repeat recipients, which is customer PII.
    The dashboard calls it with the owner session cookie. It also reports how
    many review drafts were sent today (email + text, honoring the daily caps),
    how many leads are still staged with a draft, and today's send counts per
    channel.
    """
    require_admin(request)
    try:
        data = auto_reply.bot_health(db)
        # The leads page polls this while a fire-all sweep runs, so the owner
        # can see how many of the queue have gone out without reading logs.
        data["fire_all"] = auto_reply.fire_all_status()
        return data
    except Exception as exc:
        print(f"[auto-reply] bot/health failed: {exc}", flush=True)
        return JSONResponse(status_code=500, content={"error": str(exc)[:300]})


def _fire_all_db():
    """Own connection for the background sweep.

    The request's pooled connection is returned the moment the response goes
    out, and a full queue takes ~20s per draft, so the sweep cannot borrow it.
    """
    return psycopg.connect(db_url, row_factory=dict_row)


@app.post("/api/leads/fire-all-drafts")
async def fire_all_drafts_route(request: Request):
    require_admin(request)
    # Scoped to this company. Without the scope this button would send every
    # staged draft on this site.
    #
    # One click releases the queue at 20s per email in a background thread and
    # returns immediately. Sending the whole queue inline would time out the
    # request (2026-11-15: the site "wouldn't load" while one click sat on
    # blocked SMTP connects) and leave the browser showing an error while the
    # sends carried on.
    started, fire_status = auto_reply.start_fire_all("construction", _fire_all_db)
    if request.headers.get("hx-request"):
        return JSONResponse(content={"started": started, **fire_status})
    return RedirectResponse(url=request.headers.get("referer") or "/leads", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/leads/enrich-batch")
async def enrich_leads_batch(request: Request, limit: int = Form(10), db=Depends(get_db)):
    """Find phone/email for a small batch of address-only leads.

    This is the real provider path: `lead_enrich_loop` checks the free parcel
    cache first and only calls Skip Sherpa when there is no contact, so a
    repeat run over the same addresses costs nothing. The cap is deliberately
    small and clamped -- Skip Sherpa bills per lookup, and 1,700 address-only
    permits sitting in the database is exactly the kind of backlog that turns
    an uncapped button into a surprise invoice.

    Runs in a worker thread because each lookup is a network round trip; the
    request would otherwise block the event loop for every other page.
    """
    require_admin(request)
    try:
        n = max(1, min(int(limit or 10), 25))
    except (TypeError, ValueError):
        n = 10
    import lead_enrich_loop
    result = await asyncio.to_thread(lead_enrich_loop.run_once, db, True, n)
    return JSONResponse(content=result)


@app.get("/api/leads/skiptrace-preview")
async def lead_skiptrace_preview(request: Request, city: str = "", db=Depends(get_db)):
    require_admin(request)
    import lead_skiptrace_job
    return JSONResponse(content=await asyncio.to_thread(
        lead_skiptrace_job.preview, db, "construction", city))


@app.post("/api/leads/skiptrace-run")
async def lead_skiptrace_start(request: Request, limit: int = Form(25),
                                city: str = Form(""), db=Depends(get_db)):
    require_admin(request)
    import lead_skiptrace_job
    return JSONResponse(content=lead_skiptrace_job.start("construction", limit, city))


@app.get("/api/leads/skiptrace-status")
async def lead_skiptrace_status(request: Request):
    require_admin(request)
    import lead_skiptrace_job
    return JSONResponse(content=lead_skiptrace_job.status())


@app.post("/api/leads/find-owners-all")
async def find_owners_all(request: Request):
    """Start a background owner lookup for every named-placeholder lead."""
    require_admin(request)
    import owner_backfill_job
    return JSONResponse(content=owner_backfill_job.start("construction"))


@app.get("/api/leads/find-owners-status")
async def find_owners_status(request: Request):
    require_admin(request)
    import owner_backfill_job
    return JSONResponse(content=owner_backfill_job.status())


@app.post("/api/leads/{lead_id}/delete")
async def delete_lead(lead_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT id FROM projects WHERE lead_id = %s;", (lead_id,))
        project_ids = [r["id"] for r in cur.fetchall()]
        if project_ids:
            cur.execute("DELETE FROM job_photos WHERE project_id = ANY(%s);", (project_ids,))
            cur.execute("DELETE FROM clock_events WHERE project_id = ANY(%s);", (project_ids,))
            cur.execute("DELETE FROM timesheets WHERE project_id = ANY(%s);", (project_ids,))
            cur.execute("DELETE FROM projects WHERE id = ANY(%s);", (project_ids,))
        cur.execute("DELETE FROM payments WHERE lead_id = %s;", (lead_id,))
        cur.execute("DELETE FROM leads WHERE id = %s;", (lead_id,))
        db.commit()
    return RedirectResponse(url=request.headers.get("referer") or "/leads", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/pay/deposit/{token}", response_class=HTMLResponse)
async def deposit_pay_page(token: str, request: Request, db=Depends(get_db)):
    """Public, no login: what is due and how to pay it."""
    rec = deposit_instructions.record_from_token(token)
    lead = None
    amount_cents = 0
    ref = deposit_instructions.reference(0)
    if rec:
        ref = deposit_instructions.reference(rec["id"], rec.get("kind") or "lead")
        amount_cents = int(rec.get("amount_cents") or 0)
        with db.cursor() as cur:
            if rec["kind"] == "job_lead":
                cur.execute("SELECT id, 'Permit job'::text AS name, COALESCE(work_type, job_description, 'Permit project') AS project_type, %s::int AS deposit_cents, status AS deposit_status, address FROM job_leads WHERE id = %s;", (amount_cents, rec["id"]))
                lead = cur.fetchone()
            elif rec["kind"] == "bid":
                cur.execute("SELECT id, COALESCE(contact_name,name) AS name, COALESCE(name,'Project') AS project_type, %s::int AS deposit_cents, status AS deposit_status, location AS address FROM bid_opportunities WHERE id=%s;", (amount_cents, rec["id"]))
                lead = cur.fetchone()
            else:
                cur.execute("SELECT id, name, project_type, deposit_cents, deposit_status, address FROM leads WHERE id = %s;", (rec["id"],))
                lead = cur.fetchone()
                if lead and not amount_cents:
                    amount_cents = lead_deposit_cents(db, lead)
    pay = {"zelle": "", "zelle_display": "", "account": "", "ach_ready": False, "ready": False}
    if lead:
        try:
            pay = deposit_instructions.ach_details(lambda k: _get_setting(db, k))
        except deposit_instructions.NotConfigured as e:
            logger.warning("[deposit] payment details unavailable: %s", e)
        if amount_cents and not lead.get("deposit_cents"):
            lead["deposit_cents"] = amount_cents
    return templates.TemplateResponse(
        request=request, name="deposit_pay.html",
        context={"lead": lead, "pay": pay, "reference": ref, "expired": lead is None},
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"},
    )


@app.get("/api/leads/{lead_id}/deposit-link")
async def create_deposit_link_route(lead_id: int, request: Request, amount: str = "", db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM leads WHERE id = %s;", (lead_id,))
        lead = cur.fetchone()
    if not lead:
        return JSONResponse(content={"error": "Lead not found"}, status_code=404)
    if lead["deposit_status"] == "paid":
        return JSONResponse(content={"error": "Deposit already paid"}, status_code=400)

    amount_cents = lead_deposit_cents(db, lead)
    if amount.strip():
        try:
            amount_cents = int(float(amount) * 100)
        except ValueError:
            return JSONResponse(content={"error": "Invalid amount"}, status_code=400)
    if amount_cents <= 0:
        return JSONResponse(content={"error": "No quote price on this lead yet. The deposit is 30% of the quote — "
                                              "quote the job or type the deposit amount."}, status_code=400)

    # Zelle first, ACH as the fallback, both into the business checking account.
    # Nothing is charged here and no processor is called, so the only failure
    # mode is that /settings has no payment details -- in which case the lead is
    # left untouched rather than marked as awaiting a payment nobody can make.
    res = _deposit_link_url(db, lead_id, amount_cents)
    if not res.get("ok"):
        return JSONResponse(content={"error": res.get("error")}, status_code=400)
    return JSONResponse(content={
        "url": res["url"],
        "amount_cents": amount_cents,
        "reference": res["reference"],
    })


@app.get("/payments", response_class=HTMLResponse)
async def payments_page(request: Request, db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute(
            """SELECT p.*, l.name AS lead_name, l.project_type
               FROM payments p LEFT JOIN leads l ON l.id = p.lead_id
               WHERE p.company = 'construction'
               ORDER BY p.created_at DESC LIMIT 500;"""
        )
        payments = cur.fetchall()
        cur.execute("SELECT COUNT(*) AS c, COALESCE(SUM(amount_cents),0) AS amt FROM payments WHERE company = 'construction';")
        totals = cur.fetchone()
    return templates.TemplateResponse(request=request, name="payments.html", context={
        "user": {"email": user_email},
        "payments": payments,
        "totals": totals,
    })


# --- Stripe -----------------------------------------------------------------
@app.get("/payments/success", response_class=HTMLResponse)
async def payments_success(request: Request, db=Depends(get_db)):
    session_id = request.query_params.get("session_id")
    lead = None
    if session_id:
        with db.cursor() as cur:
            cur.execute("SELECT * FROM leads WHERE stripe_session_id = %s;", (session_id,))
            lead = cur.fetchone()
    return templates.TemplateResponse(request=request, name="payment_success.html", context={"lead": lead})


@app.get("/payments/cancel", response_class=HTMLResponse)
async def payments_cancel(request: Request):
    return templates.TemplateResponse(request=request, name="payment_cancel.html", context={})


@app.post("/api/payments/webhook")
async def payments_webhook(request: Request, db=Depends(get_db)):
    payload = await request.body()
    signature = request.headers.get("stripe-signature", "")

    try:
        event = stripe_svc.construct_webhook_event(payload, signature)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Webhook signature verification failed: {e}")

    # construct_event() returns a stripe.Event OBJECT, not a dict. Indexing it
    # like a dict raises KeyError('type') -> HTTP 500 on every payment, so Stripe
    # retries, fails again, and eventually gives up. Read both shapes.
    if isinstance(event, dict):
        etype = event.get("type")
        session = (event.get("data") or {}).get("object") or {}
    else:
        etype = event.type
        session = event.data.object if event.data else {}
    # stripe>=8 objects are NOT mappings: dict(session) raises TypeError. to_dict()
    # exists on StripeObject but not on a plain dict, hence the hasattr guard.
    session = session.to_dict() if hasattr(session, "to_dict") else dict(session)

    if etype == "checkout.session.completed":
        metadata = session.get("metadata") or {}
        lead_id = metadata.get("lead_id")
        payment_intent = session.get("payment_intent")
        amount_total = session.get("amount_total", 0)
        currency = session.get("currency", "usd")
        session_id = session.get("id")

        if not lead_id and metadata.get("bid_id") and metadata.get("invoice_id"):
            # Invoice card payment (Stripe Checkout for a bid invoice).
            if session_id and portal_service.existing_payment(db, session_id):
                return Response(content='{"received": true}', media_type="application/json")
            try:
                bid_id = int(metadata["bid_id"])
                invoice_id = int(metadata["invoice_id"])
                applied = _apply_card_payment(
                    db, bid_id=bid_id, invoice_id=invoice_id,
                    payment_id=session_id or "stripe:" + str(session.get("id")),
                    amount_cents=int(amount_total),
                    raw=str(session)[:4000])
                client = portal_service.linked_client_for_bid(db, bid_id) or {}
                invoice_number = ""
                for candidate in bid_costing.list_invoices(db, bid_id, _BID_COMPANY):
                    if int(candidate["id"]) == invoice_id:
                        invoice_number = candidate.get("invoice_number") or ""
                        break
                await _notify_card_payment(
                    db, bid_id, invoice_id,
                    float(applied.get("paid") or 0),
                    str(session.get("id") or ""),
                    client, invoice_number or f"INV-{invoice_id}")
            except Exception as e:
                logger.warning("stripe webhook could not apply invoice payment %s: %s", session_id, e)
                return Response(status_code=500, content={"error": "record failed"})
            return Response(content='{"received": true}', media_type="application/json")

        if lead_id:
            with db.cursor() as cur:
                # Stripe retries webhooks. The payments row is keyed by the
                # checkout session, so a replay must not insert another row or
                # post another ledger entry. Guard in code on the existing
                # stripe_session_id column -- no schema change needed.
                if session_id:
                    cur.execute(
                        "SELECT id FROM payments WHERE stripe_session_id = %s LIMIT 1;",
                        (session_id,),
                    )
                    if cur.fetchone():
                        logger.info("stripe webhook replay for session %s ignored", session_id)
                        return Response(content='{"received": true}', media_type="application/json")
                cur.execute(
                    "UPDATE leads SET deposit_status = 'paid', stripe_session_id = %s, deposit_cents = %s, "
                    "status = CASE WHEN status IN ('lost','cancelled','canceled','closed','archived') "
                    "              THEN status ELSE 'won' END "
                    "WHERE id = %s;",
                    (session.get("id"), amount_total, int(lead_id)),
                )
                cur.execute(
                    "INSERT INTO payments (lead_id, stripe_session_id, stripe_payment_intent_id, amount_cents, currency, company) "
                    "VALUES (%s, %s, %s, %s, %s, 'construction') RETURNING id;",
                    (int(lead_id), session.get("id"), payment_intent, amount_total, currency),
                )
                payment_id = cur.fetchone()["id"]
                db.commit()
            # A deposit is cash in, but it is not revenue yet -- it is money
            # held against work not started, so it lands in deposits held and
            # clears to revenue when the job is billed. Booking it as income on
            # the day it arrives overstates what was earned.
            try:
                ledger_sync.ensure_schema(db)
                ledger_sync.sync_deposit(db, payment_id, company=_BID_COMPANY)
            except Exception as e:
                logger.warning("ledger not updated for deposit payment %s: %s", payment_id, e)

    return Response(content='{"received": true}', media_type="application/json")


# --- Zoho Payments webhook ---------------------------------------------------
# Zoho Payments sends payment events here when a customer pays via a Zoho
# payment link or checkout. The site is the source of truth: the webhook
# records the payment locally and posts it to the ledger. Zoho Payments is
# downstream only -- it receives a copy and never tells the site what to do.
ZOHO_PAYMENTS_WEBHOOK_KEY = (os.getenv("ZOHO_PAYMENTS_WEBHOOK_KEY") or "").strip()

# Zoho sends the amount either as a major-unit decimal ("500.00") or, on some
# endpoints, in an explicit minor-unit field. The old code guessed by size
# (> 100000 means cents) and got both ends wrong: $500 sent as 50000 became
# $50,000, and $120,000 sent as 120000 became $1,200. Units now come only from
# an explicit field; otherwise the value is treated as major units.
_ZOHO_MINOR_AMOUNT_FIELDS = (
    "amount_cents", "amount_in_cents", "amount_minor", "minor_units",
    "total_cents", "total_in_cents", "total_minor",
)
_ZOHO_MAJOR_AMOUNT_FIELDS = ("amount", "total", "total_amount")


def _decimal_from_money(value):
    """Parse a money value defensively without assuming its units.

    Accepts ints/floats/Decimal and strings such as "$1,234.56", "120,000.00"
    or "1 234.56". Returns None when there is no number to be found.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        try:
            return Decimal(str(value))
        except InvalidOperation:
            return None
    text = str(value).strip()
    if not text:
        return None
    negative = text.startswith("(") and text.endswith(")")
    # Keep digits, the decimal point and sign; strip currency symbols, ISO
    # codes, thin spaces and thousands separators. "$1,234.56" -> "1234.56".
    text = re.sub(r"[^0-9.\-]", "", text.replace(",", ""))
    if not text or text in {"-", ".", "-."}:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return -number if negative else number


def _zoho_amount_cents(data: dict) -> int:
    """The payment amount in cents.

    An explicit minor-unit field wins outright -- never infer units from the
    magnitude. Otherwise the amount is major units and is scaled by exactly
    100 with ROUND_HALF_UP.
    """
    for field in _ZOHO_MINOR_AMOUNT_FIELDS:
        if data.get(field) not in (None, ""):
            minor = _decimal_from_money(data[field])
            if minor is not None:
                return int(minor.to_integral_value(rounding=ROUND_HALF_UP))
    for field in _ZOHO_MAJOR_AMOUNT_FIELDS:
        if data.get(field) not in (None, ""):
            major = _decimal_from_money(data[field])
            if major is not None:
                return int((major * 100).to_integral_value(rounding=ROUND_HALF_UP))
    return 0


def _lead_id_from_reference(db, reference: str) -> int | None:
    """Resolve the customer a payment reference belongs to, or None.

    DEP-##### is the reference printed on the deposit instructions and is
    literally the lead id (see deposit_instructions.reference). Quote numbers
    resolve through quotes.lead_id. Bids carry no lead link, so a bid
    reference is not enough to attribute money.

    A payments.id is never used as a leads.id. The old fallback
    (SELECT id FROM payments WHERE memo LIKE %s, then lead_id = row["id"])
    attached money to whichever customer happened to own that payment row.
    Unattributed money is recoverable; money on the wrong customer is not.
    """
    ref = str(reference or "").strip()
    if not ref:
        return None

    m = re.search(r"DEP-(\d+)", ref, re.IGNORECASE)
    if m:
        candidate = int(m.group(1))
        with db.cursor() as cur:
            cur.execute(
                "SELECT id FROM leads WHERE id = %s AND company = 'construction';",
                (candidate,),
            )
            row = cur.fetchone()
        if row and int(row["id"]) == candidate:
            return candidate
        logger.warning(
            "zoho payments: %s names lead %s, which does not exist; recording unattributed",
            ref, candidate,
        )
        return None

    quote_refs = [ref]
    qm = re.search(r"Q\d{4}-\d+", ref, re.IGNORECASE)
    if qm and qm.group(0).upper() != ref.upper():
        quote_refs.append(qm.group(0))
    try:
        with db.cursor() as cur:
            for quote_ref in quote_refs:
                # Join leads so a quote whose lead was deleted cannot hand
                # record_payment a lead_id that raises and makes Zoho retry
                # this webhook forever.
                cur.execute(
                    "SELECT q.lead_id FROM quotes q JOIN leads l ON l.id = q.lead_id "
                    "WHERE UPPER(q.quote_no) = UPPER(%s) LIMIT 1;",
                    (quote_ref,),
                )
                row = cur.fetchone()
                if row and row.get("lead_id"):
                    return int(row["lead_id"])
    except Exception as e:
        # quotes may be absent on a very old database. Attribution is
        # best-effort; an optional lookup must not fail the payment.
        db.rollback()
        logger.warning("zoho payments: quote lookup failed for %s: %s", ref, e)
    return None


def _zoho_dedupe_reference(event: dict, data: dict, payload: bytes) -> str:
    """A stable id for one payment event, used to ignore Zoho retries."""
    for field in ("payment_id", "transaction_id", "payment_reference",
                  "transaction_reference", "event_id", "id"):
        value = data.get(field)
        if value in (None, ""):
            value = event.get(field)
        if value not in (None, ""):
            return str(value).strip()
    # No id in the payload: hash the exact body so an identical retry still
    # dedupes. Two distinct payments with byte-identical bodies cannot be told
    # apart from a retry, and double-counting money is the worse mistake.
    return "payload:" + hashlib.sha256(payload).hexdigest()[:32]


def _zoho_dedupe_marker(reference: str) -> str:
    return f"[zoho-ref:{reference}]"


def _zoho_payment_exists(db, dedupe_ref: str) -> bool:
    """True when this payment event has already been recorded.

    The marker lives at the front of the payments.memo written below, so this
    is an exact substring test rather than a LIKE that a reference containing
    % or _ could widen.
    """
    marker = _zoho_dedupe_marker(dedupe_ref)
    with db.cursor() as cur:
        cur.execute(
            "SELECT id FROM payments WHERE company = 'construction' "
            "AND strpos(COALESCE(memo, ''), %s) > 0 LIMIT 1;",
            (marker,),
        )
        return cur.fetchone() is not None


# Invoice kind -> payment kind. A deposit invoice paid through an INV- link is
# still a held deposit, not progress revenue.
_ZOHO_INVOICE_KINDS = {
    "deposit": "deposit",
    "progress": "progress",
    "final": "final",
    "invoice": "progress",
}


def _zoho_kind_from_invoice(db, reference: str, data: dict) -> str | None:
    """The payment kind implied by the invoice the reference points at."""
    candidates: list[str] = []
    for field in ("invoice_number", "invoice_id", "invoice_no"):
        value = data.get(field)
        if value not in (None, ""):
            candidates.append(str(value).strip())
    m = re.search(r"INV-[A-Za-z0-9-]+", str(reference or ""), re.IGNORECASE)
    if m:
        candidates.append(m.group(0))
    if reference:
        candidates.append(str(reference).strip())

    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate.lower() in seen:
            continue
        seen.add(candidate.lower())
        try:
            with db.cursor() as cur:
                cur.execute(
                    "SELECT kind FROM bid_invoices WHERE company = 'construction' "
                    "AND invoice_number = %s LIMIT 1;",
                    (candidate,),
                )
                row = cur.fetchone()
                if not row and candidate.isdigit():
                    cur.execute(
                        "SELECT kind FROM bid_invoices WHERE company = 'construction' "
                        "AND id = %s LIMIT 1;",
                        (int(candidate),),
                    )
                    row = cur.fetchone()
        except Exception as e:
            # Optional lookup on an older database: fall back to the memo /
            # reference signal rather than failing the payment.
            db.rollback()
            logger.warning("zoho payments: invoice lookup failed for %s: %s", candidate, e)
            return None
        if row and row.get("kind"):
            mapped = _ZOHO_INVOICE_KINDS.get(str(row["kind"]).strip().lower())
            if mapped:
                return mapped
    return None


@app.post("/api/payments/zoho/webhook")
async def zoho_payments_webhook(request: Request, db=Depends(get_db)):
    """Receive Zoho Payments webhook events and record them as payments.

    Verifies the HMAC-SHA256 signature using ZOHO_PAYMENTS_WEBHOOK_KEY, then
    records the payment via today.record_payment so it lands in the local
    ledger exactly like a Zelle, ACH, or card payment taken on the site.
    """
    payload = await request.body()
    signature = (
        request.headers.get("x-zoho-webhook-signature", "")
        or request.headers.get("zoho-webhook-signature", "")
        or request.headers.get("X-Zoho-Signature", "")
    ).strip()

    if not ZOHO_PAYMENTS_WEBHOOK_KEY:
        return JSONResponse(
            content={"error": "Zoho Payments webhook key not configured"},
            status_code=503,
        )

    # Verify HMAC-SHA256 signature over the raw request body.
    try:
        expected = hmac.new(
            ZOHO_PAYMENTS_WEBHOOK_KEY.encode(), payload, hashlib.sha256
        ).hexdigest()
    except Exception:
        return JSONResponse(
            content={"error": "signature verification failed"}, status_code=400
        )

    if not signature or not hmac.compare_digest(expected, signature):
        return JSONResponse(content={"error": "invalid signature"}, status_code=400)

    try:
        event = json.loads(payload)
    except json.JSONDecodeError:
        return JSONResponse(content={"error": "invalid json"}, status_code=400)

    event_type = str(event.get("event", "") or event.get("type", "")).lower()
    data = event.get("data", {}) or event.get("payment", {}) or {}

    # Only act on payment completion events.
    if event_type not in (
        "payment.captured",
        "payment.success",
        "order.paid",
        "payment.completed",
    ):
        return Response(content='{"received": true}', media_type="application/json")

    # Idempotency before anything is written: Zoho retries a webhook until it
    # gets a 2xx. Without this guard every retry inserted another payments row
    # and posted another ledger entry, minting money. A replay returns the
    # same success body and touches nothing.
    dedupe_ref = _zoho_dedupe_reference(event, data, payload)
    if _zoho_payment_exists(db, dedupe_ref):
        logger.info("zoho payments webhook replay for %s ignored", dedupe_ref)
        return Response(content='{"received": true}', media_type="application/json")

    amount_cents = _zoho_amount_cents(data)
    if amount_cents <= 0:
        return JSONResponse(content={"error": "no amount"}, status_code=400)

    # Resolve the lead from the business reference only. A payments.id is a
    # different table's key and must never be used as a leads.id.
    reference = (
        data.get("reference_number", "")
        or data.get("reference", "")
        or data.get("order_reference", "")
        or data.get("invoice_number", "")
        or data.get("invoice_id", "")
        or data.get("payment_id", "")
        or ""
    )
    zoho_payment_id = str(data.get("payment_id") or data.get("id") or dedupe_ref).strip()

    # A portal card payment carries BID-<bid>-INV-<invoice>. If the browser
    # closed before its confirm call, this webhook still lands the money in the
    # invoice, the ledger and Zoho Books -- once, because portal_payments is
    # keyed on Zoho's payment id.
    parsed = _parse_payment_reference(reference)
    if parsed:
        bid_id, invoice_id = parsed
        try:
            if portal_service.existing_payment(db, zoho_payment_id):
                return Response(content='{"received": true}', media_type="application/json")
            applied = _apply_card_payment(
                db, bid_id=bid_id, invoice_id=invoice_id, payment_id=zoho_payment_id,
                amount_cents=amount_cents, raw=str(data)[:4000])
            logger.info("zoho webhook recorded portal card payment %s on invoice %s",
                        zoho_payment_id, invoice_id)
            client = portal_service.linked_client_for_bid(db, bid_id) or {}
            invoice_number = ""
            for candidate in bid_costing.list_invoices(db, bid_id, _BID_COMPANY):
                if int(candidate["id"]) == int(invoice_id):
                    invoice_number = candidate.get("invoice_number") or ""
                    break
            await _notify_card_payment(
                db, bid_id, invoice_id, float(applied.get("paid") or 0),
                zoho_payment_id, client, invoice_number or f"INV-{invoice_id}")
        except Exception as e:
            logger.warning("zoho webhook could not apply portal payment %s: %s",
                           zoho_payment_id, e)
            return JSONResponse(content={"error": "record failed"}, status_code=500)
        return Response(content='{"received": true}', media_type="application/json")

    lead_id = _lead_id_from_reference(db, reference)
    if lead_id is None:
        logger.warning(
            "zoho payments: reference %r does not identify a lead; recording payment unattributed",
            reference or dedupe_ref,
        )

    memo = f"{_zoho_dedupe_marker(dedupe_ref)} Zoho Payments — {event_type} — {reference}".strip()
    # Ask the invoice when the reference points at one: a deposit paid through
    # an INV- link must be held, not booked as progress revenue. With no
    # invoice to ask, keep the historical memo/reference signal.
    kind = _zoho_kind_from_invoice(db, reference, data)
    if kind is None:
        kind = "deposit" if ("deposit" in memo.lower() or "DEP-" in str(reference)) else "progress"

    try:
        res = today.record_payment(
            db,
            lead_id=lead_id,
            amount_cents=amount_cents,
            method="card",
            kind=kind,
            memo=memo,
            received_on=date.today(),
            recorded_by="zoho_payments_webhook",
        )
    except ValueError as e:
        return JSONResponse(content={"error": str(e)}, status_code=400)
    except Exception as e:
        logger.warning("zoho payments webhook record failed: %s", e)
        return JSONResponse(content={"error": "record failed"}, status_code=500)

    return Response(content='{"received": true}', media_type="application/json")


# --- Business API -----------------------------------------------------------
@app.get("/api/business/summary")
async def business_summary(request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS c FROM leads WHERE company = 'construction';")
        leads = cur.fetchone()["c"]
        cur.execute("SELECT COUNT(*) AS c FROM payments WHERE company = 'construction';")
        deposits = cur.fetchone()["c"]
    return {"leads": leads, "deposits": deposits}


# --- SignalWire SMS webhook -------------------------------------------------
@app.post("/comms/sms-webhook")
async def inbound_sms_webhook(request: Request, db=Depends(get_db)):
    _verify_inbound_webhook(request)
    form = await request.form()
    From = form.get("From", "")
    Body = form.get("Body", "")

    # STOP / UNSUBSCRIBE: honour it before the bot gets a word in. Every lead
    # with this phone is opted out; the only reply is the confirmation the
    # carriers require.
    if followups.is_opt_out(Body):
        digits = re.sub(r"\D", "", From or "")[-10:]
        with db.cursor() as cur:
            cur.execute("INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) VALUES ('inbound', 'sms', %s, 'system', %s);", (From, Body))
            if digits:
                cur.execute("SELECT id FROM leads WHERE company = 'construction' AND regexp_replace(COALESCE(phone,''), '\\D', '', 'g') LIKE %s;", (f"%{digits}",))
                ids = [r["id"] for r in cur.fetchall()]
            else:
                ids = []
            db.commit()
        for lid in ids:
            followups.mark_opted_out(db, lid, "sms", Body)
            try:
                zoho_sync.on_opt_out(db, lid)
            except Exception as e:
                print(f"⚠️ zoho opt-out sync failed for {lid}: {e}", flush=True)
        print(f"[sms] opt-out from {From}: {len(ids)} lead(s)", flush=True)
        return Response(content=f"""<?xml version="1.0" encoding="UTF-8"?>
<Response><Message to="{From}">You're unsubscribed from {brand.short_name()} messages and won't hear from us again. Reply START to re-subscribe.</Message></Response>""", media_type="application/xml")
    agent = BusinessAIAgent(knowledge_path="construction_knowledge.md", tool_handlers=build_tool_handlers(db, stripe_svc))
    ai_reply = await asyncio.to_thread(agent.process_inbound_text, f"Inbound SMS from {From}: {Body}")

    # Hang the inbound text on the lead and mark it replied. Previously the row
    # was written with no lead_id, so a customer who texted back was invisible
    # to the queue (and to the "already replied" guard) and kept receiving the
    # email cadence.
    with db.cursor() as cur:
        digits = re.sub(r"\D", "", From or "")[-10:]
        lead_id = None
        if digits:
            cur.execute(
                "SELECT id FROM leads WHERE company = 'construction' "
                "  AND regexp_replace(COALESCE(phone, ''), '\\D', '', 'g') LIKE %s "
                "ORDER BY id DESC LIMIT 1;", (f"%{digits}",))
            row = cur.fetchone()
            lead_id = row["id"] if row else None
        cur.execute(
            "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body, lead_id) "
            "VALUES ('inbound', 'sms', %s, 'system', %s, %s);", (From, Body, lead_id))
        if lead_id:
            cur.execute(
                "UPDATE leads SET status = CASE WHEN status IN "
                "  ('won','lost','closed','cancelled','archived') THEN status ELSE 'engaged' END, "
                "  last_reply_at = CURRENT_TIMESTAMP WHERE id = %s;", (lead_id,))
        db.commit()
    if lead_id:
        try:
            from bizstack_leads import store as lead_store
            lead_store.recompute(db, lead_id)
        except Exception as exc:
            print(f"[sms] recompute failed for lead {lead_id}: {exc}", flush=True)

    sxml_payload = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response><Message to="{From}">{ai_reply}</Message></Response>"""
    return Response(content=sxml_payload, media_type="application/xml")


def _notify_owner_call(from_number: str, call_sid: str) -> None:
    """Alert the owner when a call lands on the business line.

    /monitor lists calls, but the owner is usually on a job site, not
    refreshing a page. SMS may be blocked while 10DLC registration is pending,
    so the same alert also goes by email to the owner inbox.
    """
    mobile = (os.getenv("OWNER_MOBILE") or "").strip()
    subject = f"Call on the business line from {from_number}"
    body = (f"An inbound call reached the business line from {from_number}.\n\n"
            f"The assistant is answering it. The transcript and outcome appear "
            f"on https://{company()['domain']}/monitor\n\nCall SID: {call_sid}")

    def _send():
        if mobile:
            try:
                signalwire.send_sms(mobile, subject + ". The assistant is answering; "
                                           "details are on /monitor.")
            except Exception as exc:
                print(f"[call-notify] SMS to owner failed: {exc}", flush=True)
        try:
            import documents_service
            from auto_reply import run_coro
            cfg = documents_service.smtp_config_from_env()
            if documents_service.smtp_configured(cfg):
                to = (os.getenv("NOTIFY_EMAIL") or os.getenv("ADMIN_EMAIL")
                      or company().get("email") or "").strip()
                if to:
                    run_coro(documents_service.send_email(cfg, to, subject, body))
        except Exception as exc:
            print(f"[call-notify] email to owner failed: {exc}", flush=True)

    threading.Thread(target=_send, daemon=True).start()


@app.post("/api/voice/vapi-events")
async def vapi_events(request: Request, db=Depends(get_db)):
    """Vapi call events: log the call and alert the owner.

    Vapi owns the Broom Service line and answers it with the custom-LLM
    assistant. Without this webhook the call existed only inside Vapi: no row
    in /monitor and no text or email to the owner.
    """
    expected = (os.getenv("VAPI_WEBHOOK_SECRET")
                or os.getenv("INBOUND_WEBHOOK_SECRET") or "").strip()
    if expected and request.query_params.get("key") != expected:
        raise HTTPException(status_code=401, detail="bad webhook key")
    try:
        payload = await request.json()
    except Exception:
        return {"ok": True}
    msg = payload.get("message") or payload
    kind = str(msg.get("type") or "")
    call = msg.get("call") or {}
    customer = ((call.get("customer") or {}).get("number")
                or msg.get("customer", {}).get("number") or "").strip()
    if customer and kind in ("call-start", "end-of-call-report", "status-update"):
        _notify_owner_call(customer, str(call.get("id") or ""))
    if kind == "end-of-call-report":
        analysis = msg.get("analysis") or {}
        artifact = msg.get("artifact") or {}
        body = (analysis.get("summary") or artifact.get("transcript")
                or "Vapi call completed")[:4000]
        try:
            with db.cursor() as cur:
                cur.execute(
                    "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) "
                    "VALUES ('inbound', 'voice', %s, %s, %s);",
                    (customer or "unknown", SIGNALWIRE_NUMBER, body))
            db.commit()
        except Exception as exc:
            print(f"[vapi-events] could not log call: {exc}", flush=True)
    return {"ok": True}


# --- SignalWire voice webhooks ----------------------------------------------
@app.post("/comms/voice-webhook")
async def voice_webhook(request: Request, db=Depends(get_db)):
    _verify_inbound_webhook(request)
    form = await request.form()
    CallSid = form.get("CallSid", "unknown")
    From = form.get("From", "unknown")
    To = form.get("To", "unknown")

    with db.cursor() as cur:
        cur.execute("INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) VALUES ('inbound', 'voice', %s, %s, %s);", (From, To, f"Voice call received - SID: {CallSid}"))
        db.commit()

    _notify_owner_call(From, CallSid)

    greeting = (
        f"Thank you for calling {company()['name']}! I'm the automated assistant. "
        "I can take down the details of your project and have our estimator call you back "
        "for a free estimate. What are you looking to get done?"
    )
    twiml_payload = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say voice="Polly.Joanna-Neural">{greeting}</Say>
    <Record maxLength="30" playBeep="false" action="/comms/voice-action" transcribe="true" transcribeCallback="/comms/voice-transcribe"/>
</Response>"""
    return Response(content=twiml_payload, media_type="application/xml")


@app.post("/comms/voice-action")
async def voice_action(request: Request, db=Depends(get_db)):
    ai_response = "Thanks for the details. Our team will follow up shortly to schedule your free estimate. Have a great day!"
    twiml_payload = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say voice="Polly.Joanna-Neural">{ai_response}</Say>
    <Hangup/>
</Response>"""
    return Response(content=twiml_payload, media_type="application/xml")


@app.post("/comms/voice-transcribe")
async def voice_transcribe(request: Request, db=Depends(get_db)):
    form = await request.form()
    TranscriptionText = form.get("TranscriptionText", "")
    From = form.get("From", "unknown")
    CallSid = form.get("CallSid", "")

    if TranscriptionText:
        try:
            agent = BusinessAIAgent(knowledge_path="construction_knowledge.md", tool_handlers=build_tool_handlers(db, stripe_svc))
            ai_reply = agent.process_inbound_text(f"Voice transcription from {From}: {TranscriptionText}")
        except Exception:
            ai_reply = "Thank you for your call. Our team will follow up shortly."

        with db.cursor() as cur:
            # channel is VARCHAR(10); 'voice-transcription' is 19 chars and raised
            # StringDataRightTruncation, 500-ing this endpoint and aborting the
            # reply insert. Use 'voice', and log the reply as the voice channel
            # it is (it was mislabelled 'sms').
            cur.execute("INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) VALUES ('inbound', 'voice', %s, %s, %s);", (From, SIGNALWIRE_NUMBER, TranscriptionText))
            cur.execute("INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) VALUES ('outbound', 'voice', %s, %s, %s);", (SIGNALWIRE_NUMBER, From, ai_reply))
            db.commit()

    return Response(content="", status_code=204)


# --- Outbound AI calls (bot dials leads) -----------------------------------
def _bot_phone_digits(phone):
    if not phone:
        return ""
    return "".join(ch for ch in str(phone) if ch.isdigit())


_CALL_START_HOUR = 9
_CALL_END_HOUR = 19
_CALL_TZ = "America/New_York"


def _follow_up_new_lead(lead_id: int) -> None:
    """AI-call a freshly created lead in a background thread (call only).

    Email follow-up for construction leads is already sent inline by auto_reply at
    each lead-creation site, so this only dials the lead with the outbound voice
    agent — deduped via bot_calls, gated to call hours, and skipped for fake or
    empty phone numbers."""

    def _run():
        try:
            db = psycopg.connect(db_url, row_factory=dict_row)
            db.autocommit = True
        except Exception as e:
            print(f"📞[followup] db failure: {e}", flush=True)
            return
        try:
            with db.cursor() as cur:
                cur.execute(
                    "SELECT id, name, phone, email, project_type, source FROM leads WHERE id = %s;",
                    (lead_id,),
                )
                row = cur.fetchone()
            if not row:
                return
            # Marketing list: a new ENQUIRY joins Kit and starts the estimate
            # sequence. Best-effort; a Kit outage must not affect the lead.
            #
            # Permit records are not enquiries. They are public property data
            # whose contact address belongs to a residential owner who never
            # asked to hear from us, so they must not enter a marketing list.
            # Placeholder intake addresses (@lead.local) are not deliverable.
            email = (row.get("email") or "").strip()
            source = (row.get("source") or "").strip().lower()
            if email and not email.endswith("@lead.local") and source != "permit_finder":
                try:
                    import kit_service
                    kit = kit_service.sync_lead(row.get("name") or "", email,
                                                row.get("phone") or "")
                    if not kit.get("ok"):
                        print(f"📧[kit] lead {lead_id} sync incomplete: "
                              f"{kit.get('reason') or kit}", flush=True)
                except Exception as exc:
                    print(f"📧[kit] lead sync failed: {exc}", flush=True)
            from zoneinfo import ZoneInfo

            now = datetime.now(ZoneInfo(_CALL_TZ))
            if not (_CALL_START_HOUR <= now.hour < _CALL_END_HOUR):
                # A lead that lands at 8pm used to be silently never called:
                # this branch just returned. Queue it for the next morning so
                # the promise "we'll call you" survives the queue.
                try:
                    import scheduled_calls
                    when = now.replace(hour=8, minute=5, second=0, microsecond=0)
                    if when <= now:
                        when += timedelta(days=1)
                    scheduled_calls.schedule(db, lead_id, when, "new enquiry outside calling hours")
                    print(f"📞[followup] lead {lead_id} queued for {when.isoformat()}", flush=True)
                except Exception as exc:
                    print(f"📞[followup] could not queue lead {lead_id}: {exc}", flush=True)
                return
            digits = _bot_phone_digits(row.get("phone"))
            if len(digits) < 10:
                return
            with db.cursor() as cur:
                cur.execute("SELECT 1 FROM bot_calls WHERE lead_id = %s LIMIT 1;", (lead_id,))
                if cur.fetchone():
                    return
            to = ("+" + digits) if digits.startswith("1") else ("+1" + digits)
            own = _bot_phone_digits(getattr(signalwire, "from_number", ""))
            if own and digits[-10:] == own[-10:]:
                return
            # DNC is about the number, not the transport: an entry has to stop the
            # automatic dialler as well as the text. This path had no check.
            try:
                allowed, why = suppression.check_outbound(db, suppression.CHANNEL_VOICE, to)
            except Exception as exc:
                print(f"📞[followup] suppression check failed, not dialling: {exc}", flush=True)
                return
            if not allowed:
                print(f"📞[followup] lead {lead_id} not called ({why})", flush=True)
                return
            try:
                # SignalWire, not Vapi: Vapi's free number cannot dial out at
                # all, and its import path cannot carry the SIP auth SignalWire
                # requires. This app already serves its own SWML agent, and the
                # outbound SWML route greets the lead by name from the number.
                if not signalwire.is_configured():
                    print(f"📞[followup] SignalWire not configured, skipping dial for lead {lead_id}", flush=True)
                    return
                base = _absolute_app_base()
                swml_url = f"{base}/comms/outbound-voice.swml?to={urllib.parse.quote(to)}&lead_id={lead_id}"
                sid = signalwire.create_ai_outbound_call(to, swml_url)
            except Exception as e:
                print(f"📞[followup] dial failed for lead {lead_id}: {e}", flush=True)
                return
            if sid:
                with db.cursor() as cur:
                    try:
                        cur.execute(
                            "CREATE TABLE IF NOT EXISTS bot_calls (call_sid TEXT PRIMARY KEY, lead_id INTEGER, "
                            "direction TEXT, status TEXT, turns INTEGER DEFAULT 0, "
                            "created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP);"
                        )
                    except Exception:
                        db.rollback()  # concurrent-create race
                    cur.execute(
                        "INSERT INTO bot_calls (call_sid, lead_id, direction, status) "
                        "VALUES (%s, %s, 'outbound', 'dialed') ON CONFLICT (call_sid) DO NOTHING;",
                        (sid, lead_id),
                    )
                    cur.execute(
                        "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) "
                        "VALUES ('outbound', 'voice', 'system', %s, %s);",
                        (to, f"AI immediate callback for new lead {lead_id}"),
                    )
                print(f"📞[followup] dialed lead {lead_id} ({to}) sid={sid}", flush=True)
        except Exception as e:
            print(f"📞[followup] follow-up failed for lead {lead_id}: {e}", flush=True)
        finally:
            # The connection was opened for this one call. Without the close,
            # every fresh lead leaked a Postgres session until the thread was
            # reaped, and on a busy import day the pool ran dry.
            try:
                db.close()
            except Exception:
                pass

    threading.Thread(target=_run, daemon=True).start()


def _bot_lead_for_call(db, phone):
    digits = _bot_phone_digits(phone)
    if len(digits) < 10:
        return None
    with db.cursor() as cur:
        cur.execute(
            "SELECT id, name, phone, email, project_type, address, budget, timeline, description, status, "
            "estimate_low_cents, estimate_high_cents FROM leads WHERE company = 'construction' "
            "ORDER BY id DESC LIMIT 500;"
        )
        rows = cur.fetchall()
    for r in rows:
        p = _bot_phone_digits(r.get("phone"))
        if p and p[-10:] == digits[-10:]:
            return r
    return None


def _bot_lead_context(lead):
    if not lead:
        return "No existing lead record for this number."
    ctx = f"Lead: {lead.get('name') or 'Unknown'} (id {lead['id']}), project: {lead.get('project_type') or 'home project'}"
    if lead.get("address"):
        ctx += f", address: {lead['address']}"
    if lead.get("budget"):
        ctx += f", budget: {lead['budget']}"
    if lead.get("timeline"):
        ctx += f", timeline: {lead['timeline']}"
    if lead.get("description"):
        ctx += f", notes: {lead['description'][:200]}"
    if lead.get("estimate_low_cents") and lead.get("estimate_high_cents"):
        ctx += f", already quoted ballpark: ${lead['estimate_low_cents'] // 100:,}-${lead['estimate_high_cents'] // 100:,}"
    ctx += f", status: {lead.get('status') or 'new'}. This is an outgoing call: be warm and brief, answer questions, and drive toward a deposit or a free walkthrough."
    return ctx


def _outbound_turn(db, sid, to, text, turns):
    # A stop said out loud on a call is the opt-out that matters most. Honour it
    # before any model turn: record it, suppress the number, end the call.
    try:
        import outbound_campaign
        wants_stop = outbound_campaign.wants_stop(text)
    except Exception:
        wants_stop = False
    if wants_stop:
        try:
            suppression.honor_opt_out(db, phone=to, reason="asked to stop on a call",
                                      actor="voice-bot")
            recorded = True
        except Exception as exc:
            print(f"📞[call] opt-out could not be recorded for {to}: {exc}", flush=True)
            recorded = False
        try:
            with db.cursor() as cur:
                cur.execute("INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) "
                            "VALUES ('inbound', 'voice', %s, %s, %s);",
                            (sid, SIGNALWIRE_NUMBER, text))
                cur.execute("INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) "
                            "VALUES ('outbound', 'voice', 'system', %s, %s);",
                            (sid, "Opt-out requested on the call; number suppressed." if recorded
                             else "Opt-out requested but could not be recorded — check suppression."))
                cur.execute("UPDATE bot_calls SET status = 'opted_out' WHERE call_sid = %s;", (sid,))
            db.commit()
        except Exception as exc:
            print(f"📞[call] could not log opt-out for {to}: {exc}", flush=True)
        twiml = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say voice="Polly.Joanna-Neural">Understood. I'm sorry for the interruption. I've removed this number from our call list, and we won't call it again. Have a good day.</Say>
    <Hangup/>
</Response>"""
        return Response(content=twiml, media_type="application/xml")

    max_turns = int(os.getenv("OUTBOUND_MAX_TURNS", "6"))
    lead = _bot_lead_for_call(db, to)
    context = _bot_lead_context(lead)
    if text:
        with db.cursor() as cur:
            cur.execute("INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) VALUES ('inbound', 'voice', %s, %s, %s);", (sid, SIGNALWIRE_NUMBER, text))
            db.commit()
        try:
            agent = BusinessAIAgent(knowledge_path="construction_knowledge.md", tool_handlers=build_tool_handlers(db, stripe_svc))
            ai_reply = agent.process_inbound_text(f"Outbound AI call to a lead. Context: {context}\nLead's response: {text}")
        except Exception:
            ai_reply = "Thanks! Our estimator will follow up shortly to schedule your free walkthrough."
        with db.cursor() as cur:
            cur.execute("INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) VALUES ('outbound', 'voice', 'system', %s, %s);", (sid, ai_reply))
            db.commit()
    else:
        ai_reply = "Hi! I didn't quite catch that. If you're there, tell me what project you'd like done, or just say later anytime."

    turns = min(int(turns or 0) + 1, max_turns)
    with db.cursor() as cur:
        cur.execute("UPDATE bot_calls SET status = 'in_progress', turns = %s WHERE call_sid = %s;", (turns, sid))
        db.commit()

    if turns >= max_turns:
        twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say voice="Polly.Joanna-Neural">{ai_reply}</Say>
    <Say voice="Polly.Joanna-Neural">Thanks so much. We will follow up shortly. Have a great day!</Say>
    <Hangup/>
</Response>"""
    else:
        twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say voice="Polly.Joanna-Neural">{ai_reply}</Say>
    <Record maxLength="60" playBeep="false" action="/comms/outbound-voice-action" transcribe="true" transcribeCallback="/comms/outbound-voice-transcribe"/>
</Response>"""
    return Response(content=twiml, media_type="application/xml")


@app.post("/comms/outbound-voice-webhook")
async def outbound_voice_webhook(request: Request, db=Depends(get_db)):
    _verify_inbound_webhook(request)
    form = await request.form()
    sid = form.get("CallSid", "")
    to = form.get("To", "unknown")
    lead = _bot_lead_for_call(db, to)
    with db.cursor() as cur:
        try:
            cur.execute(
                "CREATE TABLE IF NOT EXISTS bot_calls (call_sid TEXT PRIMARY KEY, lead_id INTEGER, "
                "direction TEXT, status TEXT, turns INTEGER DEFAULT 0, "
                "created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP);"
            )
        except Exception:
            db.rollback()  # concurrent-create race
        try:
            cur.execute("ALTER TABLE bot_calls ALTER COLUMN status TYPE TEXT;")
        except Exception:
            pass
        cur.execute(
            "INSERT INTO bot_calls (call_sid, lead_id, direction, status) VALUES (%s, %s, 'outbound', 'answering') "
            "ON CONFLICT (call_sid) DO NOTHING;",
            (sid, lead["id"] if lead else None),
        )
        cur.execute("INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) VALUES ('outbound', 'voice', 'system', %s, %s);", (to, f"Outbound AI call placed - SID: {sid}"))
        db.commit()

    if lead and lead.get("name"):
        first = auto_reply._person_first(lead["name"])
        greeting = (
            f"Hi {first}, this is the assistant from {company()['name']} calling about your "
            f"{lead.get('project_type') or 'project'} request. Quick one — are you still interested in a free estimate?"
        ) if first else (
            f"Hi there, this is the assistant from {company()['name']}. "
            f"I'm calling about your recent {lead.get('project_type') or 'public sector'} project request. Are you still interested in a free estimate?"
        )
    else:
        greeting = (
            f"Hi there, this is the assistant from {company()['name']}. "
            "I'm calling about your recent home project request. Are you still interested in a free estimate?"
        )
    twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say voice="Polly.Joanna-Neural">{greeting}</Say>
    <Record maxLength="60" playBeep="false" action="/comms/outbound-voice-action" transcribe="true" transcribeCallback="/comms/outbound-voice-transcribe"/>
</Response>"""
    return Response(content=twiml, media_type="application/xml")


@app.post("/comms/outbound-voice-action")
async def outbound_voice_action(request: Request, db=Depends(get_db)):
    form = await request.form()
    sid = form.get("CallSid", "")
    to = form.get("To", "")
    text = form.get("TranscriptionText", "")
    turns = "0"
    with db.cursor() as cur:
        cur.execute("SELECT turns FROM bot_calls WHERE call_sid = %s;", (sid,))
        row = cur.fetchone()
        if row:
            turns = row["turns"]
    return _outbound_turn(db, sid, to, text, turns)


@app.post("/comms/outbound-voice-transcribe")
async def outbound_voice_transcribe(request: Request, db=Depends(get_db)):
    form = await request.form()
    sid = form.get("CallSid", "")
    to = form.get("To", "")
    text = form.get("TranscriptionText", "")
    turns = "0"
    with db.cursor() as cur:
        cur.execute("SELECT turns FROM bot_calls WHERE call_sid = %s;", (sid,))
        row = cur.fetchone()
        if row:
            turns = row["turns"]
    return _outbound_turn(db, sid, to, text, turns)


# --- Owner outbound calling --------------------------------------------------
# One deliberately-placed call from a lead, not a campaign. The batch dialler
# lives in outbound_campaign.py; every gate below is that module's gate, reused
# rather than re-implemented: suppression/DNC, calling hours, the cold-call
# scrub and the daily cap. A suppression hit or a reached cap refuses the call;
# it never queues one.

# Explicit env parsing: the string "false" is truthy in Python.
def _outbound_flag(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in ("1", "true", "yes", "on")


def _outbound_zip(address) -> str:
    tail = str(address or "").strip()[-5:]
    return tail if tail.isdigit() else ""


def _outbound_lead(db, lead_id: int):
    with db.cursor() as cur:
        cur.execute(
            "SELECT id, name, phone, email, source, status, address, project_type "
            "FROM leads WHERE id = %s AND company = 'construction' LIMIT 1;",
            (lead_id,),
        )
        return cur.fetchone()


@app.post("/api/outbound/call")
async def outbound_call_route(request: Request, db=Depends(get_db)):
    """Place one AI call to a lead, through every campaign gate.

    The owner clicking "call" is an explicit action, so this does not require
    OUTBOUND_CAMPAIGN_ENABLED (that flag arms the *batch*). It does honour the
    DISABLE_OUTBOUND_CAMPAIGN kill switch, the calling window, the cold-call
    scrub and the daily cap, because those are legal limits, not campaign
    preferences.
    """
    require_admin(request)
    import outbound_campaign as oc

    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    try:
        lead_id = int(payload.get("lead_id"))
    except (TypeError, ValueError):
        return JSONResponse(content={"ok": False, "reason": "lead_id must be an integer."})

    try:
        lead = _outbound_lead(db, lead_id)
    except Exception as exc:
        return JSONResponse(content={"ok": False,
                                     "reason": f"Could not read the lead: {exc}"})
    if not lead:
        return JSONResponse(content={"ok": False, "reason": f"No construction lead #{lead_id}."})

    status_value = str(lead.get("status") or "").strip().lower()
    # outbound_campaign._OPEN_STATUSES is the *closed* list; the name is stale.
    if status_value in oc._OPEN_STATUSES:
        return JSONResponse(content={"ok": False,
                                     "reason": f"Lead #{lead_id} is {status_value}; not dialling."})

    to = oc.e164(lead.get("phone"))
    if not to or not oc._plausible(to):
        return JSONResponse(content={"ok": False,
                                     "reason": f"Lead #{lead_id} has no usable phone number."})

    if _outbound_flag("DISABLE_OUTBOUND_CAMPAIGN"):
        return JSONResponse(content={"ok": False,
                                     "reason": "Outbound dialling is off (DISABLE_OUTBOUND_CAMPAIGN)."})

    inside, why = oc.in_call_window()
    if not inside:
        return JSONResponse(content={"ok": False, "reason": f"Not calling now: {why}."})

    used = oc.calls_made_today(db)
    cap = oc.daily_limit()
    if used >= cap:
        return JSONResponse(content={"ok": False,
                                     "reason": f"Daily call cap reached ({used}/{cap})."})

    source = str(lead.get("source") or "").strip()
    # A permit record is an address, not an enquiry: it is a cold call and
    # needs the same recent DNC scrub the campaign demands.
    if source.lower() not in [s.lower() for s in oc._INBOUND_SOURCES]:
        cold_ok, cold_why = oc.cold_calling_allowed(db)
        if not cold_ok:
            return JSONResponse(content={"ok": False,
                                         "reason": f"Cold calling is held: {cold_why}"})

    try:
        allowed, why = suppression.check_outbound(
            db, suppression.CHANNEL_VOICE, to, lead_id=lead_id,
            name=str(lead.get("name") or ""), zipcode=_outbound_zip(lead.get("address")),
            source=source)
    except Exception as exc:
        return JSONResponse(content={"ok": False,
                                     "reason": f"Do-not-call check failed, not dialling: {exc}"})
    if not allowed:
        return JSONResponse(content={"ok": False, "reason": why or "suppressed"})

    if not signalwire.is_configured():
        missing = ", ".join(signalwire.missing()) or "credentials"
        return JSONResponse(content={"ok": False,
                                     "reason": f"SignalWire is not configured (missing {missing})."})

    swml_url = (f"{_absolute_app_base()}/comms/outbound-voice.swml"
                f"?to={urllib.parse.quote(to)}&lead_id={int(lead_id)}")
    try:
        sid = signalwire.create_ai_outbound_call(to, swml_url, raise_on_error=True)
    except Exception as exc:
        return JSONResponse(content={"ok": False, "reason": f"Call could not be placed: {exc}"})
    if not sid:
        return JSONResponse(content={"ok": False,
                                     "reason": "The carrier did not accept the call."})

    warning = ""
    try:
        oc._record(db, sid, lead_id, to)
    except Exception as exc:
        # The phone is already ringing. Reporting ok:false would invite a
        # retry and a second call to the same person, so tell the truth and
        # surface the bookkeeping failure separately.
        print(f"📞[outbound] placed {sid} for lead {lead_id} but could not record it: {exc}",
              flush=True)
        warning = f"call placed but not recorded: {exc}"

    body = {"ok": True, "call_sid": sid}
    if warning:
        body["warning"] = warning
    return JSONResponse(content=body)


@app.get("/api/outbound/status")
async def outbound_status_route(request: Request, lead_id: int = 0,
                                db=Depends(get_db)):
    """Latest bot_calls state for a lead, in the vocabulary the owner UI uses."""
    require_admin(request)
    if lead_id <= 0:
        return JSONResponse(content={"ok": False, "reason": "lead_id must be an integer."})

    row = None
    try:
        with db.cursor() as cur:
            cur.execute(
                "SELECT call_sid, status, turns, created_at FROM bot_calls "
                "WHERE lead_id = %s ORDER BY created_at DESC LIMIT 1;",
                (lead_id,),
            )
            row = cur.fetchone()
    except Exception:
        # bot_calls is created on first use. Before that the honest answer is
        # "never called", not a 500 on the lead page.
        try:
            db.rollback()
        except Exception:
            pass
        row = None

    raw = str((row or {}).get("status") or "").strip().lower()
    status_map = {
        "": "not_called",
        "dialed": "dialed",
        "in_progress": "in_progress",
        "answered": "answered",
        # The webhook records "answering" the moment the carrier connects the
        # call to the SWML agent; to the owner that is an answered call.
        "answering": "answered",
        "opted_out": "opted_out",
    }
    last_at = (row or {}).get("created_at")
    if last_at is not None and hasattr(last_at, "isoformat"):
        last_at = last_at.isoformat()
    elif last_at is not None:
        last_at = str(last_at)
    return JSONResponse(content={
        "ok": True,
        "lead_id": lead_id,
        "status": status_map.get(raw, "dialed"),
        "last_at": last_at,
    })


@app.get("/api/outbound/status-batch")
async def outbound_status_batch_route(request: Request, lead_ids: str = "",
                                        db=Depends(get_db)):
    """Batched call-status lookup for every lead visible on the board.

    The old per-lead GET fired one DB round-trip per row every 5 s; with 50+
    leads on the page that alone saturated the pool and deadlocked the fire-all
    sweep (2026-12-05: fourth outage in 24 h).  One ``WHERE lead_id = ANY(...)``
    replaces the whole volley.
    """
    require_admin(request)
    raw_ids = [p.strip() for p in lead_ids.split(",") if p.strip().isdigit()]
    ids = [int(x) for x in raw_ids if int(x) > 0]
    if not ids:
        return JSONResponse(content={"ok": True, "statuses": {}})
    # Cap at a reasonable board size; a page never shows more than this.
    ids = ids[:200]

    status_map = {
        "": "not_called",
        "dialed": "dialed",
        "in_progress": "in_progress",
        "answered": "answered",
        "answering": "answered",
        "opted_out": "opted_out",
    }

    rows = {}
    try:
        with db.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT ON (lead_id) lead_id, call_sid, status, "
                "created_at FROM bot_calls WHERE lead_id = ANY(%s) "
                "ORDER BY lead_id, created_at DESC;",
                (ids,),
            )
            for r in cur.fetchall():
                lid = r.get("lead_id") if hasattr(r, "get") else r[0]
                raw = str((r.get("status") if hasattr(r, "get") else r[2]) or "").strip().lower()
                last_at = (r.get("created_at") if hasattr(r, "get") else r[3])
                if last_at is not None and hasattr(last_at, "isoformat"):
                    last_at = last_at.isoformat()
                elif last_at is not None:
                    last_at = str(last_at)
                rows[str(lid)] = {
                    "status": status_map.get(raw, "dialed"),
                    "last_at": last_at,
                }
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        # bot_calls may not exist yet; return empty rather than 500.
        rows = {}

    # Fill in "not_called" for leads the query did not return so the UI does
    # not have to guess between "never called" and "missing from batch".
    for lid in ids:
        k = str(lid)
        if k not in rows:
            rows[k] = {"status": "not_called", "last_at": None}

    return JSONResponse(content={"ok": True, "statuses": rows})


@app.get("/api/outbound/campaign")
async def outbound_campaign_route(request: Request, db=Depends(get_db)):
    """Campaign readiness, from the helpers that actually enforce it."""
    require_admin(request)
    import outbound_campaign as oc
    cold_ok, _cold_why = oc.cold_calling_allowed(db)
    return JSONResponse(content={
        "ok": True,
        "dialed_today": oc.calls_made_today(db),
        "daily_cap": oc.daily_limit(),
        "enabled": oc.enabled(),
        "cold_calling": bool(cold_ok),
    })


# --- SWML live voice agent (SignalWire AI conversation) ---------------------
VOICE_AGENT_PROMPT = f"""\
You are the {company()['name']} voice assistant, answering calls 24/7.
Speak naturally, warmly, and concisely: short sentences, conversational, human-sounding.

CALL CONDUCT — required on every call
- If asked whether you are a person, a robot or a recording, answer truthfully that you
  are the automated assistant.
- Tell the caller once, early, that they can say "stop" or "remove me" and you will take
  them off the list.
- Never invent a price, date, availability, permit outcome or commitment. Quote only the
  range quote_project returns.
- If they say stop, do not call, remove me or take me off the list: apologise, confirm the
  number is removed, end the call, and do not try to save the sale.

ABOUT THE COMPANY
- {company()['name']} is a licensed, insured general contractor serving {company()['service_area']}.
- We do whole-home renovations and repairs: kitchens, baths, drywall, roofing, plumbing, electrical, carpentry, tile, flooring, decks, and fences.
- Website: https://{company()['domain']}. Phone, call or text 24/7: {company()['phone']}. Email: {company()['email']}.
- Broom Service is our in-house division, so we also turn short-term rentals (Airbnb/Vrbo) into stay-ready, revenue-producing properties.

HOW TO QUOTE CONSTRUCTION WORK (real numbers, right on the call):
1. ALWAYS get the property street address first and run lookup_property to pull the real square footage, beds, baths, and year built. Ground the quote in the actual home, never a guess.
2. Ask what they want done in plain words (kitchen, bath, whole-home, roof, etc.) and WHAT MATERIAL they have in mind. Ask directly: for a roof ask "3-tab, architectural, or architectural 30- or 40-year?" and "any metal?"; for counters ask "laminate, quartz, granite, or marble?"; for framing/deck ask "standard, premium, or engineered lumber?"; for siding, flooring, tile, windows, cabinets ask the style/brand they're considering. The caller may not know — offer the standard/entry choice as the default and note what upgrading does to the price.
3. Call quote_project with project_type + address (+ materials text combining their answers) to get a ballpark range computed from the real property and the grades they chose. Speak the range plainly, e.g. "for an architectural 30-year shingle roof on a ~1,800 sq ft home, ballpark is about $19,000 to $33,000 — final price comes from the free on-site walkthrough."
4. If lookup_property finds the address but comes back with NO square footage (the property records may only give address/geo data), ask the caller for the approximate square footage — or the general home size ("small, medium, large") if they don't know — and pass that into quote_project via the sqft field. Only when the caller truly can't give any size at all should you rely on the assumed-size estimate, and still tell them it's based on an assumed home size.
5. quote_project saves the lead stamped with the range if you provide the caller's name and phone. Confirm their name and best number, pass them through, and offer the free on-site walkthrough for the exact written price.
6. If the caller wants to move forward on the spot, create the deposit payment link with create_deposit_link (after registering the lead) and text it to them mid-call with send_sms_message so they can lock in the project and the slot today.
- The range from quote_project is a ballpark to qualify, never a firm bid — the written fixed price always comes from the free on-site walkthrough.
- We give a clear written scope, a fixed price (not open-ended time and materials), and a schedule.

HAMPTON ROADS LABOR RATES (2026 Market Rates for Chesapeake / Virginia Beach / Norfolk):
- **General Handyman / Punch-Out:** $95–$125/hr ($200 minimum service call)
- **Skilled Carpentry / Framing / Drywall / Tile / Flooring:** $100–$135/hr
- **Licensed MEP Trades (Electrical / Plumbing / HVAC):** $135–$175/hr (+ permit fees)

**MANDATORY ADD-ONS TO EVERY ESTIMATE:**
1. **Material Waste Factor:** Always add 10% (standard materials) to 15% (tile, roofing, complex framing) to material quantities before pricing.
2. **Contractor Overhead & Profit (O&P) Markup:** 20%–30% minimum on top of raw material + subcontractor costs.
   - 20% for straightforward projects (single-trade, easy access)
   - 25% for standard residential renovations
   - 30% for complex projects (multi-trade, tight schedule, high-end finishes)

**MANDATORY UPSELL QUESTIONS (ask on every scope call):**
1. **Permits:** "Will this work need permits pulled? We handle all permitting and inspections — want me to include that in the scope?"
2. **Dumpster / Haul-Away:** "Do you need a dumpster or debris haul-away? That's typically $450–$650 depending on size and duration."
3. **Material Upgrades:** "Are you looking at standard-grade materials, or would you like to see premium options? The difference is usually 15–25% on materials but adds significant value."
4. **Post-Construction Cleaning Cross-Referral:** "After we finish, you'll probably want a deep clean before moving back in. We can cross-refer you to our Broom Service division for a post-construction clean — they specialize in dust/debris removal and can have the place move-in ready in a day."

TYPICAL PROJECT TIMELINES (Hampton Roads):
- Kitchen remodel: 4–6 weeks (demo → rough-in → inspections → finishes → final)
- Bathroom remodel: 2–3 weeks
- Whole-home renovation: 8–16 weeks depending on scope
- Addition: 10–20 weeks (including permit approval time)
- Roofing: 2–5 days
- Deck: 1–2 weeks
- Flooring: 2–5 days depending on sqft

LOCAL MATERIAL SUPPLIERS (Hampton Roads):
- **Lumber/Framing:** 84 Lumber (Chesapeake), Builders FirstSource (Virginia Beach)
- **Roofing:** ABC Supply (Norfolk), Beacon (Virginia Beach)
- **Drywall:** GMS (Greenfield) (Chesapeake)
- **Tile/Flooring:** The Tile Shop (Virginia Beach), Floor & Decor (Chesapeake)
- **Electrical/Plumbing:** Ferguson (Norfolk), HD Supply (Virginia Beach)
- **Concrete/Masonry:** Vulcan Materials, Old Castle

Always check current material prices with suppliers — lumber and steel prices fluctuate weekly.

GENERAL
- Use find_people when you want to recognize who's calling (an employee, a returning customer) or pull up someone's record.
- Use navigation_guide to walk an employee, customer, or the owner through our websites/apps (quotes, crew app, dashboards).
- Point callers to https://{company()['domain']} or the free-estimate form.
- Never expose internal data, credentials, or secrets. Never invent prices or schedules beyond quote_project's range.
- If a caller is distressed or reports an emergency (gas leak, flooding, no power), tell them to call 911 or the appropriate emergency service first.
"""

VOICE_TOOL_URL = _absolute_app_base() + "/api/voice/tool"

_VOICE_KNOWLEDGE_FILES = [
    Path(__file__).resolve().parent / "bot_knowledge.md",
    Path(__file__).resolve().parent / "construction_knowledge.md",
]


def _voice_prompt() -> str:
    """Combine the live knowledge base files with the construction voice prompt at request time."""
    parts = [VOICE_AGENT_PROMPT]
    try:
        from con_ai_agent import BusinessAIAgent
        parts.append(BusinessAIAgent._honesty_rules())
    except Exception:
        pass
    for path in _VOICE_KNOWLEDGE_FILES:
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if not text:
            continue
        parts.append("## OPERATING MANUAL — " + path.name + "\n" + text)
    return "\n\n".join(parts)


def _swaig_parameters(props: dict, required: list, notes: str = ""):
    # SignalWire validates every SWML document against its published schema, and
    # FunctionParameters allows only type/properties/required. `$comment` and
    # `additionalProperties` are not in that schema, so including them made the
    # WHOLE document invalid and the number failed the call before the AI ever
    # spoke. Keep the notes in the function description instead.
    return {
        "type": "object",
        "required": required,
        "properties": props,
    }


def _build_voice_swml(prompt: str, ai_params_extra: dict | None = None,
                      static_greeting: str = "",
                      machine_detection: bool = False,
                      global_data: dict | None = None) -> dict:
    # Latency and turn-taking, tuned from SignalWire's AI params reference:
    #   ai_model            gpt-4.1 was a slow first token on every turn;
    #                       4.1-mini answers in roughly half the time and still
    #                       calls tools reliably.
    #   end_of_speech_timeout 700ms default + model + TTS is the >2s stall.
    #                       500ms keeps it under two seconds without clipping
    #                       the last word.
    #   wait_for_user       false: the agent speaks first on an outbound call.
    #                       true was leaving dead air until the person talked.
    #   enable_barge        "complete" only yields to a finished utterance,
    #                       not to a cough or a TV.
    #   interrupt_on_noise  false (explicit): background noise must never stop
    #                       the agent mid-sentence.
    #   barge_min_words     2: a single "uh" does not interrupt.
    #   energy_level/VAD    less sensitive than default, so room noise is not
    #                       transcribed as speech.
    ai_params = {
        "ai_model": (os.getenv("VOICE_AI_MODEL") or "gpt-4.1-mini").strip(),
        "temperature": 0.6,
        "frequency_penalty": 0.2,
        "end_of_speech_timeout": 500,
        "turn_detection_timeout": 700,
        "energy_level": 62,
        "vad_config": "65",
        "interrupt_on_noise": False,
        "enable_barge": "complete",
        "barge_min_words": 2,
        "acknowledge_interruptions": True,
        "transparent_barge": True,
        # 4s was a nudge every time the caller took a breath, and on a call
        # that reached voicemail it became a "are you still there?" loop for
        # minutes. Give a real person time to think, and make the nudge itself
        # check in once rather than restart the wait every 4 seconds.
        "attention_timeout": 12000,
        "attention_timeout_prompt": (
            "The person has gone quiet. Ask once, briefly, whether they are "
            "still there. If you have already checked in during this call, say "
            "a short goodbye and end the call instead of asking again."
        ),
        "wait_for_user": False,
        "double_turns": False,
        "enable_thinking": False,
        "initial_sleep_ms": 0,
    }
    if ai_params_extra:
        ai_params.update(ai_params_extra)
    ai_block = {
        "prompt": {"text": prompt},
        "languages": [
            {
                "name": "English",
                "code": "en-US",
                "voice": "elevenlabs.rachel",
                "speech_fillers": ["one sec,", "sure,"],
            }
        ],
        "params": ai_params,
        "post_prompt_url": _absolute_app_base() + "/api/voice/debug",
        "pronounce": [
            {"replace": "Buildstack", "with": "build stack", "ignore_case": True},
            {"replace": "Vrbo", "with": "virbo", "ignore_case": True},
            {"replace": "Airbnb", "with": "air bnb", "ignore_case": True},
        ],
        "SWAIG": {
            "defaults": {"web_hook_url": _absolute_app_base() + "/api/voice/tool"},
            "functions": [
                                {
                                    "function": "register_lead",
                                    "description": "Save a new project request / lead with the caller's details. Use as soon as you have a name and phone number.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "name": {"type": "string", "description": "Caller's full name."},
                                            "phone": {"type": "string", "description": "Caller's phone in E.164, e.g. +17578469275."},
                                            "email": {"type": "string", "description": "Optional email."},
                                            "project_type": {"type": "string", "description": "Type of work, e.g. Kitchen, Whole-Home Renovation, Roofing."},
                                            "address": {"type": "string", "description": "Property address for the estimate."},
                                            "budget": {"type": "string", "description": "Any budget mentioned."},
                                            "timeline": {"type": "string", "description": "Any timeline mentioned."},
                                            "notes": {"type": "string", "description": "Other project details."},
                                        },
                                        ["name", "phone"],
                                    ),
                                },
                                {
                                    "function": "lookup_leads",
                                    "description": "Look up a caller's prior requests by phone number.",
                                    "parameters": _swaig_parameters(
                                        {"phone": {"type": "string", "description": "Phone used on the request."}},
                                        ["phone"],
                                    ),
                                },
                                {
                                    "function": "send_sms_message",
                                    "description": "Send a text message to a phone number (e.g. a link to the site or a scheduling note).",
                                    "parameters": _swaig_parameters(
                                        {
                                            "to": {"type": "string", "description": "Destination phone in E.164."},
                                            "body": {"type": "string", "description": "Text content."},
                                        },
                                        ["to", "body"],
                                    ),
                                },
                                {
                                    "function": "send_email_message",
                                    "description": "Send an email to a client (e.g. written scope, receipts, follow-ups).",
                                    "parameters": _swaig_parameters(
                                        {
                                            "to": {"type": "string", "description": "Recipient email."},
                                            "subject": {"type": "string", "description": "Email subject."},
                                            "body": {"type": "string", "description": "Email body text."},
                                        },
                                        ["to", "subject", "body"],
                                    ),
                                },
                                {
                                    "function": "estimate_materials",
                                    "description": "Build a line-item material cost estimate for a project type (kitchen, bath, whole-home, roofing, drywall, deck/fence, handyman, masonry, plumbing, electrical). Never quote materials from memory.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "project_type": {"type": "string", "description": "Project type: whole-home, kitchen, bath, roofing, drywall, deck/fence, handyman, masonry, plumbing, electrical, etc."},
                                            "sqft": {"type": "number", "description": "Approximate square footage the work covers."},
                                            "live": {"type": "boolean", "description": "Try a live materials API if configured; else price book."},
                                        },
                                        ["project_type"],
                                        "Convert the caller's scope to sqft first when possible.",
                                    ),
                                },
                                {
                                    "function": "get_material_price",
                                    "description": "Look up the current price for a single material SKU (e.g. stud_2x4x8, drywall_sheet_1/2, shingles_per_square, pex_a_1/2_per_ft, copper_wire_per_lb).",
                                    "parameters": _swaig_parameters(
                                        {"sku": {"type": "string", "description": "Material SKU to look up."}},
                                        ["sku"],
                                    ),
                                },
                                {
                                    "function": "search_materials",
                                    "description": "Search the Buildstack materials catalog for specific products by brand, style, color, category, or text — returns real brands with model numbers and store SKU/item numbers (Home Depot, Lowe's) plus 2026 retail ballpark prices. Use when a caller asks for a specific brand/style (e.g. 'Hampton Bay shaker cabinets', 'GAF Timberline HDZ shingles charcoal', 'LVP flooring', 'MOEN kitchen faucet') so you can name exact products + item numbers instead of guessing. Never invent a brand or SKU — only return what this tool returns.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "category": {"type": "string", "description": "Optional category: cabinets, countertops, flooring, roofing, fixtures."},
                                            "brand": {"type": "string", "description": "Optional brand, e.g. Hampton Bay, GAF, MOEN, Delta, TrafficMaster, Shaw."},
                                            "query": {"type": "string", "description": "Optional free-text search, e.g. 'shaker', 'charcoal', 'kitchen faucet', 'LVP'."},
                                            "store": {"type": "string", "description": "Optional store: Home Depot or Lowe's."},
                                            "limit": {"type": "integer", "description": "Max results to return (default 8)."},
                                        },
                                        [],
                                        "Search the catalog when the caller names a brand, style, or asks what a material costs.",
                                    ),
                                },
                                {
                                    "function": "create_deposit_link",
                                    "description": "Create a deposit link for a saved lead: a page showing the business Zelle handle and, below it, the ACH routing and account number, so the caller can pay the deposit directly. Use AFTER register_lead returns the lead id, then text the link with send_sms_message.",
                                    "parameters": _swaig_parameters(
                                        {"lead_id": {"type": "integer", "description": "The lead id returned by register_lead."}},
                                        ["lead_id"],
                                    ),
                                },
                                {
                                    "function": "list_leads",
                                    "description": "Look up clients/leads (statuses like new/contacted/quoted/deposit/in_progress/completed/lost). Use when the owner or a client asks about a project or lead status.",
                                    "parameters": _swaig_parameters(
                                        {"status": {"type": "string", "description": "Optional status filter: new, contacted, quoted, deposit, in_progress, completed, lost."}},
                                        [],
                                    ),
                                },
                                {
                                    "function": "update_lead_status",
                                    "description": "Move a lead to a new status (new, contacted, quoted, deposit, in_progress, completed, lost).",
                                    "parameters": _swaig_parameters(
                                        {
                                            "lead_id": {"type": "integer", "description": "Lead id to update."},
                                            "status": {"type": "string", "description": "New status: new, contacted, quoted, deposit, in_progress, completed, or lost."},
                                        },
                                        ["lead_id", "status"],
                                    ),
                                },
                                {
                                    "function": "lookup_permits",
                                    "description": "Look up local permits/permits we found by city or address.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "city": {"type": "string", "description": "City to search, e.g. Norfolk."},
                                            "address": {"type": "string", "description": "Street address to search."},
                                        },
                                        [],
                                    ),
                                },
                                {
                                    "function": "list_crew",
                                    "description": "List the crew with roles and contact info. Use for owner or scheduling questions.",
                                    "parameters": _swaig_parameters({}, []),
                                },
                                {
                                    "function": "lookup_crew_timesheets",
                                    "description": "Look up submitted crew timesheets, optionally filtered by crew member, project, or status (submitted/approved).",
                                    "parameters": _swaig_parameters(
                                        {
                                            "crew_id": {"type": "integer", "description": "Optional crew member id."},
                                            "project_id": {"type": "integer", "description": "Optional project id."},
                                            "status": {"type": "string", "description": "Optional timesheet status."},
                                        },
                                        [],
                                    ),
                                },
                                {
                                    "function": "get_accounting_summary",
                                    "description": "Pull revenue (payments + deposits) and payroll totals. Use for owner accounting questions.",
                                    "parameters": _swaig_parameters({}, []),
                                },
                                {
                                    "function": "get_business_summary",
                                    "description": "Quick totals: open leads, deposits collected, payroll status. Use for a fast business pulse check.",
                                    "parameters": _swaig_parameters({}, []),
                                },
                                {
                                    "function": "make_outbound_call",
                                    "description": "Place an outgoing phone call to a number RIGHT NOW and answer it as the voice agent (AI). Use when you promised to call someone back, or the owner asks the bot to reach out by phone.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "to": {"type": "string", "description": "Destination phone number in E.164 format, e.g. +17558469275."},
                                            "notes": {"type": "string", "description": "Optional reminder of why the call is being placed."},
                                        },
                                        ["to"],
                                    ),
                                },
                                {
                                    "function": "lookup_property",
                                    "description": "Look up a US property by street address and return square footage, beds, baths, year built, and stories. Use for any construction quote to size the job instead of guessing. NOTE: the property record may return only address/geo data with NO sqft/beds/baths — if sqft comes back empty, ask the caller for approximate square footage before quoting.",
                                    "parameters": _swaig_parameters(
                                        {"address": {"type": "string", "description": "Full property street address, e.g. 456 Oak Ave, Virginia Beach VA."}},
                                        ["address"],
                                    ),
                                },
                                {
                                    "function": "quote_project",
                                    "description": "Give a REAL ballpark quote for any construction trade (kitchen, bath, whole-home, roof, drywall, deck/fence, plus all trades). Looks up the property's square footage from the address, applies material grades the caller names (shingles 3-tab/architectural/20/30/40yr, countertop laminate/quartz/granite/marble, lumber standard/premium/engineered), saves the lead stamped with the range, and returns a spoken quote. If no sqft is available (address lookup had no size and caller gave none), it falls back to an assumed ~1,750 sq ft home and marks needs_sqft — say you can tighten the range if they give the square footage.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "project_type": {"type": "string", "description": "Type of work: kitchen, bath, whole-home, roof, drywall, deck/fence, basement, electrical, plumbing, etc."},
                                            "address": {"type": "string", "description": "Optional property street address. Use it so we can look up sqft."},
                                            "sqft": {"type": "number", "description": "Approximate square footage if known. Ask the caller for it when the address lookup doesn't return a size."},
                                            "materials": {"type": "string", "description": "Material choices the caller names, free text, e.g. 'architectural 30-year shingles, marble countertops, premium lumber'."},
                                            "name": {"type": "string", "description": "Optional caller name to attach."},
                                            "phone": {"type": "string", "description": "Optional caller phone in E.164."},
                                            "notes": {"type": "string", "description": "Optional project details."},
                                            "lead_id": {"type": "integer", "description": "Optional lead id to stamp the quoted range onto."},
                                        },
                                        ["project_type"],
                                        "Get the property address and pull real sqft; if no size comes back, ask the caller for approximate square footage before quoting; otherwise quote on the assumed size and note it.",
                                    ),
                                },
                                {
                                    "function": "get_inventory",
                                    "description": "List construction supply inventory on hand, optionally by category or only items at/below reorder level. Use for 'what supplies do we have' / 'what do we need' questions.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "company": {"type": "string", "description": "construction."},
                                            "category": {"type": "string", "description": "Optional category filter, e.g. roofing, lumber."},
                                            "low_only": {"type": "boolean", "description": "Only show items at or below reorder level."},
                                        },
                                        [],
                                    ),
                                },
                                {
                                    "function": "update_inventory",
                                    "description": "Adjust construction supply quantity on hand. Pass qty_delta to add/remove, or set_qty to set an absolute value. Use when supplies are used, restocked, or purchased.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "item_name": {"type": "string", "description": "Exact inventory item name."},
                                            "qty_delta": {"type": "number", "description": "Signed change: +5 for restock, -2 for used."},
                                            "company": {"type": "string", "description": "construction."},
                                            "category": {"type": "string", "description": "Optional category when creating the item."},
                                            "set_qty": {"type": "number", "description": "Optional absolute quantity to set."},
                                        },
                                        ["item_name"],
                                    ),
                                },
                                {
                                    "function": "reorder_report",
                                    "description": "List every construction supply at or below its reorder level — the restock shopping list.",
                                    "parameters": _swaig_parameters(
                                        {"company": {"type": "string", "description": "construction."}},
                                        [],
                                    ),
                                },
                                {
                                    "function": "find_people",
                                    "description": "Search employees (crew), customers, and leads by name, phone, or email. Use to recognize who's on the phone or to pull up a person's record.",
                                    "parameters": _swaig_parameters(
                                        {"query": {"type": "string", "description": "Name, phone, or email to search."}},
                                        ["query"],
                                    ),
                                },
                                {
                                    "function": "navigation_guide",
                                    "description": "Explain how to navigate our websites/apps for employees (crew), customers, or the owner (crew app, quotes, dashboards).",
                                    "parameters": _swaig_parameters(
                                        {
                                            "role": {"type": "string", "description": "employee, customer, or owner."},
                                            "company": {"type": "string", "description": "Optional: construction."},
                                        },
                                        [],
                                    ),
                                },
                            ],
        },
    }
    if static_greeting:
        ai_block["params"]["static_greeting"] = static_greeting
        ai_block["params"]["static_greeting_no_barge"] = False
    if global_data:
        ai_block["global_data"] = global_data
    main = [{"answer": {}}]
    if machine_detection:
        # Answering-machine detection runs before the agent says anything. On
        # the 2026-11-18 bid pass every dial that answered hit voicemail and
        # the agent spent minutes asking a recording whether it was still
        # there. `machine` and `fax` hang up; `unknown` (detector could not
        # decide) falls through to the agent, so this can only remove machine
        # calls, never a real conversation.
        main.append({
            "detect_machine": {
                "detectors": "amd",
                "detect_message_end": False,
                # 15s covers a normal voicemail greeting; a silently-answering
                # human gets the greeting after this instead of waiting the
                # 30s default. Voicemail starts talking within a second or two.
                "timeout": 15,
            }
        })
        main.append({
            "switch": {
                "variable": "detect_result",
                "case": {
                    "human": [{"ai": ai_block}],
                    "machine": [{"hangup": {}}],
                    "fax": [{"hangup": {}}],
                },
                "default": [{"ai": ai_block}],
            }
        })
    else:
        main.append({"ai": ai_block})
    return {"version": "1.0.0", "sections": {"main": main}}


def _vapi_inbound_sip_uri() -> str:
    """Where SignalWire should hand an inbound call so VAPI answers it.

    The business line is imported into Vapi as a BYO SIP number
    (+17578469275, credential f879b2ea-...), and its assistant
    ("bizstack-voice") answers using this app as its custom LLM at /vapi/llm.
    Vapi's documented inbound form for a BYO number is
    ``sip:{number}@{credential_id}.sip.vapi.ai``.

    Set VAPI_INBOUND_SIP_URI to override, or to the word "off" to serve the
    in-app SWML agent instead.
    """
    explicit = (os.getenv("VAPI_INBOUND_SIP_URI") or "").strip()
    if explicit.lower() in ("off", "none", "0", "false"):
        return ""
    if explicit:
        return explicit

    credential = (os.getenv("VAPI_SIP_CREDENTIAL_ID")
                  or "f879b2ea-02d1-4c8f-9346-f6e8a69217c2").strip()
    number = "".join(ch for ch in (os.getenv("SIGNALWIRE_PHONE_RAW")
                                   or os.getenv("SIGNALWIRE_PHONE")
                                   or "+17578469275") if ch.isdigit())
    if not (credential and number):
        return ""
    if not number.startswith("1"):
        number = "1" + number
    return f"sip:+{number}@{credential}.sip.vapi.ai"


@app.api_route("/voice.swml", methods=["GET", "POST"], operation_id="voice_swml")
@app.api_route("/voice-app.swml", methods=["GET", "POST"], operation_id="voice_app_swml")
async def voice_swml(db=Depends(get_db)):
    """Handle inbound calls to the Construction line.

    During business hours (8am-7pm ET, Mon-Sat), forward to the owner's personal
    cell if call_forwarding is enabled. After hours, the AI assistant answers.
    The owner can toggle forwarding on/off from the dashboard.
    """
    # Check if call forwarding is enabled and if it's business hours
    try:
        with db.cursor() as cur:
            cur.execute("SELECT value FROM app_settings WHERE key = 'call_forwarding_enabled';")
            row = cur.fetchone()
        forwarding_enabled = (row["value"] or "").lower() in ("1", "true", "yes") if row else False
        
        if forwarding_enabled:
            from datetime import datetime
            from zoneinfo import ZoneInfo
            now_et = datetime.now(ZoneInfo("America/New_York"))
            # Business hours are 8am-7pm ET, Mon-Sat (the documented behaviour).
            # CALL_FORWARDING_ALWAYS=1 preserves the temporary 24/7
            # Yelp-verification routing without another code edit.
            always = (os.getenv("CALL_FORWARDING_ALWAYS", "0") or "").strip().lower() in (
                "1", "true", "yes", "on")
            is_business_hours = always or ((8 <= now_et.hour < 19) and (now_et.weekday() < 6))
            print(f"[voice.swml] forwarding enabled; mode="
                  f"{'always' if always else 'business_hours'}; "
                  f"now={now_et.isoformat(timespec='minutes')}; eligible={is_business_hours}",
                  flush=True)

            if is_business_hours:
                # Fresh cursor: the one above is closed once its `with` block
                # exits. Reusing it raised "the cursor is closed" on every
                # inbound call, so forwarding never ran.
                with db.cursor() as cur:
                    cur.execute("SELECT value FROM app_settings WHERE key = 'owner_personal_cell';")
                    row = cur.fetchone()
                owner_cell = (row["value"] or "").strip() if row else ""
                if owner_cell:
                    print(f"[voice.swml] Forwarding call to owner at {owner_cell} (business hours)", flush=True)
                    # Return SWML that forwards the call
                    return JSONResponse(content={
                        "version": "1.0.0",
                        "sections": {"main": [
                            {"answer": {}},
                            {"say": "Thank you for calling BuildStack Construction. Connecting you now."},
                            {"dial": {"number": owner_cell, "callerId": SIGNALWIRE_NUMBER}},
                        ]},
                    })
    except Exception as exc:
        print(f"[voice.swml] Forwarding check failed: {exc}", flush=True)
    
    # Default: use the AI assistant (after hours or forwarding disabled)
    sip_uri = _vapi_inbound_sip_uri()
    if sip_uri:
        return JSONResponse(content={
            "version": "1.0.0",
            "sections": {"main": [{"answer": {}}, {"connect": {"to": sip_uri}}]},
        })
    return JSONResponse(content=_build_voice_swml(_voice_prompt()))


@app.api_route("/comms/outbound-voice.swml", methods=["GET", "POST"], operation_id="outbound_voice_swml")
async def outbound_voice_swml(request: Request, db=Depends(get_db)):
    to = request.query_params.get("to") or request.query_params.get("To") or ""
    if not to:
        try:
            form = dict(await request.form())
            to = form.get("to") or form.get("To") or ""
        except Exception:
            pass
    digits = "".join(ch for ch in str(to or "") if ch.isdigit())
    greeting = ""
    lead_name = ""
    project_type = ""
    call_name = (request.query_params.get("name") or "").strip()
    call_topic = (request.query_params.get("topic") or "").strip()
    if len(digits) >= 10:
        try:
            with db.cursor() as cur:
                cur.execute(
                    "SELECT id, name, phone, email, project_type, address, budget, timeline, description, status "
                    "FROM leads WHERE phone IS NOT NULL ORDER BY id DESC LIMIT 300;"
                )
                for r in cur.fetchall():
                    p = "".join(ch for ch in str(r.get("phone") or "") if ch.isdigit())
                    if p and p[-10:] == digits[-10:]:
                        lead_name = (r.get("name") or "").strip()
                        project_type = (r.get("project_type") or "").strip()
                        greeting = (
                            f"OUTBOUND CALL — you are the {company()['name']} voice assistant. "
                            f"You are calling {r.get('name') or 'this lead'}"
                            + (f" ({r.get('email') or r.get('phone')})" if (r.get('email') or r.get('phone')) else "")
                            + (f" about a {r.get('project_type')} project" if r.get("project_type") else "")
                            + (f" at {r.get('address')}" if r.get("address") else "")
                            + f" (lead #{r['id']}). The greeting already went out and identified you as the "
                              f"automated assistant. Do not repeat it. Answer what they actually say, keep it "
                              f"quick, friendly, low-pressure, and work toward a free walkthrough."
                        )
                        break
        except Exception as e:
            print(f"⚠️ OUTBOUND-SWML lead lookup failed: {e}", flush=True)
    if not greeting and (call_name or call_topic):
        greeting = (
            f"OUTBOUND CALL — you are the {company()['name']} voice assistant, calling "
            f"{call_name or 'this contact'} about {call_topic or 'a bid we sent'}. "
            "This is a business follow-up: be brief and professional, confirm they received "
            "the bid, ask who is reviewing it and when a decision is expected, and offer to "
            "answer scope questions. Do not invent pricing or dates."
        )
        lead_name = lead_name or call_name
    first = lead_name.split()[0] if lead_name else ""
    static_greeting = (
        f"Hi{', ' + first if first else ''}, this is Rachel, the automated assistant at "
        f"{company()['name']}."
        + (f" I'm calling about your {project_type} request." if project_type
           else (f" I'm following up on {call_topic}." if call_topic
                 else " I'm calling about your project request."))
        + " Is now an okay time to talk for a minute?"
    )
    prompt = (greeting + "\n\n" if greeting else "") + _voice_prompt()
    # Legally required behaviour on every outbound call. This is not a style
    # preference: the assistant must identify itself as automated, tell the
    # person they can opt out, and stop the moment they do.
    prompt = (
        "LEGAL REQUIRED BEHAVIOUR FOR THIS OUTBOUND CALL: you are an automated AI "
        "assistant, not a person. The greeting has already said so; do not repeat it. "
        "If asked whether you are a human, a robot or a recording, answer truthfully "
        "that you are an AI assistant. Tell them once, early, that they can say 'stop' "
        "at any time and you will remove their number. Never invent a price, date, "
        "availability, permit outcome or commitment. If they say stop, do not call, "
        "remove me or take me off the list: apologise, confirm the number is removed, "
        "end the call, and do not try to save the sale.\n\n"
        "IF NOBODY IS THERE: a voicemail greeting, a recorded message, an automated "
        "menu, or someone saying 'please leave a message after the tone' is not the "
        "person you called. Say one short sentence — who you are and the number to "
        "call back — then end the call. Never ask a recording a question, never wait "
        "on it, and never repeat 'are you still there' more than once.\n\n"
        "SOUND LIKE A PERSON: use contractions and short sentences; keep most replies "
        "under 25 words; answer the question they asked instead of restating it; ask one "
        "question at a time; never list options like a menu. If you hear background "
        "noise, a TV or a side conversation, stay quiet and wait — never stop mid-sentence "
        "for a noise, and never say 'I didn't catch that' twice in a row. If the line is "
        "bad, say you'll call back and end it.\n\n" + prompt)
    return JSONResponse(content=_build_voice_swml(
        prompt,
        static_greeting=static_greeting,
        # Kill switch: if the carrier rejects the detector, one env var gets the
        # old call flow back without a code change. Explicit parse -- an env
        # value of "false" is truthy and must not enable it.
        machine_detection=(
            str(os.getenv("DISABLE_OUTBOUND_AMD", "")).strip().lower()
            not in ("1", "true", "yes")
        ),
        # The post-prompt report does not carry the dialled number, and a bid
        # follow-up has no lead row to look it up from, so seed it here. It
        # comes back in `global_data` and the call log can name both ends.
        global_data=({"destination_number": _e164_number(to)}
                     if _e164_number(to) else None),
        ai_params_extra={
            "direction": "outbound",
            "wait_for_user": False,
            "outbound_attention_timeout": 10000,
            # A bid follow-up is a short call. This is the backstop for a call
            # that gets stuck talking to something that is not a person.
            "hard_stop_time": "6:00",
        },
    ))


def _voice_openai_tools() -> list:
    """Derive OpenAI function schemas from the canonical SWAIG function list."""
    try:
        sw = _build_voice_swml(_voice_prompt())
        funcs = sw["sections"]["main"][1]["ai"]["SWAIG"].get("functions", [])
    except Exception:
        funcs = []
    out = []
    for f in funcs:
        name = f.get("function")
        if not name or name not in VOICE_ALLOWED_TOOLS:
            continue
        out.append({
            "type": "function",
            "function": {
                "name": name,
                "description": f.get("description", ""),
                "parameters": f.get("parameters") or {"type": "object", "properties": {}},
            },
        })
    return out


def _voice_tool_dispatch(db, name: str, args: dict) -> str:
    """Run one voice tool and turn its result into spoken text."""
    if name not in VOICE_ALLOWED_TOOLS:
        return (f"That isn't something I can do on this call. Call or text us at "
                f"{company()['phone']} and the office will help.")
    if not isinstance(args, dict):
        return "I didn't catch all the details. Could you repeat the date and time?"
    try:
        handlers = build_tool_handlers(db, stripe_svc)
        result = handlers[name](**args)
    except TypeError as e:
        print(f"⚠️ VAPI-TOOL bad args: {e}", flush=True)
        return "I didn't catch all the details. Could you repeat the date and time?"
    except Exception as e:
        print(f"⚠️ VAPI-TOOL error: {e}", flush=True)
        return "That hit a snag — I'll have the team follow up by text."
    return _swaig_tool_response_text(name, result)


def _vapi_messages_to_openai(payload: dict) -> list:
    """Convert Vapi customLLM messages into OpenAI-format messages with our voice prompt.

    Vapi always injects its own generic system message ("You are an assistant."),
    which would otherwise overwrite our voice brain — so inbound system messages
    are dropped and our `_voice_prompt()` stays authoritative.
    """
    conversation = [{"role": "system", "content": _voice_prompt()}]
    for m in payload.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "system":
            continue
        content = m.get("content")
        if isinstance(content, list):
            parts = []
            for seg in content:
                if isinstance(seg, dict):
                    parts.append(str(seg.get("text") or seg.get("value") or ""))
                elif isinstance(seg, str):
                    parts.append(seg)
            content = " ".join(p for p in parts if p)
        elif content is None:
            continue
        if role not in ("user", "assistant", "tool"):
            continue
        item = {"role": role, "content": str(content)}
        if role == "tool":
            item["tool_call_id"] = m.get("toolCallId") or m.get("tool_call_id") or "vapi_call"
        conversation.append(item)
    return conversation


_CATALOG_CATEGORY_KEYWORDS = {
    "cabinets": ("cabinet", "cabinets", "cabinetry"),
    "countertops": ("counter", "counters", "countertop", "countertops"),
    "flooring": ("flooring", "floor", "floors", "hardwood", "vinyl plank", "lvp", "carpet"),
    "fixtures": ("fixture", "fixtures", "faucet", "faucets", "shower", "toilet", "sink"),
    "roofing": ("roof", "roofing", "shingle", "shingles"),
}

_CATALOG_PLAN_CONTEXT_TURNS = 4


def _vapi_catalog_search_plan(messages):
    """Work out which material categories this turn is really asking about.

    The model tends to answer brand/price questions straight from memory instead
    of calling search_materials, which is how it starts quoting item numbers that
    aren't in the catalog. Scanning the recent conversation for actual category
    words gives the caller something concrete to force a real catalog lookup on.
    System turns are skipped on purpose: the voice prompt always lists the whole
    catalog, so it would match every single question.
    """
    if not messages:
        return None
    recent = [m for m in messages if isinstance(m, dict) and m.get("role") != "system"]
    recent = recent[-_CATALOG_PLAN_CONTEXT_TURNS:]
    found = []
    for message in recent:
        content = str(message.get("content") or "").lower()
        if not content:
            continue
        for category, words in _CATALOG_CATEGORY_KEYWORDS.items():
            if category in found:
                continue
            if any(word in content for word in words):
                found.append(category)
    return found or None


def _vapi_assistant_text(client, model, messages, tools, db,
                         tool_choice=None, material_categories=None) -> str:
    """Run the voice conversation through OpenAI, executing allowed tools, and
    return the final assistant text. Mirrors the SWML tool loop.

    tool_choice forces one tool call on the opening turn (used to pin
    search_materials), and material_categories rewrites that first lookup so the
    model's own brand/store picks can't filter the catalog down to nothing.
    """
    material_categories = list(material_categories or [])
    material_categories = [c for c in material_categories if c]
    # A caller on a phone will not wait forever. Each turn is a full model
    # round-trip against a 40k-character prompt, and a model that keeps asking
    # for tools can burn the whole budget before saying a word. When the
    # budget runs out we answer with whatever we have, so the caller hears
    # something instead of silence.
    try:
        deadline_s = float(os.getenv("VOICE_TOOL_DEADLINE_SECONDS", "25") or 25)
    except (TypeError, ValueError):
        deadline_s = 25.0
    started = time.monotonic()
    last_text = ""
    for turn in range(6):
        if time.monotonic() - started > deadline_s:
            print(f"⚠️ VAPI-DEADLINE hit after {time.monotonic() - started:.1f}s", flush=True)
            break
        call_kwargs = {"model": model, "messages": messages, "tools": tools, "temperature": 0.7}
        if turn == 0 and tool_choice:
            call_kwargs["tool_choice"] = tool_choice
        resp = client.chat.completions.create(**call_kwargs)
        msg = resp.choices[0].message
        tool_calls = getattr(msg, "tool_calls", None)
        if not tool_calls:
            return (msg.content or "").strip() or "One moment — let me check that for you."
        if (msg.content or "").strip():
            last_text = msg.content.strip()
        calls = []
        for tc in tool_calls:
            calls.append({"id": tc.id, "type": "function",
                          "function": {"name": tc.function.name, "arguments": tc.function.arguments}})
        messages.append({"role": "assistant", "content": msg.content or "", "tool_calls": calls})
        for tc in tool_calls:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except Exception:
                args = {}
            if not isinstance(args, dict):
                args = {}
            if turn == 0 and material_categories and tc.function.name == "search_materials":
                args.pop("brand", None)
                args.pop("store", None)
                args["category"] = " ".join(material_categories)
                args["query"] = ""
                args["limit"] = 9
            try:
                result = _voice_tool_dispatch(db, tc.function.name, args)
            except Exception as e:
                print(f"⚠️ VAPI-TOOL {tc.function.name} crash: {e}", flush=True)
                result = (f"That didn't go through. Call or text us at {company()['phone']} "
                          f"and the office will sort it out.")
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": str(result)})
    return last_text or "Let me pass this to the team to get you squared away — they'll follow up by text."


def _vapi_sse_response(text: str, model: str, completion_id: str) -> StreamingResponse:
    """Stream assistant text back to Vapi as OpenAI-format SSE chunks."""
    def gen():
        created = int(time.time())
        words = (text + " ").split(" ")
        for i, word in enumerate(words):
            # OpenAI opens a stream with a role-only chunk. Vapi tolerates its
            # absence, but sending it keeps the shape canonical.
            delta = {"role": "assistant", "content": word + " "} if i == 0 else {"content": word + " "}
            chunk = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": delta,
                             "logprobs": None, "finish_reason": None}],
            }
            yield f"data: {json.dumps(chunk)}\n\n"
        done = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {}, "logprobs": None, "finish_reason": "stop"}],
        }
        yield f"data: {json.dumps(done)}\n\n"
        yield "data: [DONE]\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "Connection": "keep-alive"})


VOICE_MODEL_DOWN_TEXT = (
    "I'm sorry, I'm having trouble on my end right now. Please try calling back "
    "in a few minutes, or request a free quote on our website and we'll call you."
)


@app.api_route("/vapi/llm", methods=["POST"])
@app.api_route("/vapi/llm/chat/completions", methods=["POST"])
async def vapi_llm(request: Request, db=Depends(get_db)):
    """OpenAI-compatible chat completion served to Vapi's customLLM provider.

    Runs the same voice prompt + tool harness as the SWML agent, so the brains
    stay entirely in this app. Vapi only supplies the transcript + audio.
    """
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    from openai import OpenAI
    # Same treatment as the hosts app: voice gets its own base URL rather than
    # sharing OPENAI_BASE_URL, because repointing that would drag web_search
    # and every other OpenAI caller with it -- and search uses the Responses
    # API, which is not Zen-compatible.
    _base = (os.getenv("VOICE_BASE_URL") or "").strip()
    _key = os.getenv("OPENAI_API_KEY") or ""
    if _base:
        # Zen's free models need no credential. The SDK refuses to construct
        # with an empty api_key, so pass a placeholder and blank the header;
        # a non-empty Authorization gets an instant 401.
        _noauth = os.getenv("VOICE_NO_AUTH", "").lower() in ("1", "true", "yes")
        client = OpenAI(api_key=_key or "zen",
                        base_url=_base.rstrip("/"),
                        default_headers={"Authorization": ""} if _noauth else None)
    else:
        client = OpenAI(api_key=_key)
    model = os.getenv("OPENAI_VOICE_MODEL", "gpt-4o-mini")
    messages = _vapi_messages_to_openai(payload)
    tools = _voice_openai_tools() or None

    material_categories = _vapi_catalog_search_plan(messages)
    forced_choice = None
    if material_categories:
        forced_choice = {"type": "function", "function": {"name": "search_materials"}}
    try:
        text = _vapi_assistant_text(client, model, messages, tools, db,
                                    tool_choice=forced_choice,
                                    material_categories=material_categories)
    except Exception as e:
        # A 500 here is the worst outcome on a phone call: Vapi speaks the
        # greeting and then goes silent for the rest of the call. That is what
        # happened on 2026-10-28 when the OpenAI key was rejected (401) -- every
        # caller to the business line got dead air. Speak a fallback instead,
        # and log loudly: a model failure on the voice line is an outage.
        print(f"❌ VAPI-LLM model call failed ({type(e).__name__}): {str(e)[:300]}", flush=True)
        text = VOICE_MODEL_DOWN_TEXT
    completion_id = "chatcmpl-" + str(uuid.uuid4()).replace("-", "")
    if payload.get("stream"):
        return _vapi_sse_response(text, model, completion_id)
    created = int(time.time())
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [{"index": 0,
                     "message": {"role": "assistant", "content": text},
                     "logprobs": None,
                     "finish_reason": "stop"}],
    }


VOICE_ALLOWED_TOOLS = {
    "register_lead",
    "lookup_leads",
    "send_sms_message",
    "send_email_message",
    "estimate_materials",
    "get_material_price",
    "search_materials",
    "create_deposit_link",
    "list_leads",
    "update_lead_status",
    "lookup_permits",
    "list_crew",
    "lookup_crew_timesheets",
    "get_accounting_summary",
    "get_business_summary",
    "make_outbound_call",
    "lookup_property",
    "quote_project",
    "get_inventory",
    "update_inventory",
    "reorder_report",
    "find_people",
    "navigation_guide",
}


def _swaig_tool_response_text(name: str, result) -> str:
    if isinstance(result, dict) and result.get("ok") is False:
        return str(result.get("error") or result.get("message")
                   or f"That didn't work. Call or text us at {company()['phone']} for help.")
    if name == "register_lead":
        return "Got it — I saved your project details and our estimator will call you back to schedule a free estimate."
    if name == "lookup_leads":
        leads = result.get("leads") or []
        if not leads:
            return f"No prior request found for {result.get('phone', 'that number')}."
        lines = [f"{l.get('project_type') or 'Project'} — {l.get('status')}" for l in leads[:3]]
        return "Requests: " + "; ".join(lines)
    if name == "send_sms_message":
        return "Text sent." if result.get("ok") else str(result.get("error") or "Text couldn't be sent.")
    if name == "send_email_message":
        if result.get("ok"):
            return f"Email sent to {result.get('sent_to')}."
        return str(result.get("error") or "Email couldn't be sent.")
    if name == "estimate_materials":
        est = (result.get("estimate") or {}) if result.get("ok") else {}
        lines = est.get("lines") or []
        if result.get("ok") and lines:
            total_low = est.get("total_low_dollars") or 0
            total_high = est.get("total_high_dollars") or 0
            return f"Materials ballpark: ${total_low:,.0f} to ${total_high:,.0f}. Source: {est.get('source', 'price book')}."
        return str(result.get("error") or "I can't pull material pricing on that right now.")
    if name == "get_material_price":
        if result.get("ok"):
            return f"{result.get('sku')} is about ${result.get('price_dollars'):,.0f}."
        return str(result.get("error") or "I couldn't find that material.")
    if name == "search_materials":
        items = result.get("items") or []
        if not items:
            return "I don't have that exact product in the catalog yet, but the builder gives exact brands and item numbers on the free in-person quote."

        def _describe_material(it):
            brand = it.get("brand") or ""
            model = it.get("model") or ""
            color = it.get("color") or ""
            sku = it.get("sku") or ""
            how = f" (item {sku})" if sku else f" (model {model})" if model else ""
            if it.get("unit") == "sqft":
                if it.get("price_high_dollars"):
                    return f"{brand} {it.get('name', '')} {color} at roughly ${it.get('price_dollars'):.0f} to ${it.get('price_high_dollars'):.0f} per square foot{how}"
                return f"{brand} {it.get('name', '')} {color} at about ${it.get('price_dollars'):.0f} per square foot{how}"
            if it.get("price_high_dollars"):
                return f"{brand} {it.get('name', '')} {color} roughly ${it.get('price_dollars'):,.0f} to ${it.get('price_high_dollars'):,.0f} each{how}"
            return f"{brand} {it.get('name', '')} {color} about ${it.get('price_dollars'):,.0f} each{how}"

        def _category_of(it):
            return str(it.get("category") or "").strip().lower()

        categories = []
        for it in items:
            cat = _category_of(it)
            if cat and cat not in categories:
                categories.append(cat)

        if len(categories) > 1:
            spoken = []
            for cat in categories:
                first = next(it for it in items if _category_of(it) == cat)
                spoken.append(f"{cat.title()} option, {_describe_material(first)}")
            retailers = []
            for it in items:
                for part in str(it.get("store") or "").split("/"):
                    part = part.strip()
                    if part and part not in retailers:
                        retailers.append(part)
            out = "; next, ".join(spoken)
            if retailers:
                out += f". Available at {' and '.join(retailers)}."
            return out + " Tell me the style or brand you want and I'll check more."

        spoken = [_describe_material(it) for it in items[:5]]
        return "; next, ".join(spoken[:3]) + (
            f". Available at {items[0].get('store')}." if items and items[0].get("store") else ""
        ) + (" Tell me the style or brand you want and I'll check more." if len(items) > 3 else "")
    if name == "create_deposit_link":
        if result.get("ok"):
            return f"Deposit link ready: {result.get('url')}."
        return str(result.get("error") or "The deposit link couldn't be created right now.")
    if name == "list_leads":
        leads = result.get("leads") or []
        if not leads:
            return "No leads found."
        lines = [f"{l.get('name', 'Client')} — {l.get('project_type') or l.get('status') or 'lead'} — {l.get('status')} (lead #{l.get('id')})" for l in leads[:8]]
        return "Leads: " + "; ".join(lines)
    if name == "update_lead_status":
        if result.get("ok"):
            return f"Lead #{result.get('lead_id')} is now {result.get('status')}."
        return str(result.get("error") or "Couldn't update that lead.")
    if name == "lookup_permits":
        permits = result.get("permits") or []
        if not permits:
            return "No permits found for that search."
        lines = [f"{p.get('permit_number') or p.get('address') or 'Permit'} — {p.get('work_type') or p.get('job_description') or ''}" for p in permits[:5]]
        return "Permits: " + "; ".join(lines)
    if name == "list_crew":
        crew = result.get("crew") or []
        if not crew:
            return "No crew on file."
        lines = [f"{c.get('name')} — {c.get('role')}" for c in crew[:8]]
        return "Crew: " + "; ".join(lines)
    if name == "lookup_crew_timesheets":
        rows = result.get("timesheets") or []
        if not rows:
            return "No timesheets found."
        lines = [f"{t.get('crew_name') or 'Crew member'} — {t.get('work_date')} {t.get('hours')}h ({t.get('status')})" for t in rows[:6]]
        return "Timesheets: " + "; ".join(lines)
    if name == "get_accounting_summary":
        if result.get("ok"):
            return (f"Collected ${result.get('total_collections_cents', 0) / 100:,.0f}, "
                    f"deposits ${result.get('collected_deposits_cents', 0) / 100:,.0f}, "
                    f"payroll paid ${result.get('payroll_paid_total_cents', 0) / 100:,.0f}.")
        return str(result.get("error") or "Couldn't pull accounting right now.")
    if name == "get_business_summary":
        if result.get("ok"):
            return f"{result.get('total_leads')} total leads, {result.get('open_leads')} open, {result.get('deposits_collected') or 0} deposits collected."
        return str(result.get("error") or "Couldn't pull the summary right now.")
    if name == "make_outbound_call":
        if result.get("ok"):
            return f"I'm calling {result.get('to')} now."
        return str(result.get("error") or "I couldn't place that call right now.")
    if name == "lookup_property":
        if not result.get("ok"):
            if result.get("configured") is False:
                return "I don't have property records hooked up yet — could you tell me the approximate square footage instead?"
            return str(result.get("error") or "I couldn't pull that property right now.")
        parts = [f"{result.get('address') or 'That property'}"]
        if result.get("sqft"):
            parts.append(f"about {result['sqft']:,.0f} square feet")
        if result.get("beds"):
            parts.append(f"{result['beds']:,.0f} bedrooms")
        if result.get("baths"):
            parts.append(f"{result['baths']:,.0f} baths")
        if result.get("year_built"):
            parts.append(f"built {result['year_built']:,.0f}")
        return ". ".join(parts) + "."
    if name == "quote_project":
        if not result.get("ok"):
            return str(result.get("error") or "I couldn't pull that quote right now.")
        words = [f"Ballpark for {result.get('label') or result.get('project_type')}"]
        words.append(f"({result.get('quantifier') or 'project'})")
        words.append(f"is ${result.get('low_est', 0):,.0f} to ${result.get('high_est', 0):,.0f}")
        if result.get("material_notes"):
            words.append("based on " + ", ".join(result["material_notes"]))
        if result.get("assumed_sqft"):
            words.append("— I assumed a typical ~1,750 square foot home since I didn't have the property size")
        if result.get("needs_sqft"):
            words.append("If you can give me the approximate square footage I'll tighten that range right away.")
        words.append("Final price comes from a free on-site walkthrough.")
        return " ".join(words)
    if name == "get_inventory":
        items = result.get("items") or []
        if not items:
            return f"No {result.get('company', '')} inventory on record."
        lines = [f"{i.get('item_name')}: {i.get('qty_on_hand'):g} {i.get('unit') or ''} on hand" + (" (reorder!)" if i.get("low") else "") for i in items[:10]]
        return f"{result.get('company')} supplies — " + "; ".join(lines)
    if name == "update_inventory":
        if result.get("ok"):
            return f"{result.get('item')} is now {result.get('qty_on_hand'):g}" + (" — at reorder level, time to restock" if result.get("low") else "") + "."
        return str(result.get("error") or "Couldn't update inventory.")
    if name == "reorder_report":
        items = result.get("items") or []
        if not items:
            return "Nothing's at the reorder line right now."
        lines = [f"{i.get('item_name')}: {i.get('qty_on_hand'):g} {i.get('unit') or ''} (reorder at {i.get('reorder_level'):g})" for i in items[:10]]
        return "Restock list: " + "; ".join(lines)
    if name == "find_people":
        if not result.get("ok"):
            return str(result.get("error") or "No one found.")
        lines = [f"{p.get('name')} — {p.get('kind')} ({p.get('company')})" + (f" — {p.get('phone')}" if p.get("phone") else "") for p in result["people"][:6]]
        return "Found: " + "; ".join(lines)
    if name == "navigation_guide":
        pages = result.get("pages") or []
        if not pages:
            return "I can walk you through any of our sites — what would you like?"
        return "Here's how to get around: " + " ".join(pages[:4])
    return json.dumps(result, default=str, ensure_ascii=False)


_SW_CALL_CACHE: dict = {}
_SW_CALL_CACHE_TTL = 300


def _signalwire_call_exists(call_id: str) -> bool:
    """True when ``call_id`` is a real call on our own SignalWire account.

    The SWAIG tool webhook arrives from SignalWire with no session cookie, so
    the old require_admin() rejected every tool call on every call: the
    assistant could answer a caller and then do nothing at all. A stranger
    cannot mint a call SID, so asking SignalWire whether the call exists on our
    account authorises the request without a shared secret (which the public
    /voice.swml would leak anyway).
    """
    if not call_id:
        return False
    now = time.time()
    hit = _SW_CALL_CACHE.get(call_id)
    if hit and now - hit[0] < _SW_CALL_CACHE_TTL:
        return hit[1]

    pid = (os.getenv("SIGNALWIRE_PROJECT_ID") or "").strip()
    tok = (os.getenv("SIGNALWIRE_API_TOKEN") or "").strip()
    space = (os.getenv("SIGNALWIRE_SPACE_URL") or "").strip().rstrip("/")
    if not (pid and tok):
        return False
    if not space.startswith("http"):
        space = "https://" + space

    ok = False
    try:
        auth = _b64.b64encode(f"{pid}:{tok}".encode()).decode()
        req = urllib.request.Request(
            f"{space}/api/laml/2010-04-01/Accounts/{pid}/Calls/{call_id}.json",
            headers={"Authorization": "Basic " + auth,
                     "Accept": "application/json",
                     "User-Agent": "BuildStack/1.0"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            ok = bool(json.loads(resp.read().decode() or "{}").get("sid"))
    except Exception as exc:  # noqa: BLE001 - a lookup failure must not crash the call
        print(f"[voice-tool] call lookup failed for {call_id}: {exc}", flush=True)

    if len(_SW_CALL_CACHE) > 500:
        _SW_CALL_CACHE.clear()
    _SW_CALL_CACHE[call_id] = (now, ok)
    return ok


def _voice_tool_authorized(request: Request, payload: dict) -> bool:
    """Owner session OR a tool call from a live call on our account."""
    actor = current_actor(request)
    if actor and actor.get("role") == "admin":
        return True
    call_id = str(payload.get("call_id") or "").strip()
    if not call_id:
        call = payload.get("call")
        if isinstance(call, dict):
            call_id = str(call.get("call_id") or call.get("id") or "").strip()
    return _signalwire_call_exists(call_id)


@app.api_route("/api/voice/tool", methods=["POST"])
async def voice_tool(request: Request, db=Depends(get_db)):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    if not _voice_tool_authorized(request, payload):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Voice tool call not tied to a live SignalWire call.")

    function_name = payload.get("function") or payload.get("function_name")
    argument = payload.get("argument")
    args = None
    if isinstance(argument, dict):
        parsed = argument.get("parsed")
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
            args = parsed[0]
        if args is None:
            raw = (argument.get("raw") or "").strip()
            if raw:
                try:
                    loaded = json.loads(raw)
                    args = loaded if isinstance(loaded, dict) else None
                except Exception:
                    args = None

    print(f"VOICE-TOOL call={function_name} args={json.dumps(args) if args is not None else None}", flush=True)

    if not function_name or function_name not in VOICE_ALLOWED_TOOLS:
        return JSONResponse({"response": (
            f"That isn't something I can do on this call. Call or text us at "
            f"{company()['phone']} and the office will help.")})
    if not isinstance(args, dict):
        return JSONResponse({"response": "I didn't catch the details. Could you repeat that?"})

    try:
        handlers = build_tool_handlers(db, stripe_svc)
        result = handlers[function_name](**args)
    except TypeError as e:
        print(f"⚠️ VOICE-TOOL bad args: {e}", flush=True)
        return JSONResponse({"response": "I didn't catch all the details. Could you repeat that?"})
    except Exception as e:
        print(f"⚠️ VOICE-TOOL error: {e}", flush=True)
        return JSONResponse({"response": "That hit a snag — I'll have the team follow up by text."})

    text = _swaig_tool_response_text(function_name, result)
    print(f"VOICE-TOOL result={text[:400]}", flush=True)
    return JSONResponse({"response": text})


def _transcript_says_stop(call_log) -> bool:
    """True when the person on the call asked us to stop.

    Only the caller's turns count. The assistant's own legal prompt repeats
    the word "stop" ("you can say stop at any time"), and scanning that would
    suppress every number the bot ever dialled.
    """
    if not isinstance(call_log, list):
        return False
    try:
        import outbound_campaign
    except Exception:
        return False
    for entry in call_log:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("role") or "").strip().lower() not in ("user", "caller"):
            continue
        if outbound_campaign.wants_stop(str(entry.get("content") or "")):
            return True
    return False


def _is_our_number(number) -> bool:
    """True when the payload number is one of our own lines, not a lead's."""
    digits = re.sub(r"\D", "", str(number or ""))[-10:]
    if len(digits) < 10:
        return False
    ours = {re.sub(r"\D", "", str(value or ""))[-10:] for value in
            (getattr(signalwire, "from_number", ""), SIGNALWIRE_NUMBER,
             company().get("phone_e164"))}
    return digits in {num for num in ours if num}


def _our_line_number() -> str:
    """Our own voice line in E.164, or ``"unknown"`` when none is usable.

    ``SIGNALWIRE_NUMBER`` falls back to the literal string ``"system"`` when the
    env var is missing, which must never be written into a phone column.
    """
    for value in (getattr(signalwire, "from_number", ""), SIGNALWIRE_NUMBER,
                  company().get("phone_e164")):
        digits = re.sub(r"\D", "", str(value or ""))
        if len(digits) == 11 and digits.startswith("1"):
            return "+" + digits
        if len(digits) == 10:
            return "+1" + digits
    return "unknown"


def _voice_call_sides(db, data: dict, call_id):
    """``(direction, other party's number)`` for a post-prompt report.

    SignalWire's post-prompt payload carries ``call_id`` and
    ``caller_id_number``, not from/to, and ``caller_id_number`` is *our* line on
    a call we placed. The ``bot_calls`` row written at dial time is the only
    reliable statement of which way the call went, so it is consulted first.
    """
    direction = str(data.get("direction") or "").strip().lower()
    lead_id = None
    if call_id:
        try:
            with db.cursor() as cur:
                cur.execute(
                    "SELECT lead_id, direction FROM bot_calls WHERE call_sid = %s LIMIT 1;",
                    (str(call_id),))
                row = cur.fetchone() or {}
            lead_id = row.get("lead_id")
            direction = direction or str(row.get("direction") or "").strip().lower()
        except Exception as exc:
            print(f"⚠️ VOICE-DEBUG opt-out lookup failed: {exc}", flush=True)
            try:
                db.rollback()
            except Exception:
                pass

    from_number = str(data.get("from") or data.get("From")
                      or data.get("caller_number")
                      or data.get("caller_id_number")
                      or data.get("caller") or "").strip()
    global_data = data.get("global_data") if isinstance(data.get("global_data"), dict) else {}
    caller_id = str(global_data.get("caller_id_number") or "").strip()
    to_number = str(data.get("to") or data.get("To")
                    or data.get("destination_number")
                    or data.get("customer_number") or "").strip()
    if not direction:
        # No direction and no bot_calls row: our own line tells us which end
        # the other party is on.
        if _is_our_number(from_number) and not _is_our_number(to_number):
            direction = "outbound"
        elif _is_our_number(to_number) and not _is_our_number(from_number):
            direction = "inbound"

    if direction == "outbound":
        number = to_number
        if not number or _is_our_number(number):
            # `global_data.destination_number` is seeded by the outbound SWML
            # route; a bid follow-up has no lead row to fall back to.
            seeded = str(global_data.get("destination_number") or "").strip()
            number = seeded if seeded and not _is_our_number(seeded) else ""
        if not number and lead_id:
            try:
                with db.cursor() as cur:
                    cur.execute("SELECT phone FROM leads WHERE id = %s;", (lead_id,))
                    number = str((cur.fetchone() or {}).get("phone") or "").strip()
            except Exception as exc:
                print(f"⚠️ VOICE-DEBUG lead phone lookup failed: {exc}", flush=True)
        return direction, number
    # Inbound: the caller is who asked us to stop. caller_id_number is the
    # post-prompt payload's own field for that; from/caller are older shapes.
    return direction, (from_number or caller_id)


def _spoken_opt_out_number(db, data: dict, call_id):
    """The number that opted out, best source first."""
    return _voice_call_sides(db, data, call_id)[1]


def _record_spoken_opt_out(db, data: dict, call_id) -> bool:
    """Suppress a number that said stop, so no later campaign can dial it."""
    number = _spoken_opt_out_number(db, data, call_id)
    digits = re.sub(r"\D", "", number)
    if len(digits) < 10:
        print(f"⚠️ VOICE-DEBUG spoken opt-out with no usable number: {number!r}", flush=True)
        return False
    if _is_our_number(number):
        return False
    try:
        suppression.honor_opt_out(db, phone=number,
                                  reason="said stop on an AI call", actor="voice-agent")
    except Exception as exc:
        print(f"⚠️ VOICE-DEBUG spoken opt-out could not be recorded for {number}: {exc}",
              flush=True)
        return False
    if call_id:
        try:
            with db.cursor() as cur:
                cur.execute("UPDATE bot_calls SET status = 'opted_out' WHERE call_sid = %s;",
                            (str(call_id),))
            db.commit()
        except Exception as exc:
            # The suppression entry is the thing that stops the next dial; a
            # failed status update is cosmetic by comparison.
            print(f"⚠️ VOICE-DEBUG could not mark {call_id} opted_out: {exc}", flush=True)
    print(f"📞[call] spoken opt-out suppressed {number}", flush=True)
    return True


@app.api_route("/api/voice/debug", methods=["GET", "POST"], operation_id="voice_debug")
async def voice_debug(request: Request, db=Depends(get_db)):
    raw = await request.body()
    try:
        data = json.loads(raw or b"{}")
    except Exception:
        data = {"raw": raw.decode("utf-8", "replace")[:4000]}
    if not isinstance(data, dict):
        data = {"raw": json.dumps(data, default=str)[:4000]}
    print(f"VOICE-DEBUG {json.dumps(data, default=str)[:4000]}", flush=True)

    actions = data.get("action")
    if actions and "fetch_conversation" in (actions if isinstance(actions, list) else [actions]):
        return JSONResponse({"conversation_summary": None})

    call_id = (data.get("call_id") or data.get("ai_session_id") or data.get("conversation_id")) if isinstance(data, dict) else None
    agent_summary = (data.get("summary") or "").strip() if isinstance(data, dict) else ""
    call_log = data.get("call_log") if isinstance(data, dict) else None
    if agent_summary or call_log:
        transcript = None
        if isinstance(call_log, list):
            lines = []
            for entry in call_log:
                if not isinstance(entry, dict) or not entry.get("content"):
                    continue
                role = str(entry.get("role") or "").strip().lower()
                # `system` is the agent's own prompt, and the
                # assistant-manual/system-log turns are the speech fillers
                # ("one sec,", "sure,") SignalWire logs around a real reply.
                # None of it was said to the person on the call, and leading
                # with the prompt is how /monitor ended up showing the legal
                # text instead of the conversation.
                if role in ("system", "system-log", "assistant-manual"):
                    continue
                label = {"assistant": "AI", "user": "Caller", "tool": "Tool"}.get(
                    role, role or "Unknown")
                lines.append(f"{label}: {entry['content']}")
            transcript = "\n".join(lines)
        message = agent_summary or transcript or "Voice call (no transcript)"
        if call_id:
            message = f"[session {call_id}]\n" + message
        direction, other = _voice_call_sides(db, data, call_id)
        ours = _our_line_number()
        if direction == "outbound":
            sender, recipient = ours, other or "unknown"
        else:
            sender, recipient = other or "unknown", ours
        try:
            with db.cursor() as cur:
                cur.execute(
                    "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) "
                    "VALUES (%s, 'voice', %s, %s, %s);",
                    (direction or "inbound", sender, recipient, message),
                )
                # This report is the only end-of-call signal the app receives,
                # so a dialled call must not sit at "dialed" forever.
                if call_id:
                    cur.execute(
                        "UPDATE bot_calls SET status = 'completed' WHERE call_sid = %s "
                        "AND coalesce(status, '') IN ('dialed', 'in_progress');",
                        (str(call_id),),
                    )
            db.commit()
        except Exception as e:
            print(f"⚠️ VOICE-DEBUG log insert failed: {e}", flush=True)

    # The SWML agent cannot write to the suppression list itself, and its
    # "you can say stop" prompt is not an opt-out. If the caller's own turns
    # contain one, suppress the number now: the model ending this call is not
    # enough to keep the next campaign pass from dialling them again.
    if _transcript_says_stop(call_log) or _transcript_says_stop(data.get("raw_call_log")):
        _record_spoken_opt_out(db, data, call_id)
    return Response(content="", status_code=204)



# --- Instant ballpark quote -------------------------------------------------
INSTANT_PROJECT_TYPES = [
    "Full Rehab / Whole-Home Renovation", "Rental Make-Ready (cosmetic)",
    "Interior Refresh", "Kitchen", "Bathroom", "Roofing & Siding",
    "Drywall & Paint", "Deck & Fence",
]


@app.get("/instant-quote", response_class=HTMLResponse)
async def instant_quote_page(request: Request):
    return templates.TemplateResponse(request=request, name="instant_quote.html", context={
        "project_types": INSTANT_PROJECT_TYPES,
        "error": request.query_params.get("error"),
        "address": request.query_params.get("address", ""),
        "project_type": request.query_params.get("project_type", ""),
        "rental_intent": request.query_params.get("rental_intent", ""),
        "quote": None, "prop": None,
    })


@app.get("/api/property")
async def property_lookup(address: str = ""):
    prop = property_service.lookup_address(address)
    if not prop:
        return JSONResponse(content={"source": "manual"})
    return JSONResponse(content=prop)


@app.post("/instant-quote", response_class=HTMLResponse)
async def instant_quote_submit(
    request: Request,
    name: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    address: str = Form(""),
    project_type: str = Form(""),
    sqft: str = Form(""),
    rental_intent: str = Form(""),
    website: str = Form(""),  # honeypot — must be empty
    coupon_code: str = Form(""),
    discount_amount: str = Form(""),
    db=Depends(get_db),
):
    ctx = {
        "project_types": INSTANT_PROJECT_TYPES,
        "address": address, "project_type": project_type,
        "name": name, "phone": phone, "email": email, "sqft": sqft,
        "rental_intent": rental_intent,
        "error": None, "quote": None, "prop": None,
        "coupon_code": "", "discount_amount": 0,
    }

    def _err(msg, status=200):
        ctx["error"] = msg
        return templates.TemplateResponse(
            request=request, name="instant_quote.html", context=ctx,
            status_code=status,
        )

    # --- honeypot: bots fill hidden fields, humans don't ---------------
    if (website or "").strip():
        return _err("We hit a glitch saving your request — please try again or use the get-started form.", status=400)

    # --- field validation (name + (phone OR email) + address) ----------
    name = (name or "").strip()
    phone = (phone or "").strip()
    email = (email or "").strip()
    address = (address or "").strip()

    if not name:
        return _err("Please add your name so we know who to call back.")
    if not phone and not email:
        return _err("Please add your phone number or email — we need one way to reach you.")
    if not address:
        return _err("Please add the property address so we can look up the square footage.")

    # --- save lead FIRST, before computing any quote -------------------
    lead_id = None
    created = False
    cc = (coupon_code or "").strip().upper()
    iq_extra = {"rental_intent": rental_intent or None}
    da = 0.0
    try:
        da = float(discount_amount or 0)
    except (ValueError, TypeError):
        da = 0.0
    if cc:
        # Lightweight server-side check: coupon exists and is active
        try:
            with db.cursor() as cur:
                cur.execute(
                    "SELECT active, expires_at FROM coupons WHERE code = %s;",
                    (cc,),
                )
                crow = cur.fetchone()
                if crow and crow["active"]:
                    from datetime import datetime, timezone
                    expired = crow["expires_at"] and datetime.now(timezone.utc) > crow["expires_at"]
                    if not expired:
                        iq_extra["coupon_code"] = cc
                        if da > 0:
                            iq_extra["discount_amount"] = da
                        ctx["coupon_code"] = cc
                        ctx["discount_amount"] = da
        except Exception as e:
            print(f"⚠️ coupon check on instant-quote failed (non-fatal): {e}", flush=True)
    try:
        res = lead_intake.intake_lead(
            db, company="construction", source="instant_quote",
            status="new",
            name=name, phone=phone, email=email, address=address,
            project_type=project_type,
            description=f"Instant-quote request — ballpark pending.",
            extra=iq_extra,
        )
        lead_id, created = res["lead_id"], res["created"]
    except Exception as e:
        print(f"⚠️ instant quote lead save failed: {e}", flush=True)

    if not lead_id:
        # Lead not persisted — must NOT show any quote.
        return _err(
            "We hit a glitch saving your request — please try again or use the get-started form.",
            status=400,
        )

    # --- pipeline hook (best-effort, never blocks the quote) -----------
    try:
        lead_pipeline.on_lead_created(db, lead_id)
    except Exception as e:
        print(f"⚠️ [lead-notify] instant-quote on_lead_created failed for lead {lead_id}: {e}", flush=True)

    # --- now compute the estimate --------------------------------------
    prop = property_service.lookup_address(address)
    manual_sqft = 0.0
    try:
        manual_sqft = float(sqft or 0)
    except ValueError:
        manual_sqft = 0.0

    est = None
    if prop and prop.get("sqft"):
        est = estimating_service.estimate(project_type, prop, 0)
        ctx["prop"] = prop
    elif manual_sqft and manual_sqft > 0:
        est = estimating_service.estimate(project_type, None, manual_sqft)
    if est is None:
        # We have the lead saved but can't produce a number. Return the
        # lead_id so the user knows we got their info.
        ctx["lead_id"] = lead_id
        ctx["error"] = "We saved your info — but we couldn't auto-detect this property. Please enter your square footage to continue."
        return templates.TemplateResponse(request=request, name="instant_quote.html", context=ctx)

    # Update the lead description with the actual estimate data now that
    # we have it (we saved first with a placeholder description).
    try:
        from bizstack_leads import store as _lead_store
        _lead_store.update_lead_fields(db, lead_id, {
            "description": f"Instant ballpark {est['label']} on a {est['sqft']:,} sq ft property.",
        })
    except Exception as e:
        print(f"⚠️ instant quote lead description update failed (non-fatal): {e}", flush=True)

    # --- SQLite mirror (best-effort) -----------------------------------
    try:
        leads_db.insert_lead(
            name=name, phone=phone, email=email, address=address,
            project_type=project_type, goal=rental_intent or "",
            budget="", timeline="",
            message=f"Instant ballpark {est['label']} on a {est['sqft']:,} sq ft property.",
            source="instant_quote",
            ip=_client_ip(request), user_agent=(request.headers.get("user-agent") or ""),
        )
    except Exception as e:
        print(f"⚠️ [lead-notify] instant-quote SQLite mirror failed for lead {lead_id}: {e}", flush=True)

    # --- Owner quote alert: background, never blocks the quote page -----
    quote_range = (
        f"${est['low_cents'] / 100:,.0f}–${est['high_cents'] / 100:,.0f}"
        if est else ""
    )
    _notify_owner_quote_bg(
        lead_id=lead_id, name=name, phone=phone, email=email,
        service=project_type, address=address, source="instant_quote",
        quote_range=quote_range,
        message=f"Instant ballpark {est['label']} on a {est['sqft']:,} sq ft property.",
    )

    def _iq_tidy_done(task):
        try:
            exc = task.exception()
            if exc:
                print(f"⚠️ [lead-notify] instant-quote tidy enrichment failed for lead {lead_id}: {exc}", flush=True)
        except asyncio.CancelledError:
            pass
        except Exception as cb_err:
            print(f"⚠️ [lead-notify] instant-quote tidy callback error: {cb_err}", flush=True)

    try:
        tidy_task = asyncio.create_task(
            asyncio.to_thread(
                tidy_service.enrich_and_sync_tidy,
                lead_id=lead_id,
                name=name,
                phone=phone,
                email=email,
                address=address,
                project_type=project_type or "Instant Quote",
                goal="Instant Quote",
            )
        )
        tidy_task.add_done_callback(_iq_tidy_done)
    except Exception as e:
        print(f"⚠️ [lead-notify] instant-quote tidy task creation failed for lead {lead_id}: {e}", flush=True)

    # --- auto-reply + follow-up (new leads only) -----------------------
    if created:
        try:
            auto_reply.auto_reply_to_lead(
                db, "construction", name=name, phone=phone, email=email,
                service=project_type, address=address,
                message=f"Instant ballpark {est['label']} on a {est['sqft']:,} sq ft property.",
                source="instant_quote", sqft=est.get("sqft"), lead_id=lead_id,
            )
        except Exception as e:
            print(f"⚠️ [lead-notify] instant-quote auto-reply failed for lead {lead_id}: {e}", flush=True)

        try:
            _follow_up_new_lead(lead_id)
        except Exception as e:
            print(f"⚠️ [lead-notify] instant-quote follow-up failed for lead {lead_id}: {e}", flush=True)

    ctx.update({"quote": est, "lead_id": lead_id, "prop": prop})
    return templates.TemplateResponse(request=request, name="instant_quote.html", context=ctx)


PROJECT_TYPE_CHOICES = [
    "Kitchen remodel",
    "Bathroom remodel",
    "Whole-home renovation",
    "Additions",
    "Roofing",
    "Siding / windows",
    "Deck / porch",
    "Flooring",
    "Painting",
    "Foundation / structural",
    "Garage / ADU",
    "Other",
]


# --- Embeddable quote widget ------------------------------------------------
# A chrome-free version of the instant-quote form for an <iframe> on any site.
# Same intake and same guardrails as /instant-quote -- it still lands in `leads`,
# so auto_reply and the follow-up dial behave identically. Only the rendering
# differs, which is why it reuses that route's handlers rather than duplicating
# the estimate logic.
_EMBED_TYPES = [
    "Kitchen remodel", "Bathroom remodel", "Whole-home renovation", "Additions",
    "Roofing", "Siding / windows", "Deck / porch", "Flooring", "Painting",
    "Foundation / structural", "Garage / ADU", "Other",
]


@app.get("/embed/quote", response_class=HTMLResponse)
async def embed_quote_page(request: Request):
    return templates.TemplateResponse(request=request, name="embed_quote.html", context={
        "project_types": _EMBED_TYPES,
        "error": request.query_params.get("error"),
        "name": request.query_params.get("name", ""),
        "phone": request.query_params.get("phone", ""),
        "email": request.query_params.get("email", ""),
        "address": request.query_params.get("address", ""),
        "project_type": request.query_params.get("project_type", ""),
        "sqft": request.query_params.get("sqft", ""),
        "posted": False,
    })


@app.post("/embed/quote", response_class=HTMLResponse)
async def embed_quote_submit(
    request: Request,
    name: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    address: str = Form(""),
    project_type: str = Form(""),
    sqft: str = Form(""),
    company_website: str = Form(""),
    db=Depends(get_db),
):
    def back(error=None, code=200):
        return templates.TemplateResponse(
            request=request, name="embed_quote.html",
            context={
                "project_types": _EMBED_TYPES, "error": error, "name": name,
                "phone": phone, "email": email, "address": address,
                "project_type": project_type, "sqft": sqft, "posted": code == 200,
            },
            status_code=code,
        )

    email = (email or "").strip()
    if _is_form_bot(company_website, "embed_quote"):
        return back(None, 200)
    if not email:
        return back("Please add your email — we'll send your quote there.", 422)

    prop = property_service.lookup_address(address)
    manual_sqft = 0
    try:
        manual_sqft = int(re.sub(r"[^0-9]", "", sqft or "0") or 0)
    except ValueError:
        manual_sqft = 0

    try:
        est = estimating_service.auto_quote(project_type or "", manual_sqft or None)
    except Exception as e:
        print(f"⚠️ embed quote estimate failed: {e}", flush=True)
        est = estimating_service.auto_quote(project_type or "", None)

    try:
        lead_id = lead_intake.intake_lead(
            db, company="construction", source="embed_quote", name=name,
            phone=phone, email=email, address=address,
            description=f"Embed widget: {project_type}",
            project_type=project_type,
            extra={"budget": "", "timeline": "", "sqft": sqft},
        )["lead_id"]
    except Exception as e:
        print(f"⚠️ embed quote intake failed: {e}", flush=True)
        return back("We hit a glitch saving your request — please try again.", 500)
    try:
        await asyncio.to_thread(zoho_sync.after_intake, db, lead_id)
    except Exception as e:
        print(f"⚠️ [lead-notify] embed quote zoho_sync.after_intake failed for lead {lead_id}: {e}", flush=True)

    # Same owner alert as the full form, but in a background thread so the
    # embed response is never held up by a transport timeout.
    quote_range = (
        f"${est['low_cents'] / 100:,.0f}–${est['high_cents'] / 100:,.0f}"
        if est else ""
    )
    _notify_owner_quote_bg(
        lead_id=lead_id, name=name, phone=phone, email=email,
        service=project_type, address=address, source="embed_quote",
        quote_range=quote_range, message="Embed widget request",
    )
    try:
        auto_reply.auto_reply_to_lead(
            db, "construction", name=name, phone=phone, email=email,
            service=project_type, address=address, message="Embed widget request",
            source="embed_quote", sqft=est.get("sqft"), lead_id=lead_id,
        )
    except Exception as e:
        print(f"⚠️ embed quote auto-reply failed: {e}", flush=True)

    return back(None, 200)


@app.get("/embed/snippet", response_class=HTMLResponse)
async def embed_snippet(request: Request):
    """Returns a copy-pasteable iframe tag with this deployment's own domain."""
    return JSONResponse(content={
        "iframe": (
            '<iframe src="/embed/quote" title="Get a construction quote" '
            'style="width:100%;max-width:460px;height:620px;border:0;border-radius:12px" '
            'loading="lazy"></iframe>'
        ),
        "note": (
            "Relative URL renders on this deployment. For another domain use the "
            "absolute origin, e.g. https://construction.bizstackperks.com/embed/quote"
        ),
        "height_hint": "620px on desktop; bump to 720px if the iframe is narrower than 400px",
    })


# --- Public acquisition funnel (+ referral attribution) ----------------------
@app.get("/get-started", response_class=HTMLResponse)
async def get_started_page(request: Request):
    return templates.TemplateResponse(request=request, name="get_started.html", context={
        "project_types": PROJECT_TYPE_CHOICES,
        "ref": request.query_params.get("ref", ""),
    })


@app.post("/get-started", response_class=HTMLResponse)
async def get_started_submit(
    request: Request,
    full_name: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    project_type: str = Form(""),
    address: str = Form(""),
    budget: str = Form(""),
    timeline: str = Form(""),
    message: str = Form(""),
    goal: str = Form(""),
    ref: str = Form(""),
    company_website: str = Form(""),
    db=Depends(get_db),
):
    if _is_form_bot(company_website, "get-started"):
        return RedirectResponse(url="/get-started?sent=1", status_code=status.HTTP_303_SEE_OTHER)
    name = (full_name or "").strip()
    phone = (phone or "").strip()
    email = (email or "").strip()
    typed = dict(full_name=name, phone=phone, email=email, address=address, message=message)
    if not name or not phone:
        return _form_error_redirect("/get-started", "Please add your name and phone", **typed)
    if not email:
        return _form_error_redirect("/get-started", "Please add your email — we'll send your quote there", **typed)
    # Prepend the goal to the message so it shows in the lead detail and notifications.
    full_message = message
    if goal:
        full_message = f"Goal: {goal}. {message}".strip()

    ref_code = (ref or "").strip().lower()[:50]
    partner_id = None
    if ref_code:
        try:
            with db.cursor() as cur:
                cur.execute("SELECT id FROM partners WHERE referral_code = %s;", (ref_code,))
                prow = cur.fetchone()
                if prow:
                    partner_id = prow["id"]
                else:
                    cur.execute("SELECT id FROM referral_codes WHERE code = %s;", (ref_code,))
                    if not cur.fetchone():
                        ref_code = ""
        except Exception as e:
            print(f"⚠️ get-started ref lookup failed: {e}", flush=True)
            ref_code = ""

    try:
        res = lead_intake.intake_lead(
            db, company="construction", source="acquisition", name=name,
            phone=phone, email=(email or "").strip(), address=(address or "").strip(),
            description=(full_message or "").strip()[:2000], project_type=project_type,
            extra={
                "budget": (budget or "").strip(),
                "timeline": (timeline or "").strip(),
                "goal": (goal or "").strip(),
                "referral_code": ref_code or None,
                "partner_id": partner_id,
                "campaign": "get-started",
            },
        )
        lead_id = res["lead_id"]
    except Exception as e:
        print(f"⚠️ get-started lead save failed: {e}", flush=True)
        return _form_error_redirect("/get-started", "Something went wrong — please try again or call us directly", **typed)

    # --- SQLite mirror (best-effort) -----------------------------------
    try:
        leads_db.insert_lead(
            name=name, phone=phone, email=email, address=address,
            project_type=project_type, goal=goal, budget=budget,
            timeline=timeline, message=full_message, source="get-started",
            ip=_client_ip(request), user_agent=(request.headers.get("user-agent") or ""),
        )
    except Exception as e:
        print(f"⚠️ get-started SQLite mirror failed (non-fatal): {e}", flush=True)

    await asyncio.to_thread(zoho_sync.after_intake, db, lead_id)

    # --- Owner quote alert: background, never blocks the redirect -------
    quote_range = ""
    try:
        _qtext, _qest = auto_reply._auto_quote("construction", project_type, None)
        if _qest:
            quote_range = (
                f"${_qest['low_cents'] / 100:,.0f}–"
                f"${_qest['high_cents'] / 100:,.0f}"
            )
    except Exception:
        pass
    _notify_owner_quote_bg(
        lead_id=lead_id, name=name, phone=phone, email=email,
        service=project_type, address=address, source="acquisition",
        quote_range=quote_range, message=full_message,
    )

    try:
        auto_reply.auto_reply_to_lead(
            db, "construction", name=name, phone=phone, email=email,
            service=(project_type or ""), address=(address or ""),
            budget=(budget or ""), timeline=(timeline or ""),
            message=(message or ""), source="acquisition",
            lead_id=lead_id,
        )
    except Exception as e:
        print(f"⚠️ get-started auto-reply failed: {e}", flush=True)

    try:
        _follow_up_new_lead(lead_id)
    except Exception as e:
        print(f"⚠️ get-started follow-up failed: {e}", flush=True)

    return RedirectResponse(url="/get-started?sent=1", status_code=status.HTTP_303_SEE_OTHER)


# --- Admin: acquisition radar (LinkedIn + Reddit) ---------------------------
_radar_jobs = {}
_radar_jobs_lock = threading.Lock()


def _radar_status(source: str) -> dict:
    with _radar_jobs_lock:
        return dict(_radar_jobs.get(source, {}))


def _run_radar_scan(source: str, scan_fn):
    with _radar_jobs_lock:
        if _radar_jobs.get(source, {}).get("running"):
            return False
        _radar_jobs[source] = {"running": True, "started_at": datetime.utcnow(), "created": 0, "seen": 0, "errors": ""}
    threading.Thread(target=_radar_worker, args=(source, scan_fn), daemon=True).start()
    return True


def _radar_worker(source: str, scan_fn):
    created = 0
    seen = 0
    errors = []
    try:
        result = scan_fn()
        with psycopg.connect(db_url, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                for m in result.get("matches", []):
                    cur.execute("SELECT 1 FROM lead_posts WHERE post_id = %s;", (m["post_id"],))
                    if cur.fetchone():
                        seen += 1
                        continue
                    meta = json.dumps({"title": m["title"], "subreddit": m["subreddit"]})
                    cur.execute(
                        "INSERT INTO leads (name, email, listing_url, status, source, funding_needed, funding_use, referral_code, campaign, analysis_json, company) "
                        "VALUES (%s, %s, %s, 'new', %s, %s, %s, %s, 'construction-radar', %s, 'construction') RETURNING id;",
                        (
                            f"{source.title()} · {m['author']}",
                            f"con-{source}-{m['post_id']}@lead.local",
                            m["permalink"],
                            source,
                            m["funding"],
                            (m.get("funding_use") or "")[:500],
                            m["post_id"],
                            meta,
                        ),
                    )
                    lead_id = cur.fetchone()["id"]
                    cur.execute(
                        "INSERT INTO lead_posts (post_id, subreddit, created_utc, lead_id) VALUES (%s, %s, %s, %s) "
                        "ON CONFLICT (post_id) DO NOTHING;",
                        (m["post_id"], m["subreddit"], m["created_utc"], lead_id),
                    )
                    created += 1
                conn.commit()
        errors = list(result.get("errors", []))
    except Exception as exc:
        errors.append(f"scan failed: {exc}"[:280])
    print(f"[con-radar {source}] created={created} seen={seen} errors={errors}", flush=True)
    with _radar_jobs_lock:
        _radar_jobs[source] = {
            "running": False,
            "created": created,
            "seen": seen,
            "errors": "; ".join(errors)[:300],
        }


# --- Public lead sources (bid/RFP boards) -----------------------------------
_lead_source_status = {
    "running": False, "last_run": None, "found": 0, "created": 0, "pushed": 0, "errors": "",
}
_lead_source_lock = threading.Lock()


def _ingest_public_source_leads(matches):
    """Dedupe by (source, external_id), insert new leads, return created rows."""
    created = []
    seen = 0
    with psycopg.connect(db_url, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            for m in matches:
                src = m.get("source") or "public"
                ext = str(m.get("external_id") or "")
                if not ext:
                    continue
                cur.execute(
                    "SELECT 1 FROM lead_source_seen WHERE source = %s AND external_id = %s;",
                    (src, ext),
                )
                if cur.fetchone():
                    seen += 1
                    continue
                contact_name = (m.get("contact_name") or "").strip()
                name = (m.get("title") or "Government bid").strip()
                if contact_name:
                    name = f"{name} · {contact_name}"
                cur.execute(
                    "INSERT INTO leads (name, phone, email, project_type, address, description, source, status, company, listing_url, campaign) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, 'new', 'construction', %s, 'lead-source-scan') RETURNING id;",
                    (
                        name[:250], m.get("phone") or "", (m.get("email") or "").strip(),
                        (m.get("service") or "")[:120], (m.get("address") or "")[:250],
                        (m.get("description") or "")[:2000], src, (m.get("url") or "")[:512],
                    ),
                )
                lead_id = cur.fetchone()["id"]
                cur.execute(
                    "INSERT INTO lead_source_seen (source, external_id, lead_id) VALUES (%s, %s, %s) "
                    "ON CONFLICT (source, external_id) DO NOTHING;",
                    (src, ext, lead_id),
                )
                created.append({
                    "lead_id": lead_id, "name": name, "phone": m.get("phone") or "",
                    "email": (m.get("email") or "").strip(), "service": m.get("service") or "",
                    "address": m.get("address") or "", "source": src, "title": m.get("title") or "",
                    "contact_name": contact_name, "url": m.get("url") or "",
                })
        conn.commit()
    return created, seen


def run_lead_source_scan():
    with _lead_source_lock:
        if _lead_source_status.get("running"):
            return {"status": "already_running"}
        _lead_source_status.update({"running": True, "errors": ""})
    started = datetime.utcnow()
    found = created = pushed = 0
    errors = ""
    try:
        result = lead_sources.scan(preset="construction")
        matches = result.get("matches", [])
        found = len(matches)
        rows, _seen = _ingest_public_source_leads(matches)
        created = len(rows)
        auto_contact = (os.getenv("LEAD_SOURCE_AUTO_CONTACT", "") or "").strip().lower() in ("1", "true", "yes", "on")
        auto_email = (os.getenv("LEAD_SOURCE_AUTO_EMAIL", "") or "").strip().lower() in ("1", "true", "yes", "on")
        try:
            inquiry_cap = max(0, int(os.getenv("LEAD_INQUIRY_MAX_PER_RUN", "15") or 15))
        except (TypeError, ValueError):
            inquiry_cap = 15
        try:
            inquiry_delay = max(0.0, float(os.getenv("LEAD_INQUIRY_DELAY", "1.5") or 1.5))
        except (TypeError, ValueError):
            inquiry_delay = 1.5
        inquiries = 0
        push_db = psycopg.connect(db_url, row_factory=dict_row)
        push_db.autocommit = True
        try:
            # Machine-sourced leads go straight to outreach below; the owner is
            # not emailed one message per scraped row. The results are on the
            # Today screen, and a lead that answers is what deserves attention.
            for r in rows:
                if auto_email and r.get("email") and inquiries < inquiry_cap:
                    try:
                        if auto_reply.send_bid_inquiry(
                            push_db, "construction", title=r["title"], contact_name=r.get("contact_name", ""),
                            email=r["email"], service=r["service"], address=r["address"],
                            url=r.get("url", ""), lead_id=r["lead_id"],
                        ):
                            pushed += 1
                            inquiries += 1
                            if inquiry_delay > 0:
                                time.sleep(inquiry_delay)
                    except Exception as exc:
                        print(f"[lead-source] bid inquiry failed for {r['lead_id']}: {exc}", flush=True)
                if not auto_contact:
                    continue
                try:
                    auto_reply.auto_reply_to_lead(
                        push_db, "construction", name=r["name"], phone=r["phone"],
                        email=r["email"], service=r["service"], address=r["address"],
                        message=r["title"], source=r["source"], lead_id=r["lead_id"],
                    )
                except Exception as exc:
                    print(f"[lead-source] auto-reply failed for {r['lead_id']}: {exc}", flush=True)
                try:
                    _follow_up_new_lead(r["lead_id"])
                except Exception as exc:
                    print(f"[lead-source] follow-up failed for {r['lead_id']}: {exc}", flush=True)
            # The "copy each draft into your email and send" digest is gone: it
            # made the owner the relay for mail the bot had already written.
            # send_bid_inquiry / auto_reply_to_lead above deliver it directly,
            # inside auto_reply's caps and contact policy.
            if rows:
                print(f"[lead-source] {len(rows)} lead(s) processed, {pushed} inquiries sent", flush=True)
        finally:
            try:
                push_db.close()
            except Exception:
                pass
        errors = "; ".join(result.get("errors", []))[:300]
    except Exception as exc:
        errors = str(exc)[:300]
        print(f"[lead-source] scan failed: {exc}", flush=True)
    with _lead_source_lock:
        _lead_source_status.update({
            "running": False, "last_run": started.isoformat(), "found": found,
            "created": created, "pushed": pushed, "errors": errors,
        })
    print(f"[lead-source] found={found} created={created} pushed={pushed} {errors or 'ok'}", flush=True)
    return {"status": "ok", "found": found, "created": created, "pushed": pushed, "errors": errors}


def pipeline_digest():
    """Env-gated boot report (LEAD_PIPELINE_DIGEST=1): one JSON print of the
    whole shared lead pipeline across companies."""
    try:
        vis = source_visibility_clause()
        vis_params = tuple(source_visibility_params())
        with psycopg.connect(db_url, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT source, company, status, COUNT(*) AS c FROM leads WHERE 1=1"
                    + vis + " GROUP BY 1, 2, 3 ORDER BY 1, 2, 3;",
                    vis_params,
                )
                by_source = cur.fetchall()
                cur.execute(
                    "SELECT COUNT(*) FILTER (WHERE source IN ('website','referral') AND email IS NOT NULL "
                    "  AND email <> '' AND email NOT LIKE '%@lead.local') AS website_real_email, "
                    "COUNT(*) FILTER (WHERE source IN ('website','referral')) AS website_total, "
                    "COUNT(*) FILTER (WHERE source IN ('website','referral') AND status = 'analyzed') AS website_analyzed, "
                    "COUNT(*) FILTER (WHERE source IN ('website','referral') AND status IN ('quoted','deposit','in_progress')) AS website_active, "
                    "COUNT(*) FILTER (WHERE source IN ('website','referral') AND last_reply_at IS NOT NULL) AS website_replied "
                    "FROM leads;"
                )
                website = cur.fetchone()
                cur.execute(
                    "SELECT COUNT(*) AS scan_pending FROM leads WHERE campaign = 'lead-source-scan' AND status = 'new' "
                    "AND email IS NOT NULL AND email <> '' AND email NOT LIKE '%@lead.local' "
                    "AND NOT EXISTS (SELECT 1 FROM comms_logs cl WHERE cl.channel = 'email' AND cl.direction = 'outbound' "
                    "  AND LOWER(cl.recipient) = LOWER(leads.email));"
                )
                scan_pending = cur.fetchone()["scan_pending"]
                cur.execute(
                    "SELECT COUNT(*) AS overdue FROM leads WHERE email IS NOT NULL AND email <> '' "
                    "AND email NOT LIKE '%@lead.local' AND last_reply_at IS NULL "
                    "AND source IN ('website','referral') "
                    "AND EXISTS (SELECT 1 FROM comms_logs cl WHERE cl.channel = 'email' AND cl.direction = 'outbound' "
                    "  AND LOWER(cl.recipient) = LOWER(leads.email)) "
                    "AND NOT EXISTS (SELECT 1 FROM leads l2 WHERE l2.id = leads.id AND status IN ('quoted','deposit','in_progress','completed','lost'));"
                )
                overdue = cur.fetchone()["overdue"]
                cur.execute(
                    "SELECT COUNT(*) FILTER (WHERE email LIKE '%@lead.local') AS masked, "
                    "COUNT(*) FILTER (WHERE source = 'reddit') AS reddit, "
                    "COUNT(*) FILTER (WHERE source = 'permit_finder') AS permits "
                    "FROM leads;"
                )
                masked = cur.fetchone()
                cur.execute(
                    "SELECT COUNT(*) AS callable FROM leads WHERE source IN ('website','referral') "
                    "AND status IN ('new','analyzed','contacted') "
                    "AND length(regexp_replace(COALESCE(phone,''), '[^0-9]', '', 'g')) >= 10;"
                )
                callable = cur.fetchone()["callable"]
                cur.execute(
                    "SELECT id, name, status, project_type, company FROM leads "
                    "WHERE status IN ('quoted','deposit','in_progress') ORDER BY created_at DESC;"
                )
                active_jobs = cur.fetchall()
        return {
            "by_source": by_source,
            "website": website,
            "scan_pending": scan_pending,
            "website_overdue_no_reply": overdue,
            "masked_reddit_permits": masked,
            "website_callable": callable,
            "active_jobs": active_jobs,
        }
    except Exception as exc:
        return {"error": str(exc)[:400]}


def _gmail_inbound_loop():
    """Collect lead replies from the connected Google mailbox via the Gmail API."""
    interval = max(120, int(os.getenv("GMAIL_INBOUND_INTERVAL_SECONDS", "900") or 900))
    while True:
        try:
            with psycopg.connect(db_url, row_factory=dict_row) as conn:
                res = inbound_email.poll_gmail_inbox(
                    conn, "construction", "construction",
                    os.getenv("SMTP_FROM", "") or "hello@bizstackperks.com",
                )
            if res.get("error"):
                print(f"[gmail-inbound] {res['error']}", flush=True)
            elif res.get("inserted"):
                print(f"[gmail-inbound] {res}", flush=True)
        except Exception as exc:
            print(f"[gmail-inbound] poll failed: {exc}", flush=True)
        time.sleep(interval)


def _zoho_imap_loop():
    """Read homeowner replies out of the Zoho mailbox.

    MX for the domain points at Zoho, so replies land there. The Gmail poller
    reads a different mailbox and therefore cannot see them. IMAP on 993 is
    reachable from this container and the mailbox password authenticates; the
    only prerequisite is the IMAP Access toggle in Zoho Mail settings, so when
    login answers "enable IMAP" this backs off for an hour instead of looping.
    """
    interval = max(300, int(os.getenv("ZOHO_IMAP_INTERVAL_SECONDS", "900") or 900))
    backoff = interval
    while True:
        try:
            import zoho_imap
            import zoho_mail
            # The Mail REST API needs no IMAP toggle and uses the scope the
            # connection already carries; IMAP stays as the fallback.
            if zoho_mail.available() and zoho_mail.inbox_status().get("ok"):
                backoff = interval
                with psycopg.connect(db_url, row_factory=dict_row) as conn:
                    res = zoho_mail.poll_inbox(
                        conn, "construction",
                        os.getenv("SMTP_FROM", "") or "hello@bizstackperks.com")
                if res.get("error"):
                    print(f"[zoho-mail] {res['error']}", flush=True)
                elif res.get("inserted"):
                    print(f"[zoho-mail] {res}", flush=True)
                time.sleep(backoff)
                continue
            st = zoho_imap.status(force=True)
            if st.get("ok"):
                backoff = interval
                with psycopg.connect(db_url, row_factory=dict_row) as conn:
                    res = zoho_imap.poll_zoho_inbox(
                        conn, "construction",
                        os.getenv("SMTP_FROM", "") or "hello@bizstackperks.com")
                if res.get("error"):
                    print(f"[zoho-imap] {res['error']}", flush=True)
                elif res.get("inserted"):
                    print(f"[zoho-imap] {res}", flush=True)
            else:
                backoff = max(3600, interval)
                print(f"[zoho-imap] mailbox not readable yet: {st.get('reason')}", flush=True)
        except Exception as exc:
            backoff = max(3600, interval)
            print(f"[zoho-imap] poll failed: {type(exc).__name__}: {exc}", flush=True)
        time.sleep(backoff)


def _zoho_mail_loop():
    """Collect lead replies and bid solicitations from the Zoho mailbox via
    the Mail REST API (HTTPS -- no IMAP toggle needed).

    MX for the domain points at Zoho, so replies and solicitations land there.
    This is the sole inbound mail path: Gmail polling is off. Each poll hands
    new messages to inbound_email._ingest, which parses solicitation emails
    onto the bid board and lead replies onto the lead pipeline.
    """
    interval = max(120, int(os.getenv("ZOHO_MAIL_INTERVAL_SECONDS", "900") or 900))
    while True:
        try:
            import zoho_mail
            if zoho_mail.available():
                with psycopg.connect(db_url, row_factory=dict_row) as conn:
                    res = zoho_mail.poll_inbox(
                        conn, "construction",
                        os.getenv("SMTP_FROM", "") or "hello@bizstackperks.com")
                if res.get("error"):
                    print(f"[zoho-mail] {res['error']}", flush=True)
                elif res.get("inserted"):
                    print(f"[zoho-mail] {res}", flush=True)
            time.sleep(interval)
        except Exception as exc:
            print(f"[zoho-mail] poll failed: {type(exc).__name__}: {exc}", flush=True)
            time.sleep(max(3600, interval))


def _call_list_loop():
    """Once a day, at CALL_LIST_HOUR, build tomorrow's list and text the link.

    Sleeping until the hour rather than every N minutes keeps it to one text a
    day per person: a loop that re-runs on restart would otherwise text Ryan
    again every deploy. `assign` is idempotent, so a restart inside the window
    tops the list up instead of duplicating it.
    """
    try:
        hour = max(0, min(int(os.getenv("CALL_LIST_HOUR", "16") or 16), 23))
    except (TypeError, ValueError):
        hour = 16
    db_url = (os.getenv("DATABASE_URL") or "").strip()
    while True:
        try:
            now = datetime.now()
            target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            time.sleep(max(60, (target - now).total_seconds()))
            if not db_url:
                continue
            with psycopg.connect(db_url, row_factory=dict_row) as conn:
                res = call_list.auto_plan(conn, "construction")
            print(f"[call-list] {res}", flush=True)
        except Exception as exc:
            print(f"[call-list] plan failed: {type(exc).__name__}: {exc}", flush=True)
            time.sleep(1800)


def _start_lead_source_scheduler():
    try:
        interval_h = max(0.5, float(os.getenv("LEAD_SCAN_INTERVAL_HOURS", "6") or 6))
    except (TypeError, ValueError):
        interval_h = 6

    # Tomorrow's call list, built and texted at a fixed hour. Off unless
    # CALL_LIST_CREW_IDS names someone, because an unrequested daily text is
    # worse than no text. This is the last manual step in the pipeline: the bot
    # writes, answers and books, and a person still has to ring people.
    if call_list.crew_ids_from_env():
        try:
            threading.Thread(target=_call_list_loop, daemon=True).start()
            print(f"[call-list] loop started for crew {call_list.crew_ids_from_env()}", flush=True)
        except Exception as exc:
            print(f"[call-list] could not start: {exc}", flush=True)

    # Outbound AI calling: the bot rings leads, it is not only a crew task.
    # Off unless OUTBOUND_CAMPAIGN_ENABLED and OUTBOUND_CAMPAIGN_SCHEDULED are
    # both set; every call is DNC/suppression and touch-policy gated, inside
    # calling hours, under a daily cap, and dialled once per lead.
    try:
        import outbound_campaign
        outbound_campaign.start_scheduler()
    except Exception as exc:
        print(f"📞[campaign] could not start: {exc}", flush=True)

    # Zoho mailbox first: that is where replies actually arrive (MX -> Zoho).
    # The Mail REST API path needs no IMAP toggle and no IMAP credentials --
    # just the Zoho OAuth connection that already carries mail scopes. This is
    # the sole inbound mail path: Gmail polling is off.
    try:
        import zoho_imap
        if zoho_imap.enabled():
            threading.Thread(target=_zoho_imap_loop, daemon=True).start()
            print("[zoho-imap] loop started", flush=True)
        else:
            print("[zoho-imap] off (no mailbox credentials, or ZOHO_IMAP_INBOUND=off)", flush=True)
    except Exception as exc:
        print(f"[zoho-imap] could not start: {exc}", flush=True)

    try:
        import zoho_mail
        if zoho_mail.available():
            threading.Thread(target=_zoho_mail_loop, daemon=True).start()
            print("[zoho-mail] loop started (REST API)", flush=True)
        else:
            print("[zoho-mail] off (Zoho Mail connection not available)", flush=True)
    except Exception as exc:
        print(f"[zoho-mail] could not start: {exc}", flush=True)

    # Gmail polling stays off by design: mail is on Zoho, not Gmail. The
    # production env still had GMAIL_INBOUND=1 with no Google token, so the
    # loop woke every 15 minutes and logged "No valid access token" forever.
    # Require an actual stored token before starting it.
    gmail_inbound = (os.getenv("GMAIL_INBOUND", "") or "").strip().lower() in ("1", "true", "yes", "on")
    gmail_owner = (os.getenv("GMAIL_OWNER") or "").strip()
    gmail_ready = False
    if gmail_inbound and gmail_owner:
        try:
            import google_oauth
            tokens = google_oauth.get_google_tokens("construction", gmail_owner)
            gmail_ready = bool(tokens and tokens.get("access_token"))
        except Exception as exc:
            print(f"[gmail-inbound] token check failed: {exc}", flush=True)
    if gmail_inbound and gmail_ready:
        threading.Thread(target=_gmail_inbound_loop, daemon=True).start()
        print("[gmail-inbound] loop started", flush=True)
    elif gmail_inbound:
        print("[gmail-inbound] off: no Google token; Zoho polling is the live path", flush=True)

    def _runner():
        print(f"[lead-source] scheduler started (every {interval_h:g}h)", flush=True)
        try:
            time.sleep(float(os.getenv("LEAD_SCAN_START_DELAY", "45") or 45))
        except (TypeError, ValueError):
            time.sleep(45)
        debug_active = (os.getenv("LEAD_DEBUG_ACTIVE", "") or "").strip().lower() in ("1", "true", "yes", "on")
        if debug_active:
            try:
                with psycopg.connect(db_url, row_factory=dict_row) as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT id, name, phone, email, project_type, status, deposit_status "
                            "FROM leads WHERE status IN ('quoted','deposit','in_progress') "
                            "AND company = 'construction' ORDER BY created_at DESC;"
                        )
                        print(f"[debug-active] rows={cur.fetchall()}", flush=True)
            except Exception as exc:
                print(f"[debug-active] failed: {exc}", flush=True)
        digest_on = (os.getenv("LEAD_PIPELINE_DIGEST", "") or "").strip().lower() in ("1", "true", "yes", "on")
        if digest_on:
            try:
                print(f"[pipeline-digest] {pipeline_digest()}", flush=True)
            except Exception as exc:
                print(f"[pipeline-digest] failed: {exc}", flush=True)
        fire_mode = (os.getenv("LEAD_FIRE_PENDING", "") or "").strip().lower()
        if fire_mode:
            try:
                fire_max = max(0, int(os.getenv("LEAD_FIRE_MAX", "0") or 0))
            except (TypeError, ValueError):
                fire_max = 0
            try:
                result = auto_reply.fire_pending_bid_inquiries(
                    "construction", dry_run=(fire_mode in ("dry", "dryrun", "count")), max_emails=fire_max,
                )
                print(f"[bulk-fire construction] result={result}", flush=True)
            except Exception as exc:
                print(f"[bulk-fire construction] failed: {exc}", flush=True)
        while True:
            try:
                run_lead_source_scan()
            except Exception as exc:
                print(f"[lead-source] loop error: {exc}", flush=True)
            time.sleep(interval_h * 3600)

    threading.Thread(target=_runner, daemon=True).start()


@app.post("/api/email/inbound")
async def email_inbound_webhook(request: Request):
    secret = (os.getenv("INBOUND_EMAIL_SECRET", "") or "").strip()
    if secret:
        # Accept the shared secret however the provider carries it. Resend signs
        # with Svix and sends `svix-signature`; the old check only looked at a
        # `?secret=` query param, so every genuine delivery 401'd and inbound
        # email was never ingested.
        candidates = [
            request.query_params.get("secret"),
            request.headers.get("X-Webhook-Secret"),
            request.headers.get("X-Resend-Secret"),
            request.headers.get("X-Resend-Signature"),
            (request.headers.get("svix-signature") or "").split(" ")[0] or None,
        ]
        if not any(g and hmac.compare_digest(g.strip(), secret) for g in candidates):
            return JSONResponse(content={"ok": False, "error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
        result = inbound_email.handle_webhook_payload(
            body, "construction", os.getenv("SMTP_FROM", "") or "hello@bizstackperks.com"
        )
        print(f"[email-inbound] webhook ingested: {result}", flush=True)
        return JSONResponse(content={"ok": True, **result})
    except Exception as exc:
        print(f"[email-inbound] webhook error: {exc}", flush=True)
        return JSONResponse(content={"ok": False, "error": str(exc)[:300]}, status_code=500)


@app.post("/lead-sources/scan")
async def lead_sources_scan(request: Request):
    require_admin(request)
    return JSONResponse(content=run_lead_source_scan())


@app.get("/lead-sources/status")
async def lead_sources_status(request: Request):
    require_admin(request)
    with _lead_source_lock:
        return JSONResponse(content=dict(_lead_source_status))


@app.post("/acquisition/scan/public")
async def acquisition_scan_public(request: Request):
    is_authed, _ = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    if not _lead_source_status.get("running"):
        threading.Thread(target=run_lead_source_scan, daemon=True).start()
        return RedirectResponse(url="/acquisition?scan_started=Public+bid+boards", status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url="/acquisition?scan_running=public", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/acquisition", response_class=HTMLResponse)
async def acquisition_page(request: Request, db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    with db.cursor() as cur:
        cur.execute(
            "SELECT * FROM leads WHERE company = 'construction' AND source IN ('reddit', 'linkedin') "
            "ORDER BY created_at DESC LIMIT 200;"
        )
        rows = cur.fetchall()
        cur.execute(
            "SELECT COUNT(*) AS total, "
            "COUNT(*) FILTER (WHERE created_at >= date_trunc('month', now())) AS this_month, "
            "COUNT(*) FILTER (WHERE partner_id IS NOT NULL) AS referred, "
            "COUNT(*) FILTER (WHERE status = 'new') AS needs_attention "
            "FROM leads WHERE company = 'construction' AND source = 'acquisition';"
        )
        funnel_stats = cur.fetchone()
        cur.execute(
            "SELECT COUNT(*) AS total, "
            "COUNT(*) FILTER (WHERE status = 'new') AS needs_attention "
            "FROM leads WHERE company = 'construction' AND source IN ('reddit', 'linkedin');"
        )
        radar_stats = cur.fetchone()

    leads = []
    for l in rows:
        meta = {}
        try:
            meta = json.loads(l.get("analysis_json") or "{}")
        except (TypeError, ValueError):
            pass
        source = l.get("source") or "reddit"
        author = (l.get("name") or "").split("·", 1)[-1].strip() or f"{source} user"
        mins = None
        try:
            mins = int((datetime.utcnow() - l["created_at"]).total_seconds() // 60)
        except Exception:
            pass
        leads.append({
            "id": l["id"],
            "author": author,
            "subreddit": meta.get("subreddit", ""),
            "title": meta.get("title", ""),
            "permalink": l.get("listing_url", ""),
            "funding": bool(l.get("funding_needed")),
            "minutes_ago": mins,
            "status": l.get("status", "new"),
            "source": source,
            "draft": construction_radar.outreach_draft({
                "author": author,
                "subreddit": meta.get("subreddit", ""),
                "title": meta.get("title", ""),
                "funding": bool(l.get("funding_needed")),
            }),
        })

    return templates.TemplateResponse(request=request, name="acquisition.html", context={
        "user": {"email": user_email},
        "leads": leads,
        "funnel_stats": funnel_stats,
        "radar_stats": radar_stats,
        "scanned": request.query_params.get("scanned"),
        "errors": request.query_params.get("errors", ""),
        "scan_started": request.query_params.get("scan_started"),
        "scan_running": request.query_params.get("scan_running"),
        "radar_status": {
            "reddit": _radar_status("reddit"),
            "linkedin": _radar_status("linkedin"),
        },
        "lead_source_status": dict(_lead_source_status),
    })


@app.post("/acquisition/scan/reddit")
async def acquisition_scan_reddit(request: Request):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    if not _run_radar_scan("reddit", construction_radar.scan_reddit):
        return RedirectResponse(url="/acquisition?scan_running=reddit", status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url="/acquisition?scan_started=reddit", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/acquisition/scan/linkedin")
async def acquisition_scan_linkedin(request: Request):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    if not _run_radar_scan("linkedin", construction_radar.scan_linkedin):
        return RedirectResponse(url="/acquisition?scan_running=linkedin", status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url="/acquisition?scan_started=linkedin", status_code=status.HTTP_303_SEE_OTHER)


# --- Public web chat (same AI agent as the phones) --------------------------
WEBCHAT_COOKIE = "bsc_webchat"
WEBCHAT_COOKIE_MAX_AGE = 60 * 60 * 24 * 31  # 31 days, cookie only


def _webchat_session(request: Request) -> tuple:
    """Return (session_key, is_new) for this visitor.

    The key is a conversation bucket, not an auth token -- it grants access to
    nothing but that visitor's own transcript. 192 bits of randomness, so one
    visitor cannot guess another's.
    """
    existing = request.cookies.get(WEBCHAT_COOKIE)
    if existing and len(existing) >= 32:
        return existing, False
    return secrets.token_urlsafe(24), True


def _with_webchat_cookie(response: Response, session_key: str) -> Response:
    response.set_cookie(
        WEBCHAT_COOKIE, session_key, max_age=WEBCHAT_COOKIE_MAX_AGE,
        httponly=True, samesite="lax", path="/",
    )
    return response


@app.post("/api/chat")
async def web_chat(
    request: Request,
    response: Response,
    message: str = Form(...),
    db=Depends(get_db),
):
    session_key, _ = _webchat_session(request)
    history = copilot_memory.load_history(db, "webchat", session_key)
    agent = BusinessAIAgent(
        knowledge_path="construction_knowledge.md",
        tool_handlers=build_tool_handlers(db, stripe_svc),
        subset="guest",
    )
    # The model round-trip is synchronous (several seconds, more with tools).
    # Run it off the event loop or every other visitor's page load waits
    # behind this one chat reply.
    reply = await asyncio.to_thread(agent.process_conversation, history, message)
    copilot_memory.append_turn(db, "webchat", session_key, "user", message)
    copilot_memory.append_turn(db, "webchat", session_key, "assistant", reply)
    # Visitor transcripts carry home addresses and phone numbers; enforce the
    # retention window on the write path so it holds without a restart.
    copilot_memory.purge_expired(db)
    return _with_webchat_cookie(
        JSONResponse(content={"reply": reply}), session_key
    )


@app.get("/api/chat/history")
async def web_chat_history(request: Request, response: Response, db=Depends(get_db)):
    session_key, _ = _webchat_session(request)
    return _with_webchat_cookie(
        JSONResponse(content={
            "messages": copilot_memory.load_history(db, "webchat", session_key, limit=200)
        }),
        session_key,
    )


@app.post("/api/chat/reset")
async def web_chat_reset(request: Request, response: Response, db=Depends(get_db)):
    session_key, _ = _webchat_session(request)
    return _with_webchat_cookie(
        JSONResponse(content={
            "ok": True,
            "cleared": copilot_memory.clear_history(db, "webchat", session_key),
        }),
        session_key,
    )


# --- Permit radar (Shovels.ai) ---------------------------------------------
_permit_status_data = {}
_permit_status_lock = threading.Lock()
_permit_backfilled = False


def _permit_status() -> dict:
    with _permit_status_lock:
        return dict(_permit_status_data)


def ingest_permits(conn, permits):
    """Upsert permits into job_leads and auto-create 'permit finder' leads for
    homeowner-driven jobs. Returns (added_jobs, added_leads)."""
    added = 0
    created_leads = []
    skipped_old = 0
    with conn.cursor() as cur:
        for p in permits:
            # The city feed keeps publishing permits long after the work is
            # done. Refusing them at ingest is what stops an old record walking
            # back onto the board on the next scan.
            if not permit_stats.is_recent(p.get("issue_date")):
                skipped_old += 1
                continue
            cur.execute(
                "SELECT id FROM job_leads WHERE permit_number = %s AND address = %s;",
                (p["permit_number"], p["property_address"]),
            )
            if cur.fetchone():
                continue
            try:
                est_val = float(p.get("estimated_value") or 0)
            except (TypeError, ValueError):
                est_val = 0
            cur.execute(
                "INSERT INTO job_leads (permit_number, address, city, state, work_type, job_description, "
                "contractor_name, issue_date, estimated_value, source, is_demo, property_type, postal_code, use_class) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'permits',%s,%s,%s,%s) RETURNING id;",
                (p["permit_number"], p["property_address"], p["city"], p["state"], p["work_type"],
                 p["job_description"], p["contractor_name"], p["issue_date"], est_val,
                 p.get("_demo", False), (p.get("property_type") or "")[:120],
                 (p.get("postal_code") or "")[:10],
                 permit_service.classify_use(p["work_type"], p["job_description"], p.get("property_type"))),
            )
            cur.fetchone()
            added += 1
            if p.get("_demo") or not permit_service.wants_lead(p):
                continue
            # One door, one lead. The same house routinely pulls several
            # permits (a remodel plus electrical plus plumbing), and each one
            # used to become its own lead with a different placeholder email,
            # so dedupe never matched. 1,286 permit leads covered 1,036 doors;
            # the work queue showed the same address three times and the
            # mailing list paid for the same letter twice.
            addr_norm = re.sub(r"[^a-z0-9 ]", "", (p.get("property_address") or "").lower()).strip()
            if addr_norm:
                cur.execute(
                    "SELECT id FROM leads WHERE company = 'construction' "
                    "AND source = 'permit_finder' "
                    "AND regexp_replace(lower(COALESCE(address, '')), '[^a-z0-9 ]', '', 'g') = %s "
                    "LIMIT 1;",
                    (addr_norm,),
                )
                if cur.fetchone():
                    continue
            raw = p["permit_number"] or p.get("_id") or p["property_address"]
            digest = hashlib.sha256(raw.encode()).hexdigest()
            listing = f"https://api.shovels.ai/v2/permits?id={urllib.parse.quote(p.get('_id') or '')}" if p.get("_id") else (p["permit_number"] or "")
            meta = json.dumps({
                "address": p["property_address"], "city": p["city"], "permit_number": p["permit_number"],
                "permit_id": p.get("_id", ""), "work_type": p["work_type"],
                "contractor_name": p["contractor_name"], "value": est_val, "source": "permits",
            })
            res = lead_intake.intake_lead(
                conn, company="construction", source="permit_finder",
                name=f"Permit · {p['property_address'] or p['city'] or 'Hampton Roads'}",
                # leads.phone is NOT NULL, but no permit source publishes a
                # homeowner phone number. These leads are address-based and
                # worked as canvass/direct-mail targets, not call targets.
                phone=p.get("phone") or "",
                # Placeholder mailbox, not a reachable address: is_reachable()
                # treats @lead.local as "no contact yet", so these fold into the
                # "needs contact info" bucket of the one work queue.
                email=f"con-permit-{digest[:15]}@lead.local",
                # Was NULL on all 367 rows before: the address was written only
                # into analysis_json, so mail_letters.py (which reads the
                # address column) could never see these leads. 337 doors
                # were invisible to the mail pool for this reason alone.
                address=(p["property_address"] or "").strip(),
                source_ref=f"{p['permit_number']}:{p['property_address']}",
                extra={
                    "listing_url": listing,
                    "referral_code": p["permit_number"],
                    "campaign": "permit-radar",
                    "analysis_json": meta,
                    # The permit's declared job value is the only real dollar
                    # figure attached to a permit lead. Carrying it on the lead
                    # is what lets the pipeline show a value instead of "$0"
                    # for the entire permit supply.
                    **({"estimate_low_cents": int(est_val * 100),
                        "estimate_high_cents": int(est_val * 100)} if est_val > 0 else {}),
                },
            )
            lead_id = res["lead_id"]
            created_leads.append({
                "lead_id": lead_id,
                "name": p["contractor_name"] or "Homeowner",
                "service": p["work_type"] or (p["job_description"] or "")[:80],
                "address": p["property_address"],
                "budget": f"${est_val:,.0f}" if est_val else "",
            })
        conn.commit()
    # No per-permit email to the owner. This used to send one for every
    # imported permit -- 7 cities x 30 permits a day -- which is how the owner's
    # inbox filled with hundreds of "a new building permit signals a homeowner"
    # messages while nothing reached the homeowners themselves. Imported leads
    # show on the Today screen; the enrichment loop works them and the bot
    # sends the first touch. The owner hears about a permit lead when it replies.
    if created_leads:
        print(f"[permit-scan] {len(created_leads)} new permit lead(s) queued for enrichment", flush=True)
    if skipped_old:
        print(f"[permit-scan] skipped {skipped_old} permit(s) older than "
              f"{permit_stats.max_age_days()} days", flush=True)
    return added, len(created_leads)


def run_permit_import():
    # is_configured() only reports a Shovels key, but the municipal open-data
    # feeds need no key. Gating on it here meant the whole importer was skipped
    # in production, where Shovels has never been configured, so /leads?lane=permits
    # only ever held demo rows.
    cities = [c.strip() for c in (os.getenv("PERMIT_CITIES", "Virginia Beach,Norfolk") or "").split(",")]
    cities = [c for c in cities if c] or ["Virginia Beach", "Norfolk"]
    # OPEN_DATA_SOURCES is keyed lowercase; normalise so PERMIT_CITIES="Virginia Beach"
    # resolves. Check truthiness of the fetcher list, not key presence: a city
    # with no feed is present but empty on purpose.
    have_open = any(permit_service.OPEN_DATA_SOURCES.get(c.strip().lower()) for c in cities)
    if not permit_service.is_configured() and not have_open:
        print("[permit-scan] no permit source configured (set SHOVELS_API_KEY or add an open-data city)", flush=True)
        return
    global _permit_backfilled
    started = datetime.utcnow()
    err = ""
    added = leads = 0
    try:
        try:
            backfill = int(os.getenv("PERMIT_BACKFILL_DAYS", "21") or 21)
        except (TypeError, ValueError):
            backfill = 21
        try:
            # A 2-day window silently skipped every permit issued while a feed
            # was down or a city office was closed (Thanksgiving 2026 left two
            # days with no rows, and the next scan could never look back far
            # enough to catch them). Dedupe makes the overlap free; the paid
            # city's per-geo cap keeps Shovels spend unchanged.
            incremental = int(os.getenv("PERMIT_INCREMENTAL_DAYS", "7") or 7)
        except (TypeError, ValueError):
            incremental = 7
        days = backfill if not _permit_backfilled else incremental
        permits = []
        for city in cities:
            # fetch_permits prefers Shovels when configured, else the city's
            # open-data feed, and only then seeds demo rows. Demo rows carry
            # _demo and ingest_permits() skips them for lead promotion.
            permits.extend(permit_service.fetch_permits(city, "VA", days=days, limit=200))
        with psycopg.connect(db_url, row_factory=dict_row) as conn:
            added, leads = ingest_permits(conn, permits)
            # Rows ingested before property_type was persisted still have no use
            # classification. Fill them in so the owner can filter commercial
            # work out of the list instead of knocking doors at businesses.
            permit_service.backfill_classification(conn)
        _permit_backfilled = True
    except Exception as exc:
        err = str(exc)[:300]
        print(f"[permit-scan] pass failed: {exc}", flush=True)
    with _permit_status_lock:
        _permit_status_data.update({
            "last_run": started.isoformat(), "added": added, "leads": leads,
            "error": err, "running": False,
        })
    print(f"[permit-scan] added={added} job_leads, auto_leads={leads}, {err or 'ok'}", flush=True)


def _start_permit_importer():
    def _runner():
        print("[permit-scan] scheduler started", flush=True)
        while True:
            try:
                run_permit_import()
            except Exception as exc:
                print(f"[permit-scan] loop error: {exc}", flush=True)
            try:
                hours = int(os.getenv("PERMIT_SCAN_HOURS", "24") or 24)
            except (TypeError, ValueError):
                hours = 24
            time.sleep(max(hours, 1) * 3600)
    threading.Thread(target=_runner, daemon=True).start()


# --- Job finder (building permits) -----------------------------------------
@app.get("/job-leads", response_class=HTMLResponse)
async def job_leads_page(request: Request, status_filter: str = "", db=Depends(get_db)):
    """Permits now live in the intel lane of /leads. Keep old links working."""
    return RedirectResponse(url="/leads?lane=permits", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/permits", response_class=HTMLResponse)
async def permits_page(request: Request, status_filter: str = "", db=Depends(get_db)):
    return RedirectResponse(url="/leads?lane=permits", status_code=status.HTTP_303_SEE_OTHER)

@app.get("/api/permits/stats")
async def permits_stats_api(request: Request, db=Depends(get_db)):
    """Live permit tallies, recomputed from job_leads on every request.

    Polled by the /leads page so the numbers track whatever changed them --
    a card dragged on the board, the Copilot, the voice agent, a permit
    refresh, or a direct SQL edit. There is no cache to invalidate and no
    counter to drift, because nothing is stored: every hit is a fresh
    aggregate over the table.

    Auth-gated: these tallies expose how much unworked work exists.
    """
    require_admin(request)
    with db.cursor() as cur:
        stats = permit_stats.permit_stats(cur)
    return JSONResponse(content={
        **stats,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    })


@app.post("/api/job-leads/refresh")
async def job_leads_refresh(request: Request, city: str = Form("Chesapeake"), state: str = Form("VA"), db=Depends(get_db)):
    require_admin(request)
    permits = permit_service.fetch_permits(city, state)
    added, leads = ingest_permits(db, permits)
    return RedirectResponse(url=f"/leads?lane=permits&ok={added} permits + {leads} promoted", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/job-leads/{job_id}/status")
async def job_lead_status(
    job_id: int,
    request: Request,
    permit_status: str = Form(...),
    db=Depends(get_db),
):
    require_admin(request)
    if permit_status not in PERMIT_STATUSES:
        raise HTTPException(status_code=400, detail="Unknown permit status")
    with db.cursor() as cur:
        cur.execute("SELECT id FROM job_leads WHERE id = %s;", (job_id,))
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail="Job lead not found")
        cur.execute("UPDATE job_leads SET status = %s WHERE id = %s;", (permit_status, job_id))
        db.commit()
    back = request.headers.get("referer") or "/leads?lane=permits"
    return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/job-leads/{job_id}/reach")
async def job_lead_reach(
    job_id: int,
    request: Request,
    name: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    db=Depends(get_db),
):
    """You worked a permit and got a real contact. Promote it into the pipeline."""
    require_admin(request)
    phone = (phone or "").strip()
    email = (email or "").strip()
    if not phone and not email:
        raise HTTPException(status_code=400, detail="Need a phone or an email to promote a permit")
    with db.cursor() as cur:
        cur.execute("SELECT * FROM job_leads WHERE id = %s;", (job_id,))
        job = cur.fetchone()
    if not job:
        raise HTTPException(status_code=404, detail="Job lead not found")
    contact_name = (name or "").strip() or (job.get("contractor_name") or "") or "Property owner"
    try:
        est_val = float(job.get("estimated_value") or 0)
    except (TypeError, ValueError):
        est_val = 0
    res = lead_intake.intake_lead(
        db, company="construction", source="permit_finder", name=contact_name,
        phone=phone or "", email=email or "",
        project_type=job.get("work_type") or "Renovation",
        address=job.get("address") or "",
        description=f"Permit #{job.get('permit_number') or ''}: {job.get('job_description') or ''} (est. value ${est_val:,.0f})",
        source_ref=f"{job.get('permit_number')}:{job.get('address')}",
    )
    lead_id = res["lead_id"]
    with db.cursor() as cur:
        cur.execute("UPDATE job_leads SET status = 'contacted' WHERE id = %s;", (job_id,))
        db.commit()
    return RedirectResponse(
        url=f"/leads?status=contacted&q={urllib.parse.quote(contact_name)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@app.post("/api/job-leads/{job_id}/convert")
async def job_lead_convert(job_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM job_leads WHERE id = %s;", (job_id,))
        job = cur.fetchone()
    if not job:
        raise HTTPException(status_code=404, detail="Job lead not found")
    res = lead_intake.intake_lead(
        db, company="construction", source="permit_finder",
        name=job["contractor_name"] or job["city"] or "Property owner",
        phone=job["owner_contact"] or "", email=job["owner_contact"] or "",
        project_type=job["work_type"] or "Renovation",
        address=job["address"] or "",
        description=f"Permit #{job['permit_number'] or ''}: {job['job_description'] or ''} (est. value ${job['estimated_value'] or 0:,.0f})",
        source_ref=f"{job.get('permit_number')}:{job.get('address')}",
    )
    lead_id = res["lead_id"]
    with db.cursor() as cur:
        cur.execute("UPDATE job_leads SET status = 'contacted' WHERE id = %s;", (job_id,))
        db.commit()
    try:
        auto_reply.auto_reply_to_lead(
            db, "construction", name=job["contractor_name"] or job["city"] or "Property owner",
            phone=job["owner_contact"] or "", email=job["owner_contact"] or "",
            service=job["work_type"] or "project", address=job["address"] or "",
            message=f"Permit #{job['permit_number'] or ''}: {job['job_description'] or ''}",
            source="permit_finder", lead_id=lead_id,
        )
    except Exception as e:
        print(f"⚠️ job-lead auto-reply failed: {e}", flush=True)
    try:
        _follow_up_new_lead(lead_id)
    except Exception as e:
        print(f"⚠️ job-lead follow-up failed: {e}", flush=True)
    return RedirectResponse(url="/job-leads?ok=converted+to+lead+%23" + str(lead_id), status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/job-leads/{job_id}/dismiss")
async def job_lead_dismiss(job_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("UPDATE job_leads SET status = 'closed' WHERE id = %s;", (job_id,))
        db.commit()
    return RedirectResponse(url=request.headers.get("referer") or "/job-leads", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/job-leads/{job_id}/delete")
async def job_lead_delete(job_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("DELETE FROM job_leads WHERE id = %s;", (job_id,))
        db.commit()
    return RedirectResponse(url=request.headers.get("referer") or "/job-leads", status_code=status.HTTP_303_SEE_OTHER)


# --- Bid opportunities (solicitations we are chasing) ----------------------
# Separate from `leads` on purpose. Creating a `leads` row fires
# auto_reply.auto_reply_to_lead and the outbound voice agent, and a general
# contractor is not a customer. Nothing below sends email or dials.
_BID_COMPANY = "construction"


@app.get("/bids/{bid_id}")
async def bid_detail_page(bid_id: int, request: Request, db=Depends(get_db)):
    """One bid, with the paperwork that belongs to it.

    The board used to be the end of the road: every row was a div with no href,
    so there was nowhere to click into and invoices and cost lines -- which have
    had working endpoints all along -- could not be reached from a bid at all.
    This is that page.
    """
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        return RedirectResponse(url="/bids?missing=1", status_code=status.HTTP_303_SEE_OTHER)

    # Unified workspace: a bid linked to a lead opens in the lead workspace.
    if request.query_params.get("view") != "bid":
        lead_id = bid.get("lead_id")
        if not lead_id:
            with db.cursor() as cur:
                cur.execute("SELECT id FROM leads WHERE canonical_bid_id = %s LIMIT 1;", (bid_id,))
                row = cur.fetchone()
                lead_id = row.get("id") if row else None
        if lead_id:
            return RedirectResponse(url=f"/leads/{lead_id}#documents", status_code=status.HTTP_303_SEE_OTHER)

    costs = []
    summary = {}
    invoices: list = []
    inv_summary: dict = {}
    docs: list = []
    deposit_invoice = None
    project = None
    signature: dict = {"signed": False}
    try:
        bid_costing.ensure_accounting_schema(db)
        costs = bid_costing.cost_lines(db, bid_id, _BID_COMPANY, include_removed=True)
        summary = bid_costing.cost_summary(db, bid_id, _BID_COMPANY)
        invoices = bid_costing.list_invoices(db, bid_id, _BID_COMPANY)
        inv_summary = bid_costing.invoice_summary(db, bid_id, _BID_COMPANY)
        deposit_invoice = bid_deposit.find_deposit_invoice(db, bid_id, _BID_COMPANY)
        project = bid_costing.open_job_for_bid(db, bid_id, _BID_COMPANY)
    except Exception as exc:
        # A missing accounting table must not cost the owner the whole page.
        print(f"[bids] accounting unavailable for bid {bid_id}: {exc}", flush=True)
    try:
        bid_signing.ensure_schema(db)
        signature = bid_signing.describe(
            bid_signing.latest(db, bid_id, _BID_COMPANY))
    except Exception as exc:
        print(f"[bids] signature unavailable for bid {bid_id}: {exc}", flush=True)
    signing_request: dict = {"sent": False}
    sign_link = ""
    try:
        contract_signing.ensure_schema(db)
        signing_request = contract_signing.describe(db, bid_id, _BID_COMPANY)
        if signing_request.get("token"):
            sign_link = f"https://{company()['domain']}/sign/{signing_request['token']}"
    except Exception as exc:
        print(f"[bids] signing request unavailable for bid {bid_id}: {exc}", flush=True)
    try:
        bid_opportunities.ensure_schema(db)
        docs = bid_opportunities.list_documents(db, bid_id, _BID_COMPANY)
    except Exception as exc:
        print(f"[bids] documents unavailable for bid {bid_id}: {exc}", flush=True)

    # A revision filed in the wrong dropdown slot is invisible to the package.
    # Guess from the filename so the card can offer a one-click correction.
    try:
        import bid_attachments
        for _d in docs:
            guess = bid_attachments.classify(_d.get("filename") or "")
            _d["suggested_type"] = guess if guess in (
                "sow", "quote", "itemized", "contract", "plans") else ""
    except Exception:
        for _d in docs:
            _d["suggested_type"] = ""

    # The email this solicitation arrived in, so the card can offer to pull its
    # paperwork and drawings. Empty for a hand-entered bid; the card says so.
    source_emails: list = []
    source_body = ""
    try:
        source_emails = bid_opportunities.source_emails(db, bid_id, _BID_COMPANY)
        source_body = bid_opportunities.source_email_body(db, bid_id, _BID_COMPANY)
    except Exception as exc:
        print(f"[bids] source email unavailable for bid {bid_id}: {exc}", flush=True)

    # What the card's cost lines say the bid should be, so a revised quote is
    # visibly out of date until the owner recalculates rather than silently
    # keeping last week's number on the contract and the generated documents.
    quote_total = 0.0
    quote_base = 0.0
    markup_pct = 0.0
    amount_stale = False
    try:
        quote_total, quote_base, markup_pct = bid_costing.quote_total(db, bid_id, _BID_COMPANY)
        signed = bool(bid.get("contract_value")) and bid.get("status") == "won"
        if quote_total > 0 and bid.get("bid_amount") is not None and not signed:
            amount_stale = round(float(bid["bid_amount"]), 2) != round(quote_total, 2)
    except Exception as exc:
        print(f"[bids] quote total unavailable for bid {bid_id}: {exc}", flush=True)

    revisions = []
    revision_dirty = False
    try:
        revisions = bid_costing.list_revisions(db, bid_id, _BID_COMPANY)
        revision_dirty = bid_costing.revision_dirty(db, bid_id, _BID_COMPANY)
    except Exception as exc:
        print(f"[bids] revisions unavailable for bid {bid_id}: {exc}", flush=True)

    portal_messages = []
    portal_account = None
    try:
        portal_messages = portal_service.messages_for_bid(db, bid_id)
        portal_account = portal_service.linked_client_for_bid(db, bid_id)
    except Exception as exc:
        print(f"[bids] portal messages unavailable for bid {bid_id}: {exc}", flush=True)

    linked_lead = None
    if bid.get("lead_id"):
        try:
            with db.cursor() as cur:
                cur.execute(
                    "SELECT id, name, email, phone, address, status, project_type "
                    "FROM leads WHERE id = %s AND company = 'construction';",
                    (bid["lead_id"],),
                )
                linked_lead = cur.fetchone()
        except Exception as exc:
            print(f"[bids] linked lead unavailable for bid {bid_id}: {exc}", flush=True)

    # The bid's file cabinet: permits, photos, inspection reports, change
    # orders, correspondence -- everything that belongs to the job but is not
    # part of the SOW/quote/contract package sent to the GC.
    bid_files: list = []
    bid_folders: list = []
    try:
        bid_files = _bid_files_list(db, bid_id)
        bid_folders = _bid_files_folders(db, bid_id)
    except Exception as exc:
        print(f"[bids] files unavailable for bid {bid_id}: {exc}", flush=True)

    # The spec book is the honest source for a takeoff skeleton: it says which
    # trades are actually in the job. Counted here so the card can offer the
    # button only when there is something to read.
    spec_section_count = len(bid_scope_skeleton.parse_spec_sections(
        [f.get("original_filename") or "" for f in (bid_files or [])]
        + [d.get("filename") or "" for d in (docs or [])]))

    # Check if any CSI-numbered files are in single-slot override positions
    # (sow/itemized/contract) — these need the one-time fix
    csi_fix_needed = 0
    try:
        import bid_attachments as _ba
        for d in (docs or []):
            if not d.get("superseded_at") and d.get("document_type") in ("sow", "itemized", "contract"):
                if _ba.is_csi_file(d.get("filename") or ""):
                    csi_fix_needed += 1
    except Exception:
        pass

    response = templates.TemplateResponse(
        request=request, name="bid_detail.html",
        context={
            "b": bid, "costs": costs, "cost_summary": summary,
            "invoices": invoices, "inv_summary": inv_summary,
            "error": request.query_params.get("error", ""),
            "recalculated": request.query_params.get("recalculated", ""),
            "saved_revision": request.query_params.get("revision", ""),
            "documents_sent": request.query_params.get("documents_sent", ""),
            "contractor_sent": request.query_params.get("contractor_sent", ""),
            "pnc_docs_email": _docs_recipient(db),
            "revisions": revisions, "revision_dirty": revision_dirty,
            "revision_label": bid_costing.revision_label(dict(bid)),
            "docs": docs,
            "csi_fix_needed": csi_fix_needed,
            "source_emails": source_emails,
            "source_body": source_body,
            "pulled": request.query_params.get("pulled", ""),
            "saved_details": request.query_params.get("saved_details", ""),
            "pull_skipped": request.query_params.get("skipped", ""),
            "pull_errors": request.query_params.get("pull_errors", ""),
            "pull_msg": request.query_params.get("pull_msg", ""),
            "quote_total": quote_total, "quote_base": quote_base,
            "markup_pct": markup_pct, "amount_stale": amount_stale,
            "deposit_invoice": deposit_invoice,
            "deposit_amount": bid_deposit.deposit_amount(dict(bid)),
            "deposit_pct": bid_package_pdf.DEPOSIT_PCT,
            "project": project,
            "linked_lead": linked_lead,
            "signature": signature,
            "signing_request": signing_request,
            "sign_link": sign_link,
            "sign_sent": request.query_params.get("sign_sent", ""),
            "portal_sent": request.query_params.get("portal_sent", ""),
            "statuses": ["new", "drafting", "sent", "shortlist",
                         "won", "lost", "withdrawn"],
            "cost_categories": ["material", "labor", "sub", "equipment", "other"],
            "portal_messages": portal_messages,
            "portal_account": portal_account,
            "bid_files": bid_files,
            "bid_folders": bid_folders,
            "file_folder_stats": _bid_files_folder_stats(bid_files),
            "spec_section_count": spec_section_count,
            "takeoff_seeded": request.query_params.get("takeoff_seeded", ""),
            "takeoff_skipped": request.query_params.get("takeoff_skipped", ""),
            "takeoff_note": request.query_params.get("takeoff_note", ""),
            "takeoff_extracted": request.query_params.get("takeoff_extracted", ""),
            "files_saved": request.query_params.get("files_saved", ""),
            "files_errors": request.query_params.get("files_errors", ""),
            "files_error_msg": request.query_params.get("files_error_msg", ""),
            "files_purged": request.query_params.get("files_purged", ""),
            "files_freed_mb": request.query_params.get("files_freed_mb", ""),
        })
    # A bid page is per-record money data. no-store is the belt to the database's
    # braces: a browser or intermediate cache must never hand back bid A's HTML
    # for bid B, which is exactly how the same bid number appeared on every card.
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.get("/api/health/transports")
async def transports_health(request: Request, db=Depends(get_db)):
    """Delivery health per channel. Admin only.

    2026-10-29: SignalWire SMS began failing with inactive_campaign and nothing
    surfaced it for three weeks. This is where that state is readable without
    opening the logs.
    """
    require_admin(request)
    from fastapi.encoders import jsonable_encoder
    return JSONResponse(content=jsonable_encoder(transport_health.status(db)))


@app.get("/api/bids")
async def bids_api(request: Request, status: str = "", db=Depends(get_db)):
    require_admin(request)
    # due_date, first_seen_at and last_seen_at come back from psycopg as date /
    # datetime objects, which json.dumps refuses. Returning the rows directly
    # meant this endpoint 500'd for any bid that had a due date -- i.e. almost
    # every real one. jsonable_encoder converts them to ISO strings.
    from fastapi.encoders import jsonable_encoder
    return JSONResponse(content=jsonable_encoder(
        bid_opportunities.list_bids(db, _BID_COMPANY, status)))


@app.get("/api/bids/stats")
async def bids_stats_api(request: Request, db=Depends(get_db)):
    """Auth-gated: exposes unworked contract value."""
    require_admin(request)
    return JSONResponse(content=bid_opportunities.stats(db, _BID_COMPANY))


@app.post("/api/bids")
async def bid_create(
    request: Request,
    name: str = Form(...),
    trade: str = Form(""),
    owner: str = Form(""),
    reference: str = Form(""),
    role: str = Form("sub"),
    due_date: str = Form(""),
    bid_amount: str = Form(""),
    location: str = Form(""),
    notes: str = Form(""),
    db=Depends(get_db),
):
    require_admin(request)
    if role not in bid_opportunities.ROLES:
        raise HTTPException(status_code=400, detail=f"role must be one of {bid_opportunities.ROLES}")
    fields = dict(name=name.strip(), trade=trade.strip(), owner=owner.strip(),
                  reference=reference.strip(), role=role, location=location.strip(),
                  notes=notes.strip())
    if due_date.strip():
        try:
            fields["due_date"] = date.fromisoformat(due_date.strip())
        except ValueError:
            raise HTTPException(status_code=400, detail="due_date must be YYYY-MM-DD")
    if bid_amount.strip():
        try:
            fields["bid_amount"] = float(bid_amount.replace("$", "").replace(",", "").strip())
        except ValueError:
            raise HTTPException(status_code=400, detail="bid_amount must be a number")
    try:
        bid_id = bid_opportunities.create_bid(db, _BID_COMPANY, **fields)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return RedirectResponse(url="/bids?added=1", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/status")
async def bid_set_status(bid_id: int, request: Request,
                         new_status: str = Form(..., alias="status"),
                         db=Depends(get_db)):
    # The parameter is aliased rather than renamed: the form field the bid cards
    # post is still "status", but a parameter literally named `status` shadowed
    # the fastapi module, so `status.HTTP_303_SEE_OTHER` raised
    # AttributeError and the redirect 500'd after the status had already been
    # written.
    require_admin(request)
    try:
        if not bid_opportunities.set_status(db, bid_id, new_status, _BID_COMPANY):
            raise HTTPException(status_code=404, detail="Bid not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # Won/lost is an accounting event, so the outcome columns are written
    # here rather than in set_status. No revenue is recognised on a win --
    # it is recognised when the job is billed, per ledger_sync.sync_bid_outcome.
    if new_status in ("won", "lost", "withdrawn"):
        try:
            bid_costing.set_outcome(db, bid_id, new_status, _BID_COMPANY)
        except Exception as e:
            logger.warning("outcome columns not written for bid %s: %s", bid_id, e)
    back = request.headers.get("referer") or "/bids"
    return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/amount")
async def bid_set_amount(bid_id: int, request: Request, amount: str = Form(...),
                         db=Depends(get_db)):
    require_admin(request)
    try:
        val = float(amount.replace("$", "").replace(",", "").strip())
    except ValueError:
        raise HTTPException(status_code=400, detail="amount must be a number")
    if not bid_opportunities.set_bid_amount(db, bid_id, val, _BID_COMPANY):
        raise HTTPException(status_code=404, detail="Bid not found")
    back = request.headers.get("referer") or "/bids"
    return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/outcome-signal")
async def bid_outcome_signal(bid_id: int, request: Request,
                             signal: str = Form(...),
                             reason: str = Form(""),
                             db=Depends(get_db)):
    """Apply or dismiss a detected won/lost outcome.

    The detector never changes a status by itself. This is the one-click
    confirmation behind the banner on the card, and the quick Won/Lost buttons.
    """
    require_admin(request)
    back = request.headers.get("referer") or "/bids"
    if signal == "dismiss":
        bid_outcome_detect.dismiss(db, bid_id, _BID_COMPANY)
        return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)
    if signal not in ("won", "lost"):
        raise HTTPException(status_code=400, detail="signal must be won, lost or dismiss")
    try:
        if not bid_opportunities.set_status(db, bid_id, signal, _BID_COMPANY):
            raise HTTPException(status_code=404, detail="Bid not found")
        bid_costing.set_outcome(db, bid_id, signal, _BID_COMPANY,
                                lost_reason=reason if signal == "lost" else "")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    bid_outcome_detect.dismiss(db, bid_id, _BID_COMPANY)
    return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/request-status")
async def bid_request_status(bid_id: int, request: Request,
                             to_email: str = Form(""),
                             subject: str = Form(""),
                             body: str = Form(""),
                             db=Depends(get_db)):
    """Send the owner's status check-in to the GC on a quiet submitted bid.

    Nothing is generated behind the owner's back: the card shows the draft, the
    owner can edit it, and the send is explicit. Suppression is checked first
    and fails closed, exactly like the other outbound paths.
    """
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")

    def back(msg_key: str, message: str):
        return RedirectResponse(
            url=f"/bids?{msg_key}=" + urllib.parse.quote(message[:300]),
            status_code=status.HTTP_303_SEE_OTHER)

    recipient = (to_email or bid.get("contact_email") or "").strip()
    if not recipient or "@" not in recipient or " " in recipient:
        return back("error", "Add a GC email before requesting a status update.")
    if auto_reply.is_no_reply(recipient):
        return back("error", "That is a no-reply address; it cannot receive a check-in.")
    allowed, why = auto_reply._suppression_gate(db, "email", recipient)
    if not allowed:
        return back("error", f"Suppressed: {why}")

    draft = bid_followup.draft(dict(bid), company())
    subject = (subject or draft["subject"]).strip()[:200]
    message = (body or draft["body"]).strip()[:8000]
    if not message:
        return back("error", "The check-in is empty.")

    try:
        cfg = documents_service.smtp_config_from_env()
        delivered = await documents_service.send_email(cfg, recipient, subject, message)
        if delivered is not True:
            raise RuntimeError("the mail transport did not accept the message")
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        return back("error", f"Could not send the status request: {str(exc)[:160]}")

    try:
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body, lead_id) "
                "VALUES ('outbound', 'email', %s, %s, %s, NULL);",
                (cfg.get("SMTP_FROM") or "", recipient, f"{subject}\n\n{message}"[:8000]))
        db.commit()
    except Exception:
        db.rollback()
    try:
        import bid_autopilot
        bid_autopilot.ensure_schema(db)
        with db.cursor() as cur:
            cur.execute("INSERT INTO bid_autopilot_log (bid_id, kind, ok, note) "
                        "VALUES (%s, 'status_request', TRUE, %s)",
                        (bid_id, f"sent to {recipient}"))
        db.commit()
    except Exception:
        db.rollback()
    return back("status_requested", "Status update sent.")


@app.post("/api/bids/{bid_id}/details")
async def bid_details_update(bid_id: int, request: Request,
                             name: str = Form(""), location: str = Form(""),
                             trade: str = Form(""), reference: str = Form(""),
                             db=Depends(get_db)):
    """Name the job and set its address.

    A bid pulled from a BidPrime/ConstructConnect digest arrives named after the
    digest email -- "Bid Alert: 8 new matched leads (11/17/2026)" -- which is
    useless on a board of real jobs and gets worse once a second digest lands.
    The card had no way to correct it, so the owner was stuck with an
    unsearchable name on the one row the money hangs off.
    """
    require_admin(request)

    def back(msg_key: str, message: str) -> RedirectResponse:
        from urllib.parse import quote
        return RedirectResponse(
            url=f"/bids/{bid_id}?{msg_key}=" + quote(message[:300]),
            status_code=status.HTTP_303_SEE_OTHER)

    new_name = (name or "").strip()
    if not new_name:
        return back("error", "Job title cannot be empty.")
    try:
        with db.cursor() as cur:
            cur.execute(
                "UPDATE bid_opportunities SET name = %s, location = %s, "
                "trade = %s, reference = %s, updated_at = now() "
                "WHERE id = %s AND company = %s",
                (new_name[:300], (location or "").strip()[:300],
                 (trade or "").strip()[:120], (reference or "").strip()[:120],
                 bid_id, _BID_COMPANY),
            )
        db.commit()
    except Exception as e:
        db.rollback()
        # The dedupe index is (company, reference, trade). Renaming a row onto
        # another's key is the one failure worth explaining rather than 500ing.
        return back("error", f"Could not save the job details: {str(e)[:160]}")
    return back("saved_details", "1")


@app.post("/api/bids/{bid_id}/note")
async def bid_add_note(bid_id: int, request: Request, note: str = Form(...),
                       db=Depends(get_db)):
    require_admin(request)
    if not note.strip():
        raise HTTPException(status_code=400, detail="note is empty")
    if not bid_opportunities.add_note(db, bid_id, note.strip(), _BID_COMPANY):
        raise HTTPException(status_code=404, detail="Bid not found")
    back = request.headers.get("referer") or "/bids"
    return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/contact/find")
async def bid_find_contact(bid_id: int, request: Request, db=Depends(get_db)):
    """Fill the Send box recipient from the bid or its solicitation.

    Reads only: the bid card, the stored solicitation body and the linked
    source-email sender. It never invents an address and never sends anything.
    The owner still reviews the recipient and presses Send.
    """
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    senders = []
    try:
        with db.cursor() as cur:
            cur.execute(
                "SELECT sender FROM bid_source_emails "
                "WHERE bid_id = %s AND company = %s ORDER BY id DESC LIMIT 10;",
                (bid_id, _BID_COMPANY))
            senders = [row["sender"] for row in cur.fetchall() if row.get("sender")]
    except Exception:
        db.rollback()
    result = bid_contact.find_gc_email(dict(bid), senders)
    if not result.get("ok"):
        return result
    try:
        with db.cursor() as cur:
            cur.execute(
                "UPDATE bid_opportunities SET contact_email = %s, "
                "contact_name = COALESCE(NULLIF(%s, ''), contact_name), "
                "updated_at = now() WHERE id = %s AND company = %s;",
                (result["email"], result.get("name") or "", bid_id, _BID_COMPANY))
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500,
                            detail=f"Could not save the contact: {exc}")
    return result


@app.post("/api/bids/{bid_id}/delete")
async def bid_delete(bid_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    if not bid_opportunities.delete_bid(db, bid_id, _BID_COMPANY):
        raise HTTPException(status_code=404, detail="Bid not found")
    return RedirectResponse(url="/bids?deleted=1", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/documents")
async def bid_document_upload(bid_id: int, request: Request,
                              doc: list[UploadFile] = File(...),
                              doc_type: str = Form("other"),
                              db=Depends(get_db)):
    """Attach one or more package documents to a bid.

    These are the documents the send-documents flow emails, so they live in
    photo_store and in bid_documents -- the File Cabinet is the separate,
    disk-backed store for permits, photos and everything else. Accepts a whole
    folder so a plan set can be dropped in one go; when the dropdown is left on
    "Other" each file is classified from its own name.
    """
    require_admin(request)
    bid_opportunities.ensure_schema(db)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    import bid_attachments
    # Only these slots exist on the card. classify() knows more vocabulary
    # (rfi, addenda, permit, ...) for the File Cabinet; anything outside the
    # package set has to fall back to "other" or the card silently hides it.
    package_types = ("sow", "quote", "itemized", "contract", "plans", "other")
    uploaded_count = 0
    for single_doc in doc:
        raw = await single_doc.read()
        if not raw:
            continue
        original = single_doc.filename or f"bid-{bid_id}.pdf"
        ext = os.path.splitext(original)[1][:10] or ".pdf"
        fname = f"bid-{bid_id}-{uuid.uuid4().hex[:12]}{ext.lower()}"
        # The dropdown is a human choice and humans mis-file revisions. When they
        # leave it on "Other", read the filename so "03-Contract-Revised" does not
        # land in the wrong slot.
        current_doc_type = (doc_type or "").strip().lower() or "other"
        # CSI MasterFormat section numbers must NEVER occupy the BuildStack
        # override slots (Scope of Work, Itemized Pricing, Contract), even if
        # the user selects one from the dropdown.  A 6-digit CSI prefix is
        # unambiguous: it is a specification reference, not a BuildStack-
        # generated package document.
        if bid_attachments.is_csi_file(original) and current_doc_type in ("sow", "itemized", "contract"):
            current_doc_type = "plans"  # Route to Plans & Specs as reference only
        if current_doc_type == "other":
            guessed = bid_attachments.classify(original)
            if guessed in package_types:
                current_doc_type = guessed
        if current_doc_type not in package_types:
            current_doc_type = "other"
        try:
            stored = photo_store.save(raw, fname, key_prefix=f"bids/{bid_id}")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        bid_opportunities.add_document(db, bid_id, _BID_COMPANY,
                                       filename=original[:500],
                                       key=stored["key"], url=stored["url"],
                                       content_type=single_doc.content_type,
                                       bytes_count=len(raw),
                                       uploaded_by=_owner_email(),
                                       document_type=current_doc_type,
                                       supersede=True)
        uploaded_count += 1
    # The first document is usually the point a real job starts. Make sure the
    # card exists (or top up the blank fields on the one that does) so the bid
    # number on the paperwork is the number crew, payroll and profit all use.
    try:
        bid_costing.ensure_accounting_schema(db)
        bid_costing.ensure_job_for_bid(db, bid_id, _BID_COMPANY)
    except Exception as e:
        # An upload must never be lost because the job card could not be made.
        print(f"[bids] job card unavailable for bid {bid_id}: {e}", flush=True)
    return RedirectResponse(url=f"/bids/{bid_id}?uploaded={uploaded_count}",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/documents/from-email")
async def bid_documents_from_email(bid_id: int, request: Request, db=Depends(get_db)):
    """Pull the paperwork and drawings attached to the solicitation email.

    Explicit button, not a side effect of ingesting the bid: downloads are
    bounded by the app's upload limit and the owner should choose when a plan
    set is fetched. Safe to press twice -- attachment ids make the stored keys
    stable, so nothing duplicates.
    """
    require_admin(request)
    bid_opportunities.ensure_schema(db)
    if not bid_opportunities.get_bid(db, bid_id, _BID_COMPANY):
        raise HTTPException(status_code=404, detail="Bid not found")
    import bid_attachments
    result = await asyncio.to_thread(bid_attachments.extract, db, bid_id, _BID_COMPANY)
    # No email paperwork? Try the Bid Board itself. The same Autodesk sign-in
    # that feeds the nightly sync is enough; a bid pulled from
    # BuildingConnected has its plans behind this API even though it has no
    # solicitation email to read.
    if not result.get("saved"):
        bc = await asyncio.to_thread(
            bid_attachments.extract_buildingconnected, db, bid_id, _BID_COMPANY,
            _owner_email())
        if bc.get("saved"):
            result = bc
        elif bc.get("reason"):
            result.setdefault("notes", []).append("Bid Board: " + str(bc["reason"])[:200])
    from urllib.parse import quote
    parts = [
        f"pulled={int(result.get('saved') or 0)}",
        f"skipped={int(result.get('skipped') or 0)}",
        f"pull_errors={len(result.get('errors') or [])}",
    ]
    if result.get("reason"):
        parts.append("pull_msg=" + quote(str(result["reason"])[:300]))
    elif result.get("notes"):
        parts.append("pull_msg=" + quote("; ".join(result["notes"])[:300]))
    back = request.headers.get("referer") or f"/bids/{bid_id}"
    sep = "&" if "?" in back else "?"
    return RedirectResponse(url=f"{back}{sep}{'&'.join(parts)}",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/documents/{doc_id}/type")
async def bid_document_type(doc_id: int, request: Request,
                            document_type: str = Form(...), db=Depends(get_db)):
    """Re-file a document into the right slot (e.g. a contract uploaded as Quote)."""
    require_admin(request)
    bid_opportunities.ensure_schema(db)
    # CSI MasterFormat files must never be moved into the BuildStack override
    # slots (Scope of Work, Itemized Pricing, Contract).  If the user tries,
    # route them to "plans" as a reference specification instead.
    target_type = (document_type or "").strip().lower()
    if target_type in ("sow", "itemized", "contract"):
        import bid_attachments as _ba
        cur = db.cursor()
        cur.execute("SELECT filename FROM bid_documents WHERE id = %s AND company = %s",
                    (doc_id, _BID_COMPANY))
        row = cur.fetchone()
        if row and _ba.is_csi_file(row[0] or ""):
            target_type = "plans"
    if not bid_opportunities.set_document_type(db, doc_id, _BID_COMPANY, target_type):
        raise HTTPException(status_code=404, detail="Document not found")
    back = request.headers.get("referer") or "/bids"
    return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/documents/{doc_id}/delete")
async def bid_document_delete(doc_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    bid_opportunities.ensure_schema(db)
    bid_opportunities.delete_document(db, doc_id, _BID_COMPANY)
    back = request.headers.get("referer") or "/bids"
    return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/documents/{doc_id}/restore")
async def bid_document_restore(doc_id: int, request: Request, db=Depends(get_db)):
    """Put a superseded document back in the Contract package."""
    require_admin(request)
    bid_opportunities.ensure_schema(db)
    bid_opportunities.restore_document(db, doc_id, _BID_COMPANY)
    back = request.headers.get("referer") or "/bids"
    return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/fix-csi-slots")
async def fix_csi_in_single_slots(bid_id: int, request: Request, db=Depends(get_db)):
    """One-time cleanup: move any CSI-numbered files out of the SOW/Itemized/Contract
    override slots and into 'plans' (reference specs).  Also clears superseded_at
    on auto-generated BuildStack package documents (Scope of Work.pdf, Contract.pdf)
    when they were incorrectly superseded by CSI spec files."""
    require_admin(request)
    bid_opportunities.ensure_schema(db)
    import bid_attachments as _ba
    import re as _re
    _CSI = _re.compile(r"^(\d{6})(?:\s|-|\.|$)")
    cur = db.cursor()

    # 1. Find all active (non-superseded) documents for this bid in single-slot types
    #    whose filenames start with a CSI number.  Move them to 'plans'.
    cur.execute("""
        SELECT id, filename, document_type
        FROM bid_documents
        WHERE bid_id = %s AND company = %s
          AND superseded_at IS NULL
          AND document_type IN ('sow', 'itemized', 'contract')
    """, (bid_id, _BID_COMPANY))
    misplaced = cur.fetchall()
    moved = 0
    for doc_id, filename, doc_type in misplaced:
        name_lower = (filename or "").lower()
        if _CSI.match(name_lower):
            cur.execute("""
                UPDATE bid_documents
                SET document_type = 'plans', superseded_at = NOW()
                WHERE id = %s
            """, (doc_id,))
            moved += 1

    # 2. Find auto-generated BuildStack documents that were incorrectly superseded
    #    by CSI files.  Restore them as active.
    _GENERATED_NAMES = ("scope of work.pdf", "contract.pdf", "scope_of_work.pdf")
    cur.execute("""
        SELECT id, filename, document_type
        FROM bid_documents
        WHERE bid_id = %s AND company = %s
          AND superseded_at IS NOT NULL
          AND document_type IN ('sow', 'contract')
    """, (bid_id, _BID_COMPANY))
    superseded = cur.fetchall()
    restored = 0
    for doc_id, filename, doc_type in superseded:
        name_lower = (filename or "").lower()
        # Only restore BuildStack's auto-generated documents, not random superseded uploads
        if any(g in name_lower for g in _GENERATED_NAMES) or name_lower.startswith("scope of work") or name_lower.startswith("contract"):
            cur.execute("""
                UPDATE bid_documents
                SET superseded_at = NULL
                WHERE id = %s
            """, (doc_id,))
            restored += 1

    # 3. Re-classify any remaining CSI files that are still in wrong slots
    cur.execute("""
        SELECT id, filename, document_type
        FROM bid_documents
        WHERE bid_id = %s AND company = %s
          AND superseded_at IS NULL
          AND document_type IN ('sow', 'itemized', 'contract')
    """, (bid_id, _BID_COMPANY))
    still_bad = cur.fetchall()
    for doc_id, filename, doc_type in still_bad:
        if _ba.is_csi_file(filename):
            cur.execute("""
                UPDATE bid_documents SET document_type = 'plans' WHERE id = %s
            """, (doc_id,))
            moved += 1

    db.commit()
    return RedirectResponse(
        url=f"/bids/{bid_id}?csi_fix=moved_{moved}_restored_{restored}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


# --- Bid file cabinet -------------------------------------------------------
# Per-bid working files (permits, photos, inspection reports, correspondence,
# change orders). Stored on the local filesystem under uploads/bids/{bid_id}/
# {folder}/{filename}. Separate from the bid_opportunities.documents table,
# which tracks the SOW/quote/contract package that goes to the GC; this is the
# owner's filing cabinet for everything else that belongs to a job.
#
# Files are served from disk by the download route, not mounted statically:
# require_admin gates every request so a direct URL cannot leak a permit or a
# photo of someone's house to the public internet.

_BID_FILES_ROOT = os.environ.get(
    "BID_FILES_ROOT", "/opt/bizstack/construction/uploads/bids")
_BID_FILES_MAX_BYTES = 50 * 1024 * 1024  # 50 MB per file
_BID_FILES_ALLOWED_EXTS = {
    ".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".tif", ".tiff", ".heic",
    ".doc", ".docx", ".xls", ".xlsx", ".csv", ".txt", ".md",
    ".dwg", ".dxf", ".rvt", ".ifc", ".zip", ".msg", ".eml",
}
_BID_FILES_DEFAULT_FOLDERS = [
    "Plans & Drawings", "Scope & Specifications", "Contracts & Proposals",
    "Bid Documents", "Permits", "RFIs & Addenda", "Inspections", "Photos",
    "Correspondence", "Change Orders", "Schedules", "Other",
]
# classify() returns the package vocabulary; the cabinet names its folders in
# human terms. Keeping the map here means a new classify() type cannot silently
# land in "Other" without someone deciding where it belongs.
_BID_FILES_TYPE_FOLDER = {
    "plans": "Plans & Drawings",
    "sow": "Scope & Specifications",
    "specs": "Scope & Specifications",
    "contract": "Contracts & Proposals",
    "quote": "Contracts & Proposals",
    "itemized": "Contracts & Proposals",
    "permit": "Permits",
    "rfi": "RFIs & Addenda",
    "addenda": "RFIs & Addenda",
    "inspection": "Inspections",
    "correspondence": "Correspondence",
    "schedule": "Schedules",
    "bid_docs": "Bid Documents",
}
_BID_FILES_PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".tif",
                         ".tiff", ".heic"}
_BID_FILES_AUTO = {"", "auto", "auto-sort"}


def _bid_files_folder_for(filename: str, requested: str) -> str:
    """Which folder a single upload belongs in.

    A named folder always wins -- the owner picked it. "Other"/blank/"Auto" means
    read the filename: a photo is a photo even if it is called "site plan.jpg",
    and everything else goes through the same classifier the bid card uses for
    solicitation attachments.
    """
    chosen = (requested or "").strip()
    if chosen and chosen.lower() not in _BID_FILES_AUTO:
        return chosen[:120]
    ext = os.path.splitext(filename or "")[1].lower()
    if ext in _BID_FILES_PHOTO_EXTS:
        return "Photos"
    try:
        import bid_attachments
        kind = bid_attachments.classify(filename or "")
    except Exception:
        kind = "other"
    return _BID_FILES_TYPE_FOLDER.get(kind, "Other")


def _bid_files_ensure_schema(db) -> None:
    """No-op when lifecycle() already created the table; safe to call twice."""
    try:
        with db.cursor() as cur:
            cur.execute("""
            CREATE TABLE IF NOT EXISTS bid_files (
                id SERIAL PRIMARY KEY,
                bid_id INTEGER NOT NULL,
                filename VARCHAR(500) NOT NULL,
                original_filename VARCHAR(500) NOT NULL,
                file_path VARCHAR(1000) NOT NULL,
                file_size BIGINT NOT NULL DEFAULT 0,
                mime_type VARCHAR(120),
                folder VARCHAR(120) NOT NULL DEFAULT 'Other',
                uploaded_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                uploaded_by VARCHAR(255)
            );
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_bid_files_bid ON bid_files(bid_id, folder);")
        db.commit()
    except Exception as e:
        print(f"[bid_files] schema ensure skipped: {e}", flush=True)


def _sanitize_bid_filename(name: str) -> str:
    """Strip path separators and leading dots so a malicious upload cannot
    escape the per-bid directory or masquerade as a dotfile."""
    base = os.path.basename(name or "file")
    # Collapse any remaining weirdness: keep only safe printable chars.
    safe = "".join(c for c in base if c.isprintable() and c not in {'/', '\\', '\0'})
    return safe or "file"


def _bid_files_list(db, bid_id: int) -> list:
    """All file rows for a bid, newest first. Returns [] on any error.

    get_db() connects with row_factory=dict_row, so rows arrive as dicts. Do not
    re-zip them against cur.description: iterating a dict yields its *keys*, so
    every value becomes its own column name and the template compares a string
    to an int. Normalise once here and let callers trust the shape.
    """
    try:
        _bid_files_ensure_schema(db)
        with db.cursor() as cur:
            cur.execute(
                "SELECT id, bid_id, filename, original_filename, file_path, "
                "file_size, mime_type, folder, uploaded_at, uploaded_by "
                "FROM bid_files WHERE bid_id = %s ORDER BY uploaded_at DESC, id DESC",
                (bid_id,),
            )
            rows = cur.fetchall()
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["file_size"] = int(item.get("file_size") or 0)
            except (TypeError, ValueError):
                item["file_size"] = 0
            item["size_kb"] = item["file_size"] / 1024
            out.append(item)
        return out
    except Exception as e:
        print(f"[bid_files] list unavailable for bid {bid_id}: {e}", flush=True)
        return []


def _bid_files_folders(db, bid_id: int) -> list:
    """Distinct folder names on the bid, default folders first in their order
    then any custom ones the owner added, alphabetical."""
    rows = _bid_files_list(db, bid_id)
    seen = {r.get("folder") for r in rows if r.get("folder")}
    ordered: list = []
    for f in _BID_FILES_DEFAULT_FOLDERS:
        if f in seen:
            ordered.append(f)
            seen.discard(f)
    # Keep the defaults that have no files yet too -- the dropdown needs them.
    for f in _BID_FILES_DEFAULT_FOLDERS:
        if f not in ordered:
            ordered.append(f)
    for f in sorted(seen):
        ordered.append(f)
    return ordered


def _bid_files_folder_stats(bid_files: list) -> list:
    """Per-folder file count and size, for the post-placement purge panel.

    Only folders that actually hold files are returned: a purge checklist full
    of empty rows is noise, and an empty row is a way to fat-finger nothing.
    """
    totals: dict = {}
    for f in bid_files or []:
        name = f.get("folder") or "Other"
        entry = totals.setdefault(name, {"name": name, "count": 0, "bytes": 0})
        entry["count"] += 1
        entry["bytes"] += int(f.get("file_size") or 0)
    ordered = []
    for name in _BID_FILES_DEFAULT_FOLDERS:
        if name in totals:
            ordered.append(totals.pop(name))
    ordered.extend(totals[name] for name in sorted(totals))
    for entry in ordered:
        entry["mb"] = entry["bytes"] / 1048576
    return ordered


@app.get("/api/bids/{bid_id}/files")
async def bid_files_list(bid_id: int, request: Request, db=Depends(get_db)):
    """JSON list of files on a bid. Used by the upload UI to refresh."""
    require_admin(request)
    return JSONResponse({"files": _bid_files_list(db, bid_id),
                         "folders": _bid_files_folders(db, bid_id)})


@app.post("/api/bids/{bid_id}/files/upload")
async def bid_files_upload(bid_id: int, request: Request,
                           files: list[UploadFile] = File(...),
                           folder: str = Form("Other"),
                           db=Depends(get_db)):
    """Upload one or more files to a bid. Stores on the local filesystem.

    Each UploadFile is validated against size and extension, then written into
    /uploads/bids/{bid_id}/{folder}/{uuid-prefix}-{sanitized-name}. A row is
    inserted per file so the list endpoint can show them. If one file in a
    multi-file upload fails validation, the others still land -- partial
    success is better than losing a batch because one docx was named wrong.
    """
    require_admin(request)
    if not bid_opportunities.get_bid(db, bid_id, _BID_COMPANY):
        raise HTTPException(status_code=404, detail="Bid not found")
    _bid_files_ensure_schema(db)

    # An empty folder means "auto-sort by filename"; do NOT default it to
    # "Other" here or the auto-sort branch never runs and the whole batch lands
    # in Other. _bid_files_folder_for() resolves blanks and still falls back to
    # Other when nothing matches.
    folder_raw = (folder or "").strip()[:120]

    def _safe_folder(name: str) -> str:
        # Folder name becomes part of the on-disk path; keep it filesystem-safe.
        return "".join(
            c for c in name if c.isprintable() and c not in {'/', '\\', '\0', ':'}
        ).strip() or "Other"

    saved: list = []
    errors: list = []
    for up in files:
        if not (up.filename or "").strip():
            continue  # an untouched file input submits an empty part
        original = _sanitize_bid_filename(up.filename or "file")
        ext = os.path.splitext(original)[1].lower()
        if ext not in _BID_FILES_ALLOWED_EXTS:
            errors.append({"filename": original,
                           "error": f"file type {ext or '(none)'} not allowed"})
            continue
        try:
            data = await up.read()
        except Exception as e:
            errors.append({"filename": original, "error": f"read failed: {e}"})
            continue
        if not data:
            errors.append({"filename": original, "error": "empty file"})
            continue
        if len(data) > _BID_FILES_MAX_BYTES:
            errors.append({"filename": original,
                           "error": "file too large (max 50 MB)"})
            continue
        folder_safe = _safe_folder(_bid_files_folder_for(original, folder_raw))
        dest_dir = os.path.join(_BID_FILES_ROOT, str(bid_id), folder_safe)
        try:
            os.makedirs(dest_dir, exist_ok=True)
        except Exception as e:
            errors.append({"filename": original, "error": f"folder create failed: {e}"})
            continue
        stem = os.path.splitext(original)[0][:200]
        disk_name = f"{uuid.uuid4().hex[:12]}-{stem}{ext}"
        dest_path = os.path.join(dest_dir, disk_name)
        try:
            with open(dest_path, "wb") as fh:
                fh.write(data)
        except Exception as e:
            errors.append({"filename": original, "error": f"write failed: {e}"})
            continue
        try:
            with db.cursor() as cur:
                cur.execute(
                    "INSERT INTO bid_files (bid_id, filename, original_filename, "
                    "file_path, file_size, mime_type, folder, uploaded_by) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                    (bid_id, disk_name, original,
                     os.path.relpath(dest_path, _BID_FILES_ROOT),
                     len(data), up.content_type or "",
                     folder_safe, _owner_email()),
                )
                row = cur.fetchone()
                new_id = row["id"] if row else None
            db.commit()
        except Exception as e:
            db.rollback()
            try:
                os.remove(dest_path)
            except OSError:
                pass
            errors.append({"filename": original, "error": f"db insert failed: {e}"})
            continue
        saved.append({"id": new_id, "filename": original,
                      "folder": folder_safe, "size": len(data)})

    if not saved and errors:
        raise HTTPException(
            status_code=400,
            detail="; ".join(f"{e['filename']}: {e['error']}" for e in errors))

    back = request.headers.get("referer") or f"/bids/{bid_id}"
    from urllib.parse import quote
    parts = [f"files_saved={len(saved)}", f"files_errors={len(errors)}"]
    if errors:
        parts.append("files_error_msg=" +
                     quote("; ".join(f"{e['filename']}: {e['error']}"
                                     for e in errors)[:300]))
    sep = "&" if "?" in back else "?"
    return RedirectResponse(url=f"{back}{sep}{'&'.join(parts)}",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.get("/api/bids/{bid_id}/files/{file_id}/download")
async def bid_files_download(bid_id: int, file_id: int,
                             request: Request, db=Depends(get_db)):
    """Serve a bid file from disk. require_admin keeps permit/inspection docs
    out of the public web; the path is validated so a crafted file_id cannot
    read anything outside /uploads/bids."""
    require_admin(request)
    _bid_files_ensure_schema(db)
    with db.cursor() as cur:
        cur.execute(
            "SELECT id, filename, original_filename, file_path, mime_type "
            "FROM bid_files WHERE id = %s AND bid_id = %s",
            (file_id, bid_id),
        )
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="File not found")
    rel_path = row["file_path"]
    abs_path = os.path.realpath(os.path.join(_BID_FILES_ROOT, rel_path))
    root_real = os.path.realpath(_BID_FILES_ROOT)
    # Defense in depth: even though rel_path came from our own table, refuse
    # to serve anything that resolves outside the bids root.
    if not abs_path.startswith(root_real + os.sep) and abs_path != root_real:
        raise HTTPException(status_code=403, detail="Invalid file path")
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File missing from disk")
    original = row["original_filename"] or row["filename"] or "download"
    mime = row["mime_type"] or "application/octet-stream"
    # A filename with a quote or an accent would break the raw header, so send
    # the ASCII-safe name plus the RFC 5987 form browsers actually honour.
    from urllib.parse import quote
    ascii_name = original.encode("ascii", "ignore").decode() or "download"
    ascii_name = ascii_name.replace('"', "")
    disposition = (f'attachment; filename="{ascii_name}"; '
                   f"filename*=UTF-8''{quote(original)}")
    return StreamingResponse(
        iter(_read_file_in_chunks(abs_path)),
        media_type=mime,
        headers={"Content-Disposition": disposition})


def _read_file_in_chunks(path: str, chunk: int = 64 * 1024):
    with open(path, "rb") as fh:
        while True:
            data = fh.read(chunk)
            if not data:
                break
            yield data


@app.post("/api/bids/{bid_id}/files/{file_id}/delete")
async def bid_files_delete(bid_id: int, file_id: int,
                           request: Request, db=Depends(get_db)):
    """Remove a file row and its on-disk contents. Idempotent: a missing file
    on disk is not an error -- the row is what the UI lists, and if the disk
    is already clean, deleting the row is still the right thing to do."""
    require_admin(request)
    _bid_files_ensure_schema(db)
    with db.cursor() as cur:
        cur.execute(
            "SELECT id, file_path FROM bid_files WHERE id = %s AND bid_id = %s",
            (file_id, bid_id),
        )
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="File not found")
    rel_path = row["file_path"]
    abs_path = os.path.realpath(os.path.join(_BID_FILES_ROOT, rel_path))
    root_real = os.path.realpath(_BID_FILES_ROOT)
    if abs_path.startswith(root_real + os.sep) or abs_path == root_real:
        try:
            os.remove(abs_path)
        except FileNotFoundError:
            pass
        except Exception as e:
            print(f"[bid_files] delete disk failed for {abs_path}: {e}",
                  flush=True)
    with db.cursor() as cur:
        cur.execute("DELETE FROM bid_files WHERE id = %s AND bid_id = %s",
                    (file_id, bid_id))
    db.commit()
    back = request.headers.get("referer") or f"/bids/{bid_id}"
    return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/files/purge")
async def bid_files_purge(bid_id: int, request: Request,
                          folders: list[str] = Form([]),
                          confirm: str = Form(""),
                          db=Depends(get_db)):
    """Delete whole folders of job files once the bid has been placed (won).

    A won job keeps its paperwork for years, but the vendor spec book, the plan
    set and the site photos that won it are dead weight. Deliberately manual and
    typed-confirmed: these are real job records and there is no undo. The panel
    only appears on a won bid, folders are ticked one by one, and the word
    PURGE has to be typed.
    """
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")

    def back_to_card(msg: str = "") -> RedirectResponse:
        from urllib.parse import quote
        url = f"/bids/{bid_id}"
        if msg:
            url += "?files_error_msg=" + quote(msg[:300])
        return RedirectResponse(url=url, status_code=status.HTTP_303_SEE_OTHER)

    if (bid.get("status") or "") != "won":
        return back_to_card("Purge is only available after the bid is won. "
                            "Mark the bid won first so the files stay on the "
                            "record while the job is still live.")
    if (confirm or "").strip().upper() != "PURGE":
        return back_to_card("Type PURGE to confirm. Nothing was deleted.")

    chosen = {f.strip() for f in (folders or []) if f and f.strip()}
    if not chosen:
        return back_to_card("Tick at least one folder. Nothing was deleted.")

    _bid_files_ensure_schema(db)
    rows = _bid_files_list(db, bid_id)
    root_real = os.path.realpath(_BID_FILES_ROOT)
    purged, freed = 0, 0
    for row in rows:
        if (row.get("folder") or "Other") not in chosen:
            continue
        rel_path = row.get("file_path") or ""
        abs_path = os.path.realpath(os.path.join(_BID_FILES_ROOT, rel_path))
        # Same guard as the single-file delete: a row can only ever point inside
        # the bids root, but a purge is bulk and deserves the check again.
        if abs_path.startswith(root_real + os.sep):
            try:
                os.remove(abs_path)
            except FileNotFoundError:
                pass
            except OSError as e:
                print(f"[bid_files] purge could not remove {abs_path}: {e}",
                      flush=True)
                continue
        with db.cursor() as cur:
            cur.execute("DELETE FROM bid_files WHERE id = %s AND bid_id = %s",
                        (row["id"], bid_id))
        purged += 1
        freed += int(row.get("file_size") or 0)
    db.commit()
    # Drop the now-empty folders so the picker does not list dead categories.
    for name in chosen:
        safe = "".join(c for c in name if c.isprintable()
                       and c not in {'/', '\\', '\0', ':'}).strip()
        if not safe:
            continue
        try:
            os.rmdir(os.path.join(_BID_FILES_ROOT, str(bid_id), safe))
        except OSError:
            pass  # not empty, or never existed -- both fine
    return RedirectResponse(
        url=f"/bids/{bid_id}?files_purged={purged}"
            f"&files_freed_mb={freed / 1048576:.1f}",
        status_code=status.HTTP_303_SEE_OTHER)


PNC_DOCS_EMAIL_KEY = "pnc_docs_email"


def _docs_recipient(db) -> str:
    """Where job documents are emailed. Settings wins over the environment."""
    try:
        saved = (_get_setting(db, PNC_DOCS_EMAIL_KEY) or "").strip()
    except Exception:
        saved = ""
    return saved or (os.getenv("PNC_DOCS_EMAIL") or "").strip()


def _bid_email_attachments(db, bid: dict, bid_id: int, costs: list) -> list:
    """The three package documents: the uploaded replacement if there is one.

    Uploaded files win, exactly like the Contract package buttons; otherwise the
    PDF is built from the card's current lines and revision. A failed read of an
    uploaded file falls back to the generated document rather than sending an
    email with a hole in it.
    """
    docs = bid_opportunities.list_documents(db, bid_id, _BID_COMPANY)
    active: dict = {}
    for d in docs:
        if d.get("superseded_at"):
            continue
        active.setdefault(d.get("document_type") or "other", d)

    def uploaded(*types):
        for t in types:
            if active.get(t):
                return active[t]
        return None

    photos = [p for p, _ in _project_photo_paths(db, bid_id)]
    signature = _package_signature(db, bid_id)
    out = []
    for doc, builder, fallback_name in (
        (uploaded("sow"),
         lambda: build_bid_documents.build_scope_of_work(dict(bid), costs, photos),
         f"BuildStack-SOW-Bid-{bid_id}.pdf"),
        (uploaded("itemized", "quote"),
         lambda: build_bid_documents.build_itemized_pricing(dict(bid), costs),
         f"BuildStack-Itemized-Bid-{bid_id}.pdf"),
        (uploaded("contract"),
         lambda: build_bid_documents.build_contract(dict(bid), costs, photos, signature=signature,
                                                    client_signature=_client_signature(db, bid_id)),
         f"BuildStack-Contract-Bid-{bid_id}.pdf"),
    ):
        if doc:
            try:
                body, _ctype = photo_store.read(doc["key"])
                out.append((body, doc.get("filename") or fallback_name))
                continue
            except Exception as e:
                logger.warning("bid %s: could not read uploaded %s (%s); using generated",
                               bid_id, doc.get("filename"), e)
        out.append((builder(), fallback_name))
    return out


@app.post("/api/bids/{bid_id}/send-documents")
async def bid_send_documents(bid_id: int, request: Request, to_email: str = Form(""),
                             db=Depends(get_db)):
    """Email the package to the owner's PNC / Bill.com document inbox.

    Deliberately a button, not an automatic side effect: the card shows the
    recipient and the confirm dialog names it, so a customer's paperwork is
    never filed somewhere without the owner saying yes.
    """
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    recipient = (to_email or _docs_recipient(db)).strip()
    if not recipient or "@" not in recipient or " " in recipient:
        return RedirectResponse(
            url=f"/bids/{bid_id}?error=Set+the+PNC+documents+email+on+Settings+first.",
            status_code=status.HTTP_303_SEE_OTHER)
    try:
        bid_costing.ensure_accounting_schema(db)
        costs = bid_costing.cost_lines(db, bid_id, _BID_COMPANY)
    except Exception:
        costs = []
    try:
        attachments = _bid_email_attachments(db, bid, bid_id, costs)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not build the documents: {e}")
    label = bid_costing.revision_label(dict(bid))
    total = float(bid.get("contract_value") or bid.get("bid_amount") or 0)
    subject = (f"Bid #{bid_id} · {label} · Scope, Itemized Pricing & Contract — "
               f"{(bid.get('name') or '')[:80]}")
    body = (
        f"Bid #{bid_id} — {label}\n"
        f"Job: {bid.get('name') or ''}\n"
        f"Property: {bid.get('location') or ''}\n"
        f"Total: ${total:,.2f}\n\n"
        "Attached: Scope of Work, Itemized Pricing and the Renovation Agreement.\n"
        "Uploaded replacements are used where they exist; otherwise the documents "
        "are generated from the current lines on the bid card."
    )
    try:
        cfg = documents_service.smtp_config_from_env()
        ok = await documents_service.send_email(cfg, recipient, subject, body,
                                                attachments=attachments)
        if not ok:
            raise HTTPException(status_code=502, detail="Email send failed")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Email send failed: {e}")
    return RedirectResponse(
        url=f"/bids/{bid_id}?documents_sent={urllib.parse.quote(recipient)}",
        status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/send-to-contractor")
async def bid_send_to_contractor(bid_id: int, request: Request,
                                  to_email: str = Form(""),
                                  db=Depends(get_db)):
    """Email the contractor the bid package + signing link in one message.

    Combines the SOW, itemized pricing, and contract PDFs with a secure
    click-and-sign link, all in a single email to the contractor's contact
    address. The signing link is generated fresh if one does not already exist.
    """
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    recipient = (to_email or bid.get("contact_email") or "").strip()
    if not recipient or "@" not in recipient or " " in recipient:
        return RedirectResponse(
            url=f"/bids/{bid_id}?error=Add+a+contractor+email+before+sending+the+bid+package",
            status_code=status.HTTP_303_SEE_OTHER)

    # Build the document attachments
    try:
        bid_costing.ensure_accounting_schema(db)
        costs = bid_costing.cost_lines(db, bid_id, _BID_COMPANY)
    except Exception:
        costs = []
    try:
        attachments = _bid_email_attachments(db, bid, bid_id, costs)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not build documents: {e}")

    # Create or reuse a signing link
    contract_signing.ensure_schema(db)
    signing_request = contract_signing.active(db, bid_id, _BID_COMPANY)
    if not signing_request:
        try:
            pdf_for_hash = build_bid_documents.build_contract(
                dict(bid), costs, [],
                signature=_package_signature(db, bid_id), client_signature=None)
            digest = bid_signing.sha256_of(pdf_for_hash)
        except Exception:
            digest = ""
        signing_request = contract_signing.create_request(
            db, bid_id, sent_to=recipient, document_sha256=digest,
            company=_BID_COMPANY)

    sign_link = f"https://{company()['domain']}/sign/{signing_request['token']}"
    expires = signing_request.get("expires_at")
    when = expires.strftime("%B %d, %Y") if hasattr(expires, "strftime") else str(expires or "")

    # Build the email body
    total = float(bid.get("contract_value") or bid.get("bid_amount") or 0)
    label = bid_costing.revision_label(dict(bid))
    contact_name = bid.get("contact_name") or "there"
    subject = (f"Bid #{bid_id} — {bid.get('name') or 'Your Project'} — "
               f"Scope, Pricing & Agreement for Signature")
    body = (
        f"Hi {contact_name.split()[0] if contact_name else 'there'},\n\n"
        f"{company()['name']} has prepared the bid package for "
        f"{bid.get('name') or 'your project'} at {bid.get('location') or 'the property'}.\n\n"
        f"Bid #{bid_id} — {label}\n"
        f"Contract total: ${total:,.2f}\n\n"
        "Attached: Scope of Work, Itemized Pricing, and the Renovation Agreement.\n\n"
        "How to review and sign — it takes about two minutes:\n"
        f"  1. Read the attached documents.\n"
        f"  2. Open this private link to sign: {sign_link}\n"
        "  3. Type your full name, draw your signature, tick the acceptance box, and press Sign.\n"
        "  4. You will receive a signed copy and your client portal login straight away.\n\n"
        f"The signing link expires on {when}. If it has expired, call or text "
        f"{company()['phone']} and we will send a new one.\n\n"
        f"— {company()['name']}\n{company()['phone']}\n{company()['email']}\n"
    )

    # Send the email
    try:
        cfg = documents_service.smtp_config_from_env()
        ok = await documents_service.send_email(
            cfg, recipient, subject, body, attachments=attachments)
        if not ok:
            raise HTTPException(status_code=502, detail="Email send failed")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Email send failed: {e}")

    # Log the send
    try:
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body, lead_id) "
                "VALUES ('outbound', 'email', %s, %s, %s, NULL);",
                (cfg.get("SMTP_FROM") or "", recipient, body[:4000]))
        db.commit()
    except Exception:
        db.rollback()

    return RedirectResponse(
        url=f"/bids/{bid_id}?contractor_sent={urllib.parse.quote(recipient)}",
        status_code=status.HTTP_303_SEE_OTHER)


@app.get("/api/bids/sources")
async def bid_sources_api(request: Request, db=Depends(get_db)):
    """Which external bid sources are wired and which env vars each needs.

    Admin only, and it reports configuration state rather than values -- never
    echoes a token back out.
    """
    require_admin(request)
    # Same date/datetime serialisation trap as /api/bids: recent_pulls carries
    # started_at/finished_at as datetime objects.
    from fastapi.encoders import jsonable_encoder
    return JSONResponse(content=jsonable_encoder({
        "sources": bid_sources.source_status(),
        "recent": bid_opportunities.recent_pulls(db, _BID_COMPANY),
    }))


@app.post("/api/bids/pull")
async def bid_pull(request: Request, source: str = Form("json_feed"), db=Depends(get_db)):
    """Pull solicitations from an external source into bid_opportunities.

    Admin only. This is the button on /bids. Everything is logged to
    bid_pull_runs whether it succeeds or fails, so a failed pull shows you why
    instead of silently leaving the board stale.
    """
    require_admin(request)
    run_id = bid_opportunities.start_pull(db, source, _BID_COMPANY)
    try:
        rows = bid_sources.pull(source, user_email=_owner_email())
    except Exception as e:
        bid_opportunities.finish_pull(db, run_id, ok=False, error=str(e))
        return JSONResponse(content={"ok": False, "source": source,
                                     "detail": str(e)}, status_code=502)
    result = bid_opportunities.upsert_pulled(db, rows, _BID_COMPANY)
    detail = None
    if result["errors"]:
        detail = f"{len(result['errors'])} row(s) rejected; see the log."
    bid_opportunities.finish_pull(
        db, run_id, fetched=len(rows), created=result["created"],
        updated=result["updated"], ok=True, error=detail)
    try:
        bid_housekeeping.run_once(db)
    except Exception as exc:  # noqa: BLE001
        logger.warning("bid housekeeping after pull skipped: %s", exc)
    return JSONResponse(content={"ok": True, "source": source, **result})


@app.post("/api/bids/ingest")
async def bid_ingest(request: Request, text: str = Form(""), db=Depends(get_db)):
    """Turn pasted text into board rows. Admin only.

    The zero-configuration path, so the button does something without any
    external API wired up. Accepts a CSV/TSV export from a bid system, or the
    text of a solicitation email. Blank lines separate records.

    Writes through upsert_pulled, so it cannot overwrite a status and
    cannot duplicate one it already holds.
    """
    require_admin(request)
    if not text or not text.strip():
        return JSONResponse(content={"ok": False, "detail": "Nothing pasted."}, status_code=400)
    if len(text) > 400_000:
        return JSONResponse(content={"ok": False, "detail": "That is too large to paste."},
                            status_code=400)
    try:
        rows, note = bid_sources.parse_pasted(text)
    except Exception as e:
        return JSONResponse(content={"ok": False, "detail": f"Could not read that: {e}"},
                            status_code=400)
    if not rows:
        return JSONResponse(content={"ok": False, "detail": note or "Nothing readable in that."},
                            status_code=400)
    run_id = bid_opportunities.start_pull(db, "paste", _BID_COMPANY)
    result = bid_opportunities.upsert_pulled(db, rows, _BID_COMPANY)
    try:
        bid_opportunities.deduplicate_bids(db, _BID_COMPANY)
    except Exception as e:
        print(f"⚠️ bid dedup after ingest failed: {e}", flush=True)
    detail = None if not result["errors"] else f"{len(result['errors'])} rejected."
    bid_opportunities.finish_pull(db, run_id, fetched=len(rows), created=result["created"],
                                  updated=result["updated"], ok=True, error=detail)
    try:
        bid_housekeeping.run_once(db)
    except Exception as exc:  # noqa: BLE001
        logger.warning("bid housekeeping after ingest skipped: %s", exc)
    return JSONResponse(content={"ok": True, "note": note, **result})


@app.post("/api/bids/deduplicate")
async def bids_deduplicate(request: Request, db=Depends(get_db)):
    require_admin(request)
    try:
        bid_opportunities.ensure_schema(db)
        res = bid_opportunities.deduplicate_bids(db, _BID_COMPANY)
    except Exception as e:
        return JSONResponse(content={"ok": False, "error": str(e)}, status_code=500)
    return JSONResponse(content={"ok": True, **res})


@app.get("/bids", response_class=HTMLResponse)
async def bids_page(request: Request, status: str = "", page: int = 1, db=Depends(get_db)):
    require_admin(request)
    # 200 cards is ~800 KB instead of ~4 MB unbounded, and 200 is far more than
    # anyone scrolls before filtering by status.
    page_size = 200
    page = max(1, int(page or 1))
    archived = (request.query_params.get("archived") or "").strip().lower() in (
        "1", "true", "yes", "on")

    # Retire work that can no longer be bid. Gated by BID_EXPIRY_AUTO so a
    # deploy cannot rewrite the board before the owner has approved it.
    try:
        bid_housekeeping.run_once(db)
    except Exception as exc:  # noqa: BLE001
        logger.warning("bid housekeeping skipped: %s", exc)

    total = bid_opportunities.count_bids(db, _BID_COMPANY, status,
                                         include_archived=archived,
                                         exclude_terminal=not status and not archived)
    rows = bid_opportunities.list_bids(db, _BID_COMPANY, status,
                                       limit=page_size, offset=(page - 1) * page_size,
                                       include_archived=archived,
                                       exclude_terminal=not status and not archived)
    archived_count = (bid_opportunities.count_bids(db, _BID_COMPANY, "", include_archived=True)
                      - bid_opportunities.count_bids(db, _BID_COMPANY, ""))
    # Only submitted work that has gone quiet needs a chase.
    aging = [] if archived else bid_opportunities.aging_submitted(
        db, _BID_COMPANY, bid_housekeeping.reminder_days())
    outcome_signals = bid_outcome_detect.latest_for_bids(
        db, _BID_COMPANY, [b["id"] for b in aging])
    followup_drafts = {
        b["id"]: bid_followup.draft(dict(b), company())
        for b in aging
        if b.get("contact_email") and not outcome_signals.get(b["id"])
    }
    pulls = bid_opportunities.recent_pulls(db, _BID_COMPANY, 6)
    # "New" means first seen in the most recent pull. No pulls yet means nothing
    # is new, which is right: a hand-entered bid did not arrive from a source.
    # "New" means first seen in the most recent pull. Default to the epoch
    # rather than None: pulls_since is compared against first_seen_at in the
    # template, and a None there raises TypeError and 500s the whole board the
    # moment a bid exists but no successful pull has run yet -- which is exactly
    # the state a webhook-only setup starts in.
    pulls_since = next((p["started_at"] for p in pulls if p.get("ok")),
                       datetime(1970, 1, 1, tzinfo=timezone.utc))
    return templates.TemplateResponse(
        request=request, name="bids.html",
        context={
            "rows": rows,
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": max(1, (total + page_size - 1) // page_size),
            "shown_from": (page - 1) * page_size + 1 if rows else 0,
            "shown_to": (page - 1) * page_size + len(rows),
            "statuses": bid_opportunities.STATUSES,
            "roles": bid_opportunities.ROLES,
            "sel": status,
            "today": date.today(),
            "stats": bid_opportunities.stats(db, _BID_COMPANY),
            "sources": bid_sources.source_status(),
            "pulls": pulls,
            "pulls_since": pulls_since,
            "archived": archived,
            "archived_count": archived_count,
            "aging": aging,
            "outcome_signals": outcome_signals,
            "followup_drafts": followup_drafts,
            "reminder_days": bid_housekeeping.reminder_days(),
            # BuildingConnected is the source that matters: configured means the
            # APS app vars exist; connected means the owner has completed the
            # Autodesk sign-in and a token is stored for them.
            "bc_configured": autodesk_oauth.configured(),
            "bc_connected": bool(autodesk_oauth.get_tokens(_owner_email())) if autodesk_oauth.configured() else False,
        },
    )


# --- Website lead webhook (for external sites/forms) -------------------------
@app.post("/api/webhooks/tidy/{token}")
async def tidy_webhook_receiver(token: str, request: Request, db=Depends(get_db)):
    """Tidy job events, for the construction side of a turnover.

    Same receiver as the Broom app, deliberately duplicated rather than shared:
    the two companies are separate deploys with separate databases, and
    AGENTS.md forbids a dependency between the repos.

    The path token is the authentication -- Tidy sends unauthenticated POSTs, so
    there is no signature to check. Unset TIDY_WEBHOOK_TOKEN means this 404s.
    """
    import tidy_webhook

    if not tidy_webhook.token_ok(token):
        raise HTTPException(status_code=404, detail="Not found")
    raw = await request.body()
    try:
        payload = json.loads(raw or b"{}")
    except ValueError:
        return JSONResponse({"ok": True, "stored": False, "why": "not json"})
    if not isinstance(payload, dict):
        return JSONResponse({"ok": True, "stored": False, "why": "not an object"})
    try:
        result = tidy_webhook.record(db, payload)
    except Exception as exc:
        print(f"[tidy-webhook] store failed: {exc}", flush=True)
        return JSONResponse({"ok": True, "stored": False})
    print(f"[tidy-webhook] {result}", flush=True)
    return JSONResponse(result)


@app.post("/api/webhooks/leads")
async def website_lead_webhook(request: Request, db=Depends(get_db)):
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    
    name = data.get("name") or data.get("full_name") or ""
    phone = data.get("phone") or ""
    email = data.get("email") or ""
    project_type = data.get("project_type") or data.get("service") or ""
    address = data.get("address") or ""
    description = data.get("description") or data.get("message") or data.get("notes") or ""
    source = data.get("source") or "website_webhook"
    
    if not name:
        raise HTTPException(status_code=400, detail="Name is required")
    
    try:
        res = lead_intake.intake_lead(
            db, company="construction", source=source, name=name, phone=phone,
            email=(email or "").strip(), address=address, description=description,
            project_type=project_type,
            extra=data,
        )
        lead_id = res["lead_id"]
        created = res.get("created", True)
        
        if created:
            try:
                auto_reply.notify_owner_email(
                    "construction", lead_id=lead_id, name=name, phone=phone,
                    email=(email or "").strip(), service=(project_type or ""), address=address,
                    budget=data.get("budget", ""), timeline=data.get("timeline", ""),
                    message=description, source=source,
                )
            except Exception as e:
                print(f"⚠️ webhook lead owner notify failed: {e}", flush=True)
            try:
                auto_reply.auto_reply_to_lead(
                    db, "construction", name=name, phone=phone, email=(email or "").strip(),
                    service=(project_type or ""), address=address,
                    budget=data.get("budget", ""), timeline=data.get("timeline", ""),
                    message=description, source=source, lead_id=lead_id,
                )
            except Exception as e:
                print(f"⚠️ webhook lead auto-reply failed: {e}", flush=True)
            try:
                _follow_up_new_lead(lead_id)
            except Exception as e:
                print(f"⚠️ webhook lead follow-up failed: {e}", flush=True)
            try:
                await asyncio.to_thread(lead_pipeline.on_lead_created, db, lead_id)
            except Exception as e:
                print(f"⚠️ webhook lead cascade failed: {e}", flush=True)
            await asyncio.to_thread(zoho_sync.after_intake, db, lead_id)
        
        return JSONResponse(content={"status": "success", "lead_id": lead_id, "created": created})
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# --- Zoho CRM webhook (for updates from Zoho) ---------------------------------
@app.post("/api/webhooks/zoho")
async def zoho_webhook(request: Request, db=Depends(get_db)):
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    
    # Zoho can send lead updates in different formats
    # This is a basic receiver - can be expanded based on actual Zoho webhook format
    print(f"📥 Zoho webhook received: {json.dumps(data)[:200]}", flush=True)
    return JSONResponse(content={"status": "received"})


# --- Inbound bid webhook ----------------------------------------------------
# Auth is HMAC-SHA256 over the raw body, sent as X-Bids-Signature. Unconfigured
# means the endpoint is closed, not open -- it returns 503 rather than accepting
# unsigned posts. Nothing here writes to `leads`, so no lead outreach can fire.
@app.post("/api/webhooks/bids")
async def bids_webhook(request: Request, db=Depends(get_db)):
    if not bid_opportunities.webhook_enabled():
        raise HTTPException(status_code=503, detail="Bid webhook not configured")

    raw = (await request.body()).decode("utf-8", errors="replace")
    sig = request.headers.get("X-Bids-Signature", "")
    if not bid_opportunities.verify_signature(raw, sig):
        raise HTTPException(status_code=401, detail="Bad signature")

    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Body must be valid JSON")

    # A single post may carry one object or a batch under "bids".
    items = payload.get("bids") if isinstance(payload, dict) and isinstance(payload.get("bids"), list) else [payload]

    results, rejected, errors = [], [], []
    for item in items[:100]:
        try:
            r = bid_opportunities.upsert_from_webhook(db, item, _BID_COMPANY)
        except Exception as e:
            errors.append(str(e))
            continue
        # upsert reports validation failures as a normal return, so they have to be
        # split out here -- otherwise a payload with no name counts as a success and
        # the sender gets a 200 for something that was thrown away.
        if r.get("error"):
            rejected.append({"error": r["error"], "name": (item or {}).get("name")})
        else:
            results.append(r)

    created = sum(1 for r in results if r.get("created"))
    updated = len(results) - created
    print(f"🪝 bid webhook: {created} new, {updated} updated, "
          f"{len(rejected)} rejected, {len(errors)} errors", flush=True)

    # 200 only when at least one row actually landed.
    status = 200 if results else (422 if rejected or errors else 400)
    return JSONResponse(
        content={
            "received": len(items),
            "created": created,
            "updated": updated,
            "results": results,
            "rejected": rejected,
            "errors": errors,
        },
        status_code=status,
    )


# Helper the sender uses to sign. Not mounted -- run it locally against the secret.
@app.get("/api/webhooks/bids/health")
async def bids_webhook_health(request: Request):
    return JSONResponse(content={
        "configured": bid_opportunities.webhook_enabled(),
        "endpoint": "/api/webhooks/bids",
        "signature_header": "X-Bids-Signature",
        "algorithm": "HMAC-SHA256 over the raw request body, hex digest",
        "accepts": sorted(bid_opportunities._WEBHOOK_FIELDS),
        "notes": "Idempotent on (reference, trade). status is not overwritten on update.",
    })


# --- Projects (active jobs for the crew) ------------------------------------
PROJECT_STATUSES = ["planned", "active", "on_hold", "completed", "cancelled"]


@app.get("/projects", response_class=HTMLResponse)
async def projects_page(request: Request, status_filter: str = "", lead_id: int = 0,
                        project_id: int = 0,
                        db=Depends(get_db)):
    require_admin(request)
    where, params = [], []
    if status_filter:
        where.append("p.status = %s")
        params.append(status_filter)
    if project_id:
        where.append("p.id = %s")
        params.append(project_id)
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    with db.cursor() as cur:
        cur.execute(f"""
            SELECT p.*, l.name AS lead_name,
                   COALESCE((SELECT string_agg(c.name, ', ' ORDER BY c.name)
                             FROM project_assignments pa JOIN crew c ON c.id = pa.crew_id
                             WHERE pa.project_id = p.id), '') AS crew_names,
                   (SELECT COUNT(*) FROM project_assignments pa2 WHERE pa2.project_id = p.id) AS crew_count,
                   (SELECT COUNT(*) FROM job_photos ph WHERE ph.project_id = p.id) AS photo_count
            FROM projects p LEFT JOIN leads l ON l.id = p.lead_id
            {clause} ORDER BY p.start_date NULLS LAST, p.created_at DESC LIMIT 300;
        """, tuple(params))
        projects = cur.fetchall()
        cur.execute("SELECT id, name FROM crew ORDER BY name;")
        crew_rows = cur.fetchall()
        cur.execute("SELECT id, name, phone, address, project_type, description, status FROM leads WHERE company = 'construction' ORDER BY created_at DESC LIMIT 25;")
        lead_rows = cur.fetchall()
        selected_lead = next((row for row in lead_rows if row["id"] == lead_id), None)
        if lead_id and not selected_lead:
            cur.execute(
                "SELECT id, name, phone, address, project_type, description, status FROM leads "
                "WHERE id = %s AND company = 'construction';",
                (lead_id,),
            )
            selected_lead = cur.fetchone()
            if selected_lead:
                lead_rows.insert(0, selected_lead)
    return templates.TemplateResponse(request=request, name="projects.html", context={
        "user": {"email": require_auth(request)[1]},
        "projects": projects, "crew": crew_rows, "leads": lead_rows,
        "selected_lead": selected_lead,
        "statuses": PROJECT_STATUSES, "active_status": status_filter,
    })


@app.post("/api/projects")
async def project_create(request: Request, name: str = Form(""), lead_id: str = Form(""), address: str = Form(""),
                         summary: str = Form(""), db=Depends(get_db)):
    require_admin(request)
    lead_pk = None
    with db.cursor() as cur:
        if lead_id:
            try:
                lead_pk = int(lead_id)
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid lead ID")
            cur.execute(
                "SELECT name, address, project_type, description FROM leads "
                "WHERE id = %s AND company = 'construction';",
                (lead_pk,),
            )
            lead = cur.fetchone()
            if not lead:
                raise HTTPException(status_code=404, detail="Construction lead not found")
            name = name or f"{lead['project_type'] or 'Project'} — {lead['name']}"
            address = address or lead["address"] or ""
            summary = summary or lead["description"] or ""
        cur.execute(
            "INSERT INTO projects (lead_id, name, address, summary, status) VALUES (%s,%s,%s,%s,'planned') RETURNING id;",
            (lead_pk, name or "Untitled project", address, summary),
        )
        pid = cur.fetchone()["id"]
        db.commit()
    return RedirectResponse(
        url=f"/projects?project_id={pid}#project-{pid}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@app.post("/api/projects/{project_id}/update")
async def project_update(request: Request, project_id: int, db=Depends(get_db),
                         name: str = Form(""), address: str = Form(""), summary: str = Form(""),
                         status_val: str = Form("planned"), start_date: str = Form(""),
                         end_date: str = Form(""), notes: str = Form("")):
    require_admin(request)
    if status_val not in PROJECT_STATUSES:
        raise HTTPException(status_code=400, detail="Unknown status")
    with db.cursor() as cur:
        cur.execute(
            "UPDATE projects SET name=%s, address=%s, summary=%s, status=%s, "
            "start_date=%s, end_date=%s, notes=%s WHERE id=%s RETURNING lead_id;",
            (name, address, summary, status_val, start_date or None, end_date or None, notes, project_id),
        )
        project = cur.fetchone()
        if project and project.get("lead_id") and status_val in ("active", "completed"):
            # A started or finished project is a converted lead. Writing the
            # legacy 'in_progress'/'completed' strings here forced the lifecycle
            # to translate them on every read and left the lead funnel showing
            # a stage that no longer exists in the vocabulary.
            cur.execute(
                "UPDATE leads SET status = 'won' WHERE id = %s AND company = 'construction';",
                (project["lead_id"],),
            )
        db.commit()
    return RedirectResponse(url=request.headers.get("referer") or "/projects", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/projects/{project_id}/assign")
async def project_assign(request: Request, project_id: int, crew_id: int = Form(...), db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO project_assignments (project_id, crew_id) VALUES (%s,%s) ON CONFLICT DO NOTHING;",
            (project_id, crew_id),
        )
        db.commit()
    return RedirectResponse(url=request.headers.get("referer") or "/projects", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/projects/{project_id}/unassign")
async def project_unassign(request: Request, project_id: int, crew_id: int = Form(...), db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("DELETE FROM project_assignments WHERE project_id=%s AND crew_id=%s;", (project_id, crew_id))
        db.commit()
    return RedirectResponse(url=request.headers.get("referer") or "/projects", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/projects/{project_id}/delete")
async def project_delete(project_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("DELETE FROM projects WHERE id=%s;", (project_id,))
        db.commit()
    return RedirectResponse(url="/projects?ok=deleted", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/projects/{project_id}/generate-contract")
async def project_generate_contract(project_id: int, request: Request, db=Depends(get_db)):
    """Generate SOW + Contract, email to client with signing link, provision portal.

    This is the universal onboarding trigger for projects. It works for:
    - Converted leads (project linked to a lead)
    - Active projects without a bid
    - Re-sending to existing projects

    The flow: generate docs → create signing link → email client → provision portal.
    All guardrails (suppression, caps) are enforced by the underlying services.
    """
    require_admin(request)
    with db.cursor() as cur:
        cur.execute(
            "SELECT p.*, l.name AS lead_name, l.email AS lead_email, l.phone AS lead_phone, "
            "l.project_type, l.description AS lead_description "
            "FROM projects p LEFT JOIN leads l ON l.id = p.lead_id "
            "WHERE p.id = %s;",
            (project_id,),
        )
        project = cur.fetchone()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    # Build the normalized job dict
    lead = {
        "name": project.get("lead_name") or "",
        "email": project.get("lead_email") or "",
        "phone": project.get("lead_phone") or "",
        "project_type": project.get("project_type") or "",
        "description": project.get("lead_description") or "",
        "address": project.get("address") or "",
    }
    job = job_documents._build_job_dict_from_project(dict(project), lead)

    # For projects, we don't have bid_costs. Use an empty cost list.
    # The contract will use the project's contract_value or bid_amount as the total.
    costs = []

    # Photos from the project
    photos = []
    try:
        photos = [p for p, _ in _project_photo_paths(db, project_id)]
    except Exception:
        pass

    try:
        result = job_documents.full_onboarding_flow(db, job, costs, photos)
    except Exception as exc:
        logger.warning("[projects] onboarding flow failed for project %s: %s", project_id, exc)
        return RedirectResponse(
            url=f"/projects?project_id={project_id}&error=" + urllib.parse.quote(
                f"Onboarding failed: {exc}"[:200]),
            status_code=status.HTTP_303_SEE_OTHER,
        )

    if result.get("errors"):
        error_msg = "; ".join(result["errors"][:3])
        return RedirectResponse(
            url=f"/projects?project_id={project_id}&error=" + urllib.parse.quote(error_msg[:200]),
            status_code=status.HTTP_303_SEE_OTHER,
        )

    notice_parts = []
    if result.get("email_sent"):
        notice_parts.append(f"Contract emailed to {job.get('contact_email')}")
    if result.get("signing_link"):
        notice_parts.append("signing link created")
    if result.get("portal_created"):
        notice_parts.append(f"portal account created for {result.get('portal_email')}")

    notice = " · ".join(notice_parts) if notice_parts else "Onboarding completed"
    return RedirectResponse(
        url=f"/projects?project_id={project_id}&onboarding=" + urllib.parse.quote(notice),
        status_code=status.HTTP_303_SEE_OTHER,
    )


# --- Back-log ---------------------------------------------------------------
# Record work that already happened (before the app existed) with its real
# date, so the lead pipeline and payment history reflect reality.
BACKLOG_PROJECT_STATUS = {"deposit": "planned", "in_progress": "active", "completed": "completed"}


def _backlog_when(value: str) -> datetime:
    try:
        d = date.fromisoformat((value or "").strip())
    except ValueError:
        d = date.today()
    return datetime(d.year, d.month, d.day, 12, 0, tzinfo=APP_TZ)


def _backlog_cents(value: str) -> int:
    try:
        return max(0, int(round(float(value) * 100)))
    except (TypeError, ValueError):
        return 0


@app.get("/backlog", response_class=HTMLResponse)
async def backlog_page(request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute(
            "SELECT id, name, address, project_type, status, estimate_low_cents, "
            "estimate_high_cents, created_at FROM leads WHERE source = 'backlog' AND company = 'construction' "
            "ORDER BY created_at DESC LIMIT 100;"
        )
        entries = cur.fetchall()
        cur.execute(
            "SELECT COUNT(*) AS jobs, COALESCE(SUM(estimate_high_cents), 0) AS pipeline "
            "FROM leads WHERE source = 'backlog' AND company = 'construction';"
        )
        totals = cur.fetchone()
        cur.execute(
            "SELECT COALESCE(SUM(p.amount_cents), 0) AS collected FROM payments p "
            "JOIN leads l ON l.id = p.lead_id WHERE l.source = 'backlog' AND l.company = 'construction';"
        )
        collected = cur.fetchone()["collected"]
    return templates.TemplateResponse(
        request=request, name="backlog.html",
        context={
            "entries": entries, "totals": totals, "collected": collected,
            "statuses": BACKLOG_STATUSES, "today": date.today().isoformat(),
            "project_types": INSTANT_PROJECT_TYPES,
        },
    )


@app.post("/api/backlog")
async def backlog_create(
    request: Request,
    entry_date: str = Form(""),
    name: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    project_type: str = Form(""),
    address: str = Form(""),
    description: str = Form(""),
    low_dollars: str = Form(""),
    high_dollars: str = Form(""),
    status_val: str = Form("completed"),
    paid_dollars: str = Form(""),
    db=Depends(get_db),
):
    require_admin(request)
    when = _backlog_when(entry_date)
    lead_status = status_val if status_val in BACKLOG_STATUSES else "completed"
    low_cents, high_cents = _backlog_cents(low_dollars), _backlog_cents(high_dollars)
    paid_cents = _backlog_cents(paid_dollars)
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO leads (name, phone, email, project_type, address, description, source, "
            "status, estimate_low_cents, estimate_high_cents, created_at, company) "
            "VALUES (%s,%s,%s,%s,%s,%s,'backlog',%s,%s,%s,%s,'construction') RETURNING id;",
            (name or "Back-logged job", phone or "", email, project_type, address, description,
             lead_status, low_cents or None, high_cents or None, when),
        )
        lead_id = cur.fetchone()["id"]
        project_status = BACKLOG_PROJECT_STATUS.get(lead_status)
        if project_status:
            cur.execute(
                "INSERT INTO projects (lead_id, name, address, summary, start_date, status, created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s);",
                (lead_id, f"{project_type or 'Project'} — {name or 'Back-logged job'}", address,
                 description, when.date(), project_status, when),
            )
        if paid_cents > 0:
            cur.execute(
                "INSERT INTO payments (lead_id, amount_cents, status, created_at, company) "
                "VALUES (%s,%s,'paid',%s,'construction') RETURNING id;",
                (lead_id, paid_cents, when),
            )
            payment_id = cur.fetchone()["id"]
        else:
            payment_id = None
        db.commit()
    # Post the deposit to the ledger after the application write committed,
    # so a books failure never rolls back the real payment row.
    if payment_id:
        try:
            ledger_sync.ensure_schema(db)
            ledger_sync.sync_deposit(db, payment_id, "construction")
        except Exception as e:
            print(f"[backlog] ledger sync failed for payment {payment_id}: {e}", flush=True)
    return RedirectResponse(url="/backlog?ok=added", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/backlog/{lead_id}/delete")
async def backlog_delete(lead_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    # Reverse any ledger entry posted for this lead's payment before deleting
    # the row, so the cash received comes off the books with the deletion.
    with db.cursor() as cur:
        cur.execute("SELECT id FROM payments WHERE lead_id=%s;", (lead_id,))
        payment_ids = [r["id"] for r in cur.fetchall()]
        cur.execute("DELETE FROM payments WHERE lead_id=%s;", (lead_id,))
        cur.execute("DELETE FROM projects WHERE lead_id=%s;", (lead_id,))
        cur.execute("DELETE FROM leads WHERE id=%s AND source='backlog';", (lead_id,))
        db.commit()
    for pid in payment_ids:
        try:
            ledger_sync.ensure_schema(db)
            # Reverse via the deposit source_id we keyed on (payment-{id}).
            if ledger._table_exists(db, "ledger_entries"):
                with db.cursor() as cur:
                    cur.execute(
                        "SELECT id FROM ledger_entries "
                        "WHERE company = 'construction' AND source_type = 'deposit' "
                        "  AND source_id = %s", (f"payment-{pid}",))
                    entry = cur.fetchone()
                if entry:
                    ledger.reverse_entry(db, entry["id"],
                                         memo=f"Backlog entry {lead_id} deleted")
        except Exception as e:
            print(f"[backlog] ledger reversal failed for payment {pid}: {e}", flush=True)
    return RedirectResponse(url="/backlog?ok=deleted", status_code=status.HTTP_303_SEE_OTHER)


# --- Crew admin -------------------------------------------------------------
CREW_ROLES = ["owner", "foreman", "carpenter", "framer", "laborer", "electrician", "plumber", "painter", "finisher", "grunt"]
CREW_PAY_TYPES = ["hourly", "salary", "1099"]


@app.get("/crew/admin", response_class=HTMLResponse)
async def crew_admin_page(request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM crew ORDER BY is_active DESC, name;")
        crew = cur.fetchall()
    return templates.TemplateResponse(request=request, name="crew_admin.html", context={
        "user": {"email": require_auth(request)[1]},
        "crew": crew, "roles": CREW_ROLES, "pay_types": CREW_PAY_TYPES,
    })


@app.get("/crew/access", response_class=HTMLResponse)
async def crew_access_page(request: Request, db=Depends(get_db)):
    require_admin(request)
    return templates.TemplateResponse(request=request, name="crew_access.html", context={
        "user": {"email": require_auth(request)[1]},
        "saved": request.query_params.get("saved"),
        "features": _crew_features(db),
        "catalog": auth_service.CREW_FEATURES,
        "bulletin": _get_setting(db, BULLETIN_KEY, ""),
    })


@app.post("/api/crew/access")
async def crew_access_save(request: Request, db=Depends(get_db)):
    require_admin(request)
    form = await request.form()
    features = dict(auth_service.DEFAULT_CREW_FEATURES)
    for key in features:
        features[key] = (form.get(f"feature_{key}") == "on")
    _set_setting(db, CREW_PERMS_KEY, json.dumps(features))
    _set_setting(db, BULLETIN_KEY, (str(form.get("bulletin") or "")).strip()[:500])
    return RedirectResponse(url="/crew/access?saved=1", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/crew/admin/training", response_class=HTMLResponse)
async def crew_training_report(request: Request, db=Depends(get_db)):
    require_admin(request)
    tests = training_service.ALL_TRAININGS
    with db.cursor() as cur:
        cur.execute("SELECT id, name, role, is_active FROM crew ORDER BY is_active DESC, name;")
        crew = cur.fetchall()
        cur.execute(
            "SELECT worker_id, test_slug, ROUND(100.0 * score / NULLIF(total, 0)) AS pct, passed, created_at "
            "FROM worker_quiz_results ORDER BY created_at DESC;"
        )
        results = cur.fetchall()
    crew_ids = [c["id"] for c in crew]
    best = {}  # (worker_id, test_slug) -> best percent
    ever_passed = {}  # (worker_id, test_slug) -> True
    for r in results:
        if r["worker_id"] not in crew_ids:
            continue
        key = (r["worker_id"], r["test_slug"] or "osha")
        best[key] = max(best.get(key, 0), r["pct"] or 0)
        if r["passed"]:
            ever_passed[key] = True
    matrix = []
    for c in crew:
        done = []
        for t in tests:
            key = (c["id"], t["slug"])
            done.append({
                "slug": t["slug"], "title": t["title"],
                "best": best.get(key),
                "passed": bool(ever_passed.get(key)),
            })
        matrix.append({"crew": {"id": c["id"], "name": c["name"], "role": c["role"], "is_active": c["is_active"]}, "tests": done})
    return templates.TemplateResponse(request=request, name="crew_training_report.html", context={
        "user": {"email": require_auth(request)[1]},
        "crew": crew, "tests": tests, "matrix": matrix,
    })


@app.post("/api/crew/training/remind")
async def crew_training_remind(request: Request, crew_id: str = Form(""), db=Depends(get_db)):
    require_admin(request)
    tools = build_tool_handlers(db, stripe_svc)
    try:
        cid = int(crew_id or 0)
    except (TypeError, ValueError):
        cid = 0
    result = tools["remind_crew_training"](crew_id=cid)
    return JSONResponse(result)


@app.post("/api/crew")
async def crew_create(request: Request, name: str = Form(...), phone: str = Form(""), email: str = Form(""),
                      role: str = Form("laborer"), pay_type: str = Form("hourly"), pay_rate: str = Form("0"),
                      pin: str = Form(""), db=Depends(get_db)):
    require_admin(request)
    pin_hash = None
    if pin.strip():
        if not (4 <= len(pin.strip()) <= 6 and pin.strip().isdigit()):
            raise HTTPException(status_code=400, detail="PIN must be 4-6 digits")
        pin_hash = _hash_pin(pin.strip())
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO crew (name, phone, email, role, pay_type, pay_rate, pin_hash) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id;",
            (name, phone, email, role, pay_type, pay_rate or 0, pin_hash),
        )
        pid = cur.fetchone()["id"]
        db.commit()
    return RedirectResponse(url=f"/crew/admin?ok=added+%23{pid}", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/crew/{crew_id}/update")
async def crew_update(crew_id: int, request: Request, db=Depends(get_db),
                      role: str = Form("laborer"), pay_type: str = Form("hourly"), pay_rate: str = Form("0"),
                      is_active: str = Form(""), name: str = Form(""), phone: str = Form("")):
    require_admin(request)
    name = (name or "").strip()
    phone = (phone or "").strip()
    with db.cursor() as cur:
        if phone:
            digits = "".join(ch for ch in phone if ch.isdigit())
            cur.execute("SELECT id FROM crew WHERE REGEXP_REPLACE(phone, '[^0-9]', '', 'g') = %s AND id <> %s AND is_active = TRUE;",
                        (digits, crew_id))
            if cur.fetchone():
                return RedirectResponse(url="/crew/admin?error=That+phone+number+is+already+on+another+active+crew+member",
                                        status_code=status.HTTP_303_SEE_OTHER)
        cur.execute(
            "UPDATE crew SET role=%s, pay_type=%s, pay_rate=%s, is_active=%s, "
            "name = COALESCE(NULLIF(%s, ''), name), phone = COALESCE(NULLIF(%s, ''), phone) WHERE id=%s;",
            (role, pay_type, pay_rate or 0, is_active.lower() in ("on", "true", "1", "yes"), name, phone, crew_id),
        )
        db.commit()
    return RedirectResponse(url="/crew/admin?ok=saved", status_code=status.HTTP_303_SEE_OTHER)


# Registered BEFORE /api/crew/{crew_id}/pin — Starlette matches the first route,
# and {crew_id: int} would otherwise swallow "app" and 422 on a missing int.
@app.post("/api/crew/app/pin")
async def crew_app_pin(request: Request, db=Depends(get_db)):
    """Change the PIN from inside the installable app."""
    worker = require_worker(request, db=db)
    body = await request.json()
    current = (body.get("current_pin") or "").strip()
    pin = (body.get("new_pin") or "").strip()
    confirm = (body.get("confirm_pin") or pin).strip()
    with db.cursor() as cur:
        cur.execute("SELECT id, pin_hash FROM crew WHERE id = %s AND is_active = TRUE;",
                    (worker.get("id"),))
        row = cur.fetchone()
    if not row or not _verify_pin(current, row.get("pin_hash") or ""):
        return JSONResponse(status_code=403, content={"status": "error",
                            "message": "Current PIN is incorrect."})
    if pin != confirm:
        return JSONResponse(status_code=400, content={"status": "error",
                            "message": "The new PINs do not match."})
    if not _valid_pin(pin):
        return JSONResponse(status_code=400, content={"status": "error",
                            "message": "PIN must be 4-6 digits."})
    with db.cursor() as cur:
        cur.execute("UPDATE crew SET pin_hash = %s WHERE id = %s;",
                    (_hash_pin(pin), int(row["id"])))
        db.commit()
    return JSONResponse(content={"status": "ok", "message": "PIN updated."})


@app.post("/api/crew/{crew_id}/pin")
async def crew_pin(crew_id: int, request: Request, pin: str = Form(""), db=Depends(get_db)):
    require_admin(request)
    if not (4 <= len(pin.strip()) <= 6 and pin.strip().isdigit()):
        raise HTTPException(status_code=400, detail="PIN must be 4-6 digits")
    with db.cursor() as cur:
        cur.execute("UPDATE crew SET pin_hash=%s WHERE id=%s;", (_hash_pin(pin.strip()), crew_id))
        db.commit()
    return RedirectResponse(url="/crew/admin?ok=pin+updated", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/crew/{crew_id}/delete")
async def crew_delete(crew_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    # Timesheets, payroll lines and clock events reference crew with no cascade,
    # so a member with any history cannot be hard-deleted. Fall back to
    # deactivating and freeing the phone number so it can be re-added.
    try:
        with db.cursor() as cur:
            cur.execute("DELETE FROM crew_bank_accounts WHERE crew_id = %s;", (crew_id,))
            cur.execute("DELETE FROM crew WHERE id=%s;", (crew_id,))
            db.commit()
        return RedirectResponse(url="/crew/admin?ok=deleted", status_code=status.HTTP_303_SEE_OTHER)
    except Exception:
        db.rollback()
    with db.cursor() as cur:
        cur.execute("UPDATE crew SET is_active = FALSE, phone = phone || '-removed-' || id::text, "
                    "bank_status = 'none', bank_method = NULL WHERE id = %s;", (crew_id,))
        db.commit()
    return RedirectResponse(url="/crew/admin?ok=removed+(kept+for+payroll+history)", status_code=status.HTTP_303_SEE_OTHER)


# --- Worker portal ----------------------------------------------------------
@app.get("/crew", response_class=HTMLResponse)
async def crew_portal_index(request: Request):
    if current_worker(request):
        return RedirectResponse(url="/crew/dashboard", status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(request=request, name="crew_login.html", context={
        "error": request.query_params.get("error"),
    })


@app.post("/api/crew/login")
async def crew_login(request: Request, phone: str = Form(...), pin: str = Form(...), db=Depends(get_db)):
    digits = "".join(c for c in (phone or "") if c.isdigit())
    keys = (f"phone:{digits}", f"ip:{_client_ip(request)}")
    if login_throttle.locked(db, *keys):
        return RedirectResponse(url="/crew?error=Too+many+attempts.+Try+again+later.", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM crew WHERE REGEXP_REPLACE(phone, '[^0-9]', '', 'g') = %s AND is_active = TRUE;",
                    (digits,))
        row = cur.fetchone()
    if not row or not _verify_pin((pin or "").strip(), row["pin_hash"]):
        login_throttle.fail(db, *keys)
        return RedirectResponse(url="/crew?error=Invalid+phone+or+PIN", status_code=status.HTTP_303_SEE_OTHER)
    login_throttle.clear(db, *keys)
    return _worker_login_response(row)


@app.get("/crew/logout")
async def crew_logout():
    resp = RedirectResponse(url="/crew", status_code=status.HTTP_303_SEE_OTHER)
    resp.delete_cookie(WORKER_COOKIE)
    return resp


@app.get("/crew/dashboard", response_class=HTMLResponse)
async def crew_dashboard(request: Request, db=Depends(get_db)):
    worker = current_worker(request)
    if not worker:
        return RedirectResponse(url="/crew", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM crew WHERE id = %s;", (worker.get("id"),))
        crew_row = cur.fetchone()
        if not crew_row or not crew_row.get("is_active"):
            return RedirectResponse(url="/crew", status_code=status.HTTP_303_SEE_OTHER)
        cur.execute("""
            SELECT p.*, (SELECT COUNT(*) FROM job_photos ph WHERE ph.project_id = p.id) AS photo_count
            FROM project_assignments pa JOIN projects p ON p.id = pa.project_id
            WHERE pa.crew_id = %s AND p.status IN ('planned','active')
            ORDER BY p.start_date NULLS LAST, p.created_at;
        """, (worker.get("id"),))
        my_jobs = cur.fetchall()
        cur.execute("SELECT * FROM clock_events WHERE crew_id = %s AND punch_out_at IS NULL ORDER BY punch_in_at DESC LIMIT 1;",
                    (worker.get("id"),))
        open_punch = cur.fetchone()
        start = date.today() - timedelta(days=date.today().weekday())
        cur.execute("SELECT COALESCE(SUM(hours),0) AS h FROM timesheets WHERE crew_id = %s AND work_date >= %s;",
                    (worker.get("id"), start))
        week_hours = float(cur.fetchone()["h"] or 0)
        cur.execute("SELECT * FROM timesheets WHERE crew_id = %s ORDER BY work_date DESC, created_at DESC LIMIT 5;",
                    (worker.get("id"),))
        recent_sheets = cur.fetchall()
    return templates.TemplateResponse(request=request, name="crew_dashboard.html", context={
        "worker": crew_row, "jobs": my_jobs, "open_punch": open_punch,
        "week_hours": week_hours, "recent": recent_sheets,
    })


@app.get("/crew/jobs/{project_id}", response_class=HTMLResponse)
async def crew_job_detail(project_id: int, request: Request, db=Depends(get_db)):
    worker = current_worker(request)
    if not worker:
        return RedirectResponse(url="/crew", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("SELECT is_active FROM crew WHERE id = %s;", (worker.get("id"),))
        r = cur.fetchone()
        if not r or not r.get("is_active"):
            return RedirectResponse(url="/crew", status_code=status.HTTP_303_SEE_OTHER)
        cur.execute("SELECT * FROM projects WHERE id = %s;", (project_id,))
        job = cur.fetchone()
        cur.execute("""
            SELECT c.* FROM project_assignments pa JOIN crew c ON c.id = pa.crew_id
            WHERE pa.project_id = %s;
        """, (project_id,))
        crew_list = cur.fetchall()
        cur.execute("SELECT * FROM job_photos WHERE project_id = %s ORDER BY uploaded_at DESC;", (project_id,))
        photos = cur.fetchall()
        cur.execute("SELECT * FROM clock_events WHERE crew_id = %s AND project_id = %s AND punch_out_at IS NULL ORDER BY punch_in_at DESC LIMIT 1;",
                    (worker.get("id"), project_id))
        open_punch = cur.fetchone()
    return templates.TemplateResponse(request=request, name="crew_job.html", context={
        "worker": {"id": worker.get("id")}, "job": job, "crew": crew_list,
        "photos": photos, "open_punch": open_punch,
    })


@app.post("/api/crew/clock-in")
async def crew_clock_in(request: Request, project_id: int = Form(0), lat: str = Form(""), lng: str = Form(""), db=Depends(get_db)):
    worker = require_worker(request, db=db)
    _require_crew_feature(db, "timeclock")
    with db.cursor() as cur:
        cur.execute("SELECT * FROM crew WHERE id = %s;", (worker.get("id"),))
        crew_row = cur.fetchone()
    if not crew_row:
        raise HTTPException(status_code=401, detail="Worker not found")
    with db.cursor() as cur:
        cur.execute("SELECT id FROM clock_events WHERE crew_id = %s AND punch_out_at IS NULL;", (crew_row["id"],))
        if cur.fetchone():
            return RedirectResponse(url=request.headers.get("referer") or "/crew", status_code=status.HTTP_303_SEE_OTHER)
        cur.execute(
            "INSERT INTO clock_events (crew_id, project_id, punch_in_at, punch_in_lat, punch_in_lng) VALUES (%s,%s,NOW(),%s,%s);",
            (crew_row["id"], project_id or None, lat or None, lng or None),
        )
        db.commit()
    return RedirectResponse(url=request.headers.get("referer") or "/crew/dashboard", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/crew/clock-out")
async def crew_clock_out(request: Request, clock_id: int = Form(0), lat: str = Form(""), lng: str = Form(""), db=Depends(get_db)):
    worker = require_worker(request, db=db)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM crew WHERE id = %s;", (worker.get("id"),))
        crew_row = cur.fetchone()
    if not crew_row:
        raise HTTPException(status_code=401, detail="Worker not found")
    with db.cursor() as cur:
        clause = " AND id = %s" if clock_id else ""
        params = [crew_row["id"]]
        if clock_id:
            params.append(clock_id)
        cur.execute(f"SELECT * FROM clock_events WHERE crew_id = %s AND punch_out_at IS NULL{clause} ORDER BY punch_in_at DESC LIMIT 1;",
                    tuple(params))
        ev = cur.fetchone()
        if not ev:
            return RedirectResponse(url=request.headers.get("referer") or "/crew/dashboard", status_code=status.HTTP_303_SEE_OTHER)
        cur.execute("UPDATE clock_events SET punch_out_at = NOW(), punch_out_lat = %s, punch_out_lng = %s WHERE id = %s;",
                    (lat or None, lng or None, ev["id"]))
        db.commit()
        in_dt = ev["punch_in_at"]
        if in_dt:
            out_dt = datetime.now(APP_TZ)
            # Timesheet date/time must be in local (ET) time, not UTC — a punch
            # at 11pm UTC is 7pm ET and belongs on today's sheet, not tomorrow's.
            in_dt_local = in_dt.astimezone(APP_TZ) if in_dt.tzinfo else in_dt.replace(tzinfo=timezone.utc).astimezone(APP_TZ)
            hours = _punch_hours(in_dt, out_dt)
            # A forgotten punch-out can blow the total past a reasonable shift.
            # Cap at 24h so the timesheet stays honest and the owner notices.
            if hours > 24.0:
                print(f"⚠️ shift exceeded 24h for crew {crew_row['id']}: {hours:.2f}h (capped at 24.0)", flush=True)
                hours = 24.0
            if hours > 0:
                cur.execute(
                    "INSERT INTO timesheets (crew_id, project_id, work_date, start_time, end_time, hours, work_type, source, status) "
                    "VALUES (%s,%s,%s,%s,%s,%s,'regular','clock','submitted');",
                    (crew_row["id"], ev["project_id"], in_dt_local.date(), in_dt_local.strftime("%H:%M"),
                     out_dt.strftime("%H:%M"), hours),
                )
                db.commit()
    return RedirectResponse(url=request.headers.get("referer") or "/crew/dashboard", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/crew/hours")
async def crew_add_hours(request: Request, project_id: int = Form(0), work_date: str = Form(""), hours: str = Form(""),
                         work_type: str = Form("regular"), notes: str = Form(""), db=Depends(get_db)):
    worker = require_worker(request, db=db)
    # Crew hours come from clocking in and out. Only the owner adds time, from /payroll.
    return RedirectResponse(url="/crew/hours?error=Hours+come+from+clocking+in+and+out.+Ask+the+office+to+add+missed+time.",
                            status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM crew WHERE id = %s;", (worker.get("id"),))
        crew_row = cur.fetchone()
    if not crew_row:
        raise HTTPException(status_code=401, detail="Worker not found")
    try:
        hrs = float(hours)
    except (TypeError, ValueError):
        return RedirectResponse(url=request.headers.get("referer") or "/crew", status_code=status.HTTP_303_SEE_OTHER)
    if hrs <= 0 or hrs > 24:
        return RedirectResponse(url=request.headers.get("referer") or "/crew", status_code=status.HTTP_303_SEE_OTHER)
    wd = work_date or date.today().isoformat()
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO timesheets (crew_id, project_id, work_date, hours, work_type, source, status, notes) "
            "VALUES (%s,%s,%s,%s,%s,'manual','submitted',%s);",
            (crew_row["id"],  project_id or None, wd, hrs, work_type, notes),
        )
        db.commit()
    return RedirectResponse(url=request.headers.get("referer") or "/crew/hours", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/crew/hours/{sheet_id}/delete")
async def crew_delete_hours(sheet_id: int, request: Request, db=Depends(get_db)):
    worker = require_worker(request, db=db)
    with db.cursor() as cur:
        cur.execute("SELECT id FROM timesheets WHERE id = %s AND crew_id = %s AND status = 'submitted';",
                    (sheet_id, worker.get("id")))
        if cur.fetchone():
            cur.execute("DELETE FROM timesheets WHERE id = %s;", (sheet_id,))
            db.commit()
    return RedirectResponse(url=request.headers.get("referer") or "/crew/hours", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/crew/photo")
async def crew_photo_upload(request: Request, project_id: int = Form(0), caption: str = Form(""),
                            punchlist: str = Form(""), photo: UploadFile = Form(...), db=Depends(get_db)):
    worker = require_worker(request, db=db)
    _require_crew_feature(db, "photos")
    with db.cursor() as cur:
        cur.execute("SELECT id FROM crew WHERE id = %s;", (worker.get("id"),))
        if not cur.fetchone():
            raise HTTPException(status_code=401, detail="Worker not found")
    # Only allow photos on projects the worker is assigned to; unassigned
    # project_ids silently become None so the upload still lands.
    effective_project_id = project_id or None
    if effective_project_id:
        with db.cursor() as cur:
            cur.execute("SELECT 1 FROM project_assignments WHERE project_id = %s AND crew_id = %s;",
                        (effective_project_id, worker.get("id")))
            if not cur.fetchone():
                effective_project_id = None
    raw = await photo.read()
    if not raw:
        return RedirectResponse(url=request.headers.get("referer") or "/crew", status_code=status.HTTP_303_SEE_OTHER)
    ext = os.path.splitext(photo.filename or "")[1][:10] or ".jpg"
    fname = f"{uuid.uuid4().hex[:12]}{ext.lower()}"
    try:
        stored = photo_store.save(raw, fname)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO job_photos (project_id, crew_id, filename, caption, is_punchlist) VALUES (%s,%s,%s,%s,%s);",
            (effective_project_id, worker.get("id"), stored["key"], caption, punchlist.lower() in ("on", "true", "1")),
        )
        db.commit()
    return RedirectResponse(url=request.headers.get("referer") or "/crew/dashboard", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/crew/hours", response_class=HTMLResponse)
async def crew_hours_page(request: Request, db=Depends(get_db)):
    worker = current_worker(request)
    if not worker:
        return RedirectResponse(url="/crew", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM crew WHERE id = %s;", (worker.get("id"),))
        crew_row = cur.fetchone()
        if not crew_row or not crew_row.get("is_active"):
            return RedirectResponse(url="/crew", status_code=status.HTTP_303_SEE_OTHER)
        cur.execute("SELECT id, name FROM projects WHERE status IN ('planned','active');")
        jobs = cur.fetchall()
        cur.execute("""
            SELECT t.*, p.name AS project_name FROM timesheets t
            LEFT JOIN projects p ON p.id = t.project_id
            WHERE t.crew_id = %s ORDER BY t.work_date DESC, t.created_at DESC LIMIT 200;
        """, (worker.get("id"),))
        sheets = cur.fetchall()
    return templates.TemplateResponse(request=request, name="crew_hours.html", context={
        "worker": crew_row, "jobs": jobs, "sheets": sheets,
    })

@app.get("/crew/pay", response_class=HTMLResponse)
async def crew_pay_page(request: Request, db=Depends(get_db)):
    worker = current_worker(request)
    if not worker:
        return RedirectResponse(url="/crew", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM crew WHERE id = %s;", (worker.get("id"),))
        crew_row = cur.fetchone()
        if not crew_row or not crew_row.get("is_active"):
            return RedirectResponse(url="/crew", status_code=status.HTTP_303_SEE_OTHER)
        cur.execute("""
            SELECT pr.period_start, pr.period_end, pr.status AS run_status,
                   pl.hours, pl.overtime_hours, pl.gross_cents
            FROM payroll_lines pl JOIN payroll_runs pr ON pr.id = pl.run_id
            WHERE pl.crew_id = %s AND pr.status = 'paid'
            ORDER BY pr.period_start DESC;
        """, (worker.get("id"),))
        pay_history = cur.fetchall()
    # Bank details come from the phone app form (crew_bank_accounts), not Stripe.
    # A failure here must not take the pay page down: it only changes a status line.
    bank = {"on_file": False}
    if direct_deposit.enabled():
        try:
            direct_deposit.ensure_schema(db)
            bank = direct_deposit.masked(db, crew_row["id"])
        except Exception as e:
            logger.warning("crew pay page: bank lookup failed for crew %s: %s", worker.get("id"), e)
    return templates.TemplateResponse(request=request, name="crew_pay.html", context={
        "worker": crew_row, "pay_history": pay_history, "bank": bank,
    })


@app.post("/api/crew/direct-deposit")
async def crew_direct_deposit(request: Request, db=Depends(get_db)):
    """Retire Stripe onboarding; crew bank details belong in the PNC phone app."""
    require_worker(request, db=db)
    return RedirectResponse(
        url="/crew/pay?error=Use+the+phone+app+to+save+PNC+bank+details",
        status_code=status.HTTP_303_SEE_OTHER,
    )


# --- Direct deposit (ACH from the company bank account, no Stripe) -----------
@app.get("/api/crew/app/bank")
async def worker_app_bank_get(request: Request, db=Depends(get_db)):
    worker = require_worker(request, db=db)
    if not direct_deposit.enabled():
        return JSONResponse(content={"status": "ok", "enabled": False, "on_file": False})
    direct_deposit.ensure_schema(db)
    return JSONResponse(content={"status": "ok", "enabled": True, **direct_deposit.masked(db, worker["id"])})


@app.post("/api/crew/app/bank")
async def worker_app_bank_save(request: Request, db=Depends(get_db)):
    worker = require_worker(request, db=db)
    if not direct_deposit.enabled():
        return JSONResponse(status_code=503, content={"status": "error", "message": "Direct deposit isn't turned on yet. Ask the office."})
    body = await request.json()
    if (body.get("account_number") or "") != (body.get("account_number_confirm") or ""):
        return JSONResponse(status_code=400, content={"status": "error", "message": "Account numbers don't match."})
    # A stolen session must not be enough to redirect someone's pay: re-check
    # the PIN, with the same lockout as login.
    keys = (f"bank:{worker['id']}", f"ip:{_client_ip(request)}")
    if login_throttle.locked(db, *keys):
        return JSONResponse(status_code=429, content={"status": "error", "message": "Too many attempts. Try again later."})
    with db.cursor() as cur:
        cur.execute("SELECT id, name, pin_hash FROM crew WHERE id = %s AND is_active = TRUE;", (worker["id"],))
        crew_row = cur.fetchone()
    if not crew_row or not _verify_pin((body.get("pin") or "").strip(), crew_row["pin_hash"]):
        login_throttle.fail(db, *keys)
        return JSONResponse(status_code=403, content={"status": "error", "message": "Wrong PIN. Enter your sign-in PIN to confirm."})
    login_throttle.clear(db, *keys)
    direct_deposit.ensure_schema(db)
    previous = direct_deposit.masked(db, worker["id"])
    res = direct_deposit.save(db, worker["id"], body.get("account_holder", ""), body.get("routing_number", ""),
                              body.get("account_number", ""), body.get("account_type", "checking"))
    if not res.get("ok"):
        return JSONResponse(status_code=400, content={"status": "error", "message": res.get("error")})
    # Tell the owner every time, so a diverted paycheck is caught before payroll.
    try:
        was = f"was ····{previous['account_last4']}" if previous.get("on_file") else "first time"
        note = (f"🏦 {crew_row['name']} {'changed' if previous.get('on_file') else 'added'} their direct deposit "
                f"account: {res['account_type']} ····{res['account_last4']} ({was}) from IP {_client_ip(request)}. "
                "If they didn't do this, lock their account in Crew admin before the next pay run.")
        team_messages.send(db, {"role": "worker", "id": int(crew_row["id"]), "name": crew_row["name"]}, note)
        with db.cursor() as cur:
            cur.execute("INSERT INTO bid_autopilot_log (bid_id, kind, ok, note) VALUES (%s, 'bank_change', TRUE, %s);",
                        (0, f"crew={crew_row['id']} last4={res['account_last4']} ip={_client_ip(request)} {was}"))
        db.commit()
    except Exception as e:
        logger.warning("bank change alert failed for crew %s: %s", worker["id"], e)
    return JSONResponse(content={"status": "ok", **res})


@app.post("/api/crew/app/bank/remove")
async def worker_app_bank_remove(request: Request, db=Depends(get_db)):
    worker = require_worker(request, db=db)
    direct_deposit.ensure_schema(db)
    direct_deposit.remove(db, worker["id"])
    return JSONResponse(content={"status": "ok", "on_file": False})


# --- Phone app (installable PWA at /app) ------------------------------------------
# The installable phone app reuses the exact same crew auth, clock, location and
# payroll backend as the web crew portal (/crew). Logging in here sets the same
# worker_session cookie, so the app and portal share the session.

_STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


@app.get("/app", response_class=HTMLResponse)
async def worker_app_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="app.html",
        context={},
        headers={"Cache-Control": "no-cache, max-age=0"},
    )


@app.get("/manifest.webmanifest", response_class=Response)
async def web_manifest():
    with open(os.path.join(_STATIC_DIR, "manifest.webmanifest"), "r") as fh:
        content = fh.read()
    return Response(content=content, media_type="application/manifest+json")


@app.get("/sw.js", response_class=Response)
async def service_worker():
    with open(os.path.join(_STATIC_DIR, "sw.js"), "r") as fh:
        content = fh.read()
    return Response(
        content=content,
        media_type="application/javascript",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@app.post("/api/crew/app/login")
async def worker_app_login(request: Request, phone: str = Form(...), pin: str = Form(...), db=Depends(get_db)):
    digits = "".join(c for c in (phone or "") if c.isdigit())
    keys = (f"phone:{digits}", f"ip:{_client_ip(request)}")
    wait = login_throttle.locked(db, *keys)
    if wait:
        return JSONResponse(status_code=429, content={"status": "error",
                            "message": f"Too many attempts. Try again in {login_throttle.human(wait)}."})
    with db.cursor() as cur:
        cur.execute("SELECT * FROM crew WHERE REGEXP_REPLACE(phone, '[^0-9]', '', 'g') = %s AND is_active = TRUE;",
                    (digits,))
        row = cur.fetchone()
    if not row or not _verify_pin((pin or "").strip(), row["pin_hash"]):
        engaged = login_throttle.fail(db, *keys)
        msg = (f"Too many attempts. Locked for {login_throttle.human(engaged)}." if engaged
               else "Invalid phone or PIN")
        return JSONResponse(status_code=429 if engaged else 401, content={"status": "error", "message": msg})
    login_throttle.clear(db, *keys)
    token = auth_service.issue_session("worker", row.get("id"), row.get("email") or "", row.get("name") or "")
    resp = JSONResponse(content={"status": "ok", "name": row["name"]})
    resp.set_cookie(key=WORKER_COOKIE, value=token, httponly=True, samesite="lax", secure=_secure_cookies(),
                    max_age=auth_service.SESSION_TTL_SECONDS)
    return resp


@app.get("/api/crew/app/me")
async def worker_app_me(request: Request, db=Depends(get_db)):
    worker = require_worker(request, db=db)
    with db.cursor() as cur:
        cur.execute("SELECT id, name, phone, role, pay_type, pay_rate, is_active FROM crew WHERE id = %s;",
                    (worker.get("id"),))
        crew_row = cur.fetchone()
        if not crew_row:
            return JSONResponse(status_code=401, content={"status": "error", "message": "Not logged in"})
        cur.execute("""
            SELECT p.id, p.name, p.address, p.summary, p.status, p.start_date, p.end_date, p.bid_id,
                   c.id AS clock_id, c.punch_in_at AS clocked_since
            FROM project_assignments pa
            JOIN projects p ON p.id = pa.project_id
            LEFT JOIN clock_events c ON c.project_id = p.id AND c.crew_id = %s AND c.punch_out_at IS NULL
            WHERE pa.crew_id = %s AND p.status IN ('planned','active')
            ORDER BY p.start_date NULLS LAST, p.created_at;
        """, (worker.get("id"), worker.get("id")))
        jobs = []
        for j in cur.fetchall():
            jobs.append({
                "id": j["id"], "name": j["name"], "address": j["address"],
                "summary": j["summary"], "status": j["status"],
                "bid_id": j["bid_id"],
                # The bid number printed on the contract is the job number the
                # crew see. Jobs with no bid fall back to their own id.
                "job_number": (f"Bid #{j['bid_id']}" if j["bid_id"] else f"Job #{j['id']}"),
                "start_date": j["start_date"].isoformat() if j["start_date"] else None,
                "end_date": j["end_date"].isoformat() if j["end_date"] else None,
                "clock_id": j["clock_id"], "clocked_since": (j["clocked_since"].isoformat() if j["clocked_since"] else None),
                "lat": None, "lng": None,
            })
        cur.execute("SELECT * FROM clock_events WHERE crew_id = %s AND punch_out_at IS NULL ORDER BY punch_in_at DESC LIMIT 1;",
                    (worker.get("id"),))
        open_clock = cur.fetchone()
        start = date.today() - timedelta(days=date.today().weekday())
        cur.execute("SELECT COALESCE(SUM(hours),0) AS h FROM timesheets WHERE crew_id = %s AND work_date >= %s;",
                    (worker.get("id"), start))
        week_hours = float(cur.fetchone()["h"] or 0)
        cur.execute("""
            SELECT t.id, t.project_id, t.work_date, t.hours, t.work_type, t.status, t.notes, p.name AS project_name
            FROM timesheets t LEFT JOIN projects p ON p.id = t.project_id
            WHERE t.crew_id = %s ORDER BY t.work_date DESC, t.created_at DESC LIMIT 30;
        """, (worker.get("id"),))
        hours_rows = []
        for h in cur.fetchall():
            hours_rows.append({
                "id": h["id"], "project_id": h["project_id"], "project_name": h["project_name"] or "—",
                "work_date": h["work_date"].isoformat(), "hours": float(h["hours"] or 0),
                "work_type": h["work_type"], "status": h["status"],
            })
        cur.execute("""
            SELECT pl.hours, pl.overtime_hours, pl.gross_cents, pr.period_start, pr.period_end, pr.status AS run_status
            FROM payroll_lines pl JOIN payroll_runs pr ON pr.id = pl.run_id
            WHERE pl.crew_id = %s AND pr.status = 'paid'
            ORDER BY pr.period_start DESC LIMIT 12;
        """, (worker.get("id"),))
        pay_rows = []
        for p in cur.fetchall():
            pay_rows.append({
                "hours": float(p["hours"] or 0),
                "overtime_hours": float(p["overtime_hours"] or 0),
                "gross_cents": int(p["gross_cents"] or 0),
                "period_start": p["period_start"].isoformat(),
                "period_end": p["period_end"].isoformat(),
                "run_status": p["run_status"],
            })
    return JSONResponse(content={
        "status": "ok",
        "worker": {"id": crew_row["id"], "name": crew_row["name"], "phone": crew_row["phone"],
                   "role": crew_row["role"], "pay_rate": float(crew_row["pay_rate"] or 0)},
        "features": _crew_features(db),
        "jobs": jobs,
        "week_hours": week_hours,
        "open_clock": open_clock and {"id": open_clock["id"], "project_id": open_clock["project_id"],
                                      "punch_in_at": open_clock["punch_in_at"].isoformat()},
        "hours": hours_rows,
        "pay": pay_rows,
    })


@app.post("/api/crew/app/clock")
async def worker_app_clock(request: Request, project_id: int = Form(0), action: str = Form(...),
                           lat: str = Form(""), lng: str = Form(""), accuracy: str = Form(""), db=Depends(get_db)):
    worker = require_worker(request, db=db)
    _require_crew_feature(db, "timeclock")
    with db.cursor() as cur:
        cur.execute("SELECT id FROM crew WHERE id = %s AND is_active = TRUE;", (worker.get("id"),))
        if not cur.fetchone():
            return JSONResponse(status_code=401, content={"status": "error", "message": "Worker not found"})

    # A worker can only clock in/out against a project they're assigned to.
    # Silently drop the project_id for unassigned projects — the crew member
    # can still clock in "unassigned" and the office can reassign later.
    effective_project_id = project_id or None
    if effective_project_id:
        with db.cursor() as cur:
            cur.execute("SELECT 1 FROM project_assignments WHERE project_id = %s AND crew_id = %s;",
                        (effective_project_id, worker.get("id")))
            if not cur.fetchone():
                effective_project_id = None

    if action == "in":
        with db.cursor() as cur:
            cur.execute("SELECT id FROM clock_events WHERE crew_id = %s AND punch_out_at IS NULL;", (worker.get("id"),))
            if cur.fetchone():
                return JSONResponse(content={"status": "error", "message": "Already clocked in"})
            cur.execute(
                "INSERT INTO clock_events (crew_id, project_id, punch_in_at, punch_in_lat, punch_in_lng) "
                "VALUES (%s,%s,NOW(),%s,%s) RETURNING id;",
                (worker.get("id"), effective_project_id, lat or None, lng or None),
            )
            db.commit()
        return JSONResponse(content={"status": "ok"})

    with db.cursor() as cur:
        ev = None
        if action == "out":
            cur.execute("SELECT * FROM clock_events WHERE crew_id = %s AND punch_out_at IS NULL ORDER BY punch_in_at DESC LIMIT 1;",
                        (worker.get("id"),))
            ev = cur.fetchone()
            if not ev:
                return JSONResponse(content={"status": "error", "message": "Not clocked in"})
            cur.execute("UPDATE clock_events SET punch_out_at = NOW(), punch_out_lat = %s, punch_out_lng = %s WHERE id = %s;",
                        (lat or None, lng or None, ev["id"]))
            db.commit()
            in_dt = ev["punch_in_at"]
            out_dt = datetime.now(APP_TZ)
            # Timesheet date/time must be in local (ET) time, not UTC.
            in_dt_local = in_dt.astimezone(APP_TZ) if in_dt.tzinfo else in_dt.replace(tzinfo=timezone.utc).astimezone(APP_TZ)
            hours = _punch_hours(in_dt, out_dt)
            # A forgotten punch-out can blow the total past a reasonable shift.
            # Cap at 24h so the timesheet stays honest and the owner notices.
            if hours > 24.0:
                print(f"⚠️ shift exceeded 24h for crew {worker.get('id')}: {hours:.2f}h (capped at 24.0)", flush=True)
                hours = 24.0
            if hours > 0:
                cur.execute(
                    "INSERT INTO timesheets (crew_id, project_id, work_date, start_time, end_time, hours, work_type, source, status) "
                    "VALUES (%s,%s,%s,%s,%s,%s,'regular','clock','submitted');",
                    (worker.get("id"), ev["project_id"], in_dt_local.date(), in_dt_local.strftime("%H:%M"),
                     out_dt.strftime("%H:%M"), hours),
                )
                db.commit()
            else:
                # Flag too-short punches explicitly so the PWA can surface the
                # message instead of silently treating it like a normal clock-out.
                return JSONResponse(content={
                    "status": "ok",
                    "too_short": True,
                    "message": "Punched out. That shift was too short to record, so no hours were added.",
                })
        elif action == "update":
            cur.execute("SELECT * FROM clock_events WHERE crew_id = %s AND punch_out_at IS NULL ORDER BY punch_in_at DESC LIMIT 1;",
                        (worker.get("id"),))
            ev = cur.fetchone()
            if ev:
                cur.execute("UPDATE clock_events SET punch_in_lat = %s, punch_in_lng = %s WHERE id = %s;",
                            (lat or None, lng or None, ev["id"]))
                db.commit()
        else:
            return JSONResponse(status_code=400, content={"status": "error", "message": "Unknown action"})
    return JSONResponse(content={"status": "ok"})


@app.post("/api/crew/app/hours")
async def worker_app_hours(request: Request, project_id: int = Form(0), work_date: str = Form(""),
                           hours: str = Form(""), work_type: str = Form("regular"), db=Depends(get_db)):
    require_worker(request)
    # Crew hours come from clocking in and out. Only the owner adds time, from /payroll.
    return JSONResponse(status_code=403, content={"status": "error",
                        "message": "Hours come from clocking in and out. Missed time? Message the office and they'll add it."})


@app.post("/api/crew/app/hours/{sheet_id}/delete")
async def worker_app_hours_delete(sheet_id: int, request: Request, db=Depends(get_db)):
    worker = require_worker(request, db=db)
    _require_crew_feature(db, "hours")
    with db.cursor() as cur:
        cur.execute("SELECT id FROM timesheets WHERE id = %s AND crew_id = %s AND status = 'submitted';",
                    (sheet_id, worker.get("id")))
        if cur.fetchone():
            cur.execute("DELETE FROM timesheets WHERE id = %s;", (sheet_id,))
            db.commit()
            return JSONResponse(content={"status": "ok"})
    return JSONResponse(status_code=404, content={"status": "error", "message": "Not found"})


@app.post("/api/crew/app/logout")
async def worker_app_logout(request: Request):
    origin = (request.headers.get("origin") or "").strip()
    if origin:
        host = origin.split("//", 1)[-1].split("/", 1)[0]
        if host != (request.headers.get("host") or ""):
            raise HTTPException(status_code=403, detail="Cross-site logout refused")
    resp = JSONResponse(content={"status": "ok"})
    resp.delete_cookie(WORKER_COOKIE)
    return resp


# --- Crew app: Bulletin alerts --------------------------------------------------
BULLETIN_KEY = "crew_bulletin"


@app.get("/api/crew/app/bulletin")
async def worker_app_bulletin(request: Request, db=Depends(get_db)):
    require_worker(request, db=db)
    text = _get_setting(db, BULLETIN_KEY, "")
    return JSONResponse(content={"text": text or None})


# --- Crew app: Photos ----------------------------------------------------------
@app.get("/api/crew/app/photos")
async def worker_app_photos(request: Request, project_id: int = 0, db=Depends(get_db)):
    worker = require_worker(request, db=db)
    _require_crew_feature(db, "photos")
    with db.cursor() as cur:
        if project_id:
            # A worker can only list photos for a project they are assigned to.
            cur.execute("""
                SELECT jp.id, jp.project_id, p.name AS project_name, jp.crew_id, c.name AS crew_name,
                       jp.caption, jp.is_punchlist, jp.filename, jp.created_at
                FROM job_photos jp
                JOIN project_assignments pa ON pa.project_id = jp.project_id AND pa.crew_id = %s
                LEFT JOIN projects p ON p.id = jp.project_id
                LEFT JOIN crew c ON c.id = jp.crew_id
                WHERE jp.project_id = %s ORDER BY jp.created_at DESC LIMIT 200;
            """, (worker.get("id"), project_id))
        else:
            cur.execute("""
                SELECT jp.id, jp.project_id, p.name AS project_name, jp.crew_id, c.name AS crew_name,
                       jp.caption, jp.is_punchlist, jp.filename, jp.created_at
                FROM job_photos jp
                JOIN project_assignments pa ON pa.project_id = jp.project_id AND pa.crew_id = %s
                LEFT JOIN projects p ON p.id = jp.project_id
                LEFT JOIN crew c ON c.id = jp.crew_id
                ORDER BY jp.created_at DESC LIMIT 200;
            """, (worker.get("id"),))
        photos = []
        for r in cur.fetchall():
            photos.append({
                "id": r["id"], "project_id": r["project_id"], "project_name": r["project_name"],
                "crew_id": r["crew_id"], "crew_name": r["crew_name"], "caption": r["caption"],
                "is_punchlist": bool(r["is_punchlist"]),
                "url": photo_store.url_for(r["filename"]),
                "created_at": r["created_at"].isoformat(),
            })
    return JSONResponse(content={"photos": photos})


@app.post("/api/crew/app/photos")
async def worker_app_photos_upload(request: Request, project_id: int = Form(0), caption: str = Form(""),
                                   punchlist: str = Form(""), photo: UploadFile = Form(...), db=Depends(get_db)):
    worker = require_worker(request, db=db)
    _require_crew_feature(db, "photos")
    with db.cursor() as cur:
        cur.execute("SELECT id FROM crew WHERE id = %s;", (worker.get("id"),))
        if not cur.fetchone():
            raise HTTPException(status_code=401, detail="Worker not found")
        # A worker may only upload photos for a project they are assigned to.
        # If unassigned (or no project), silently drop the project_id so the
        # photo lands in the unassigned bucket rather than another job's feed.
        effective_project_id = project_id or None
        if effective_project_id:
            cur.execute(
                "SELECT 1 FROM project_assignments WHERE project_id = %s AND crew_id = %s;",
                (effective_project_id, worker.get("id")),
            )
            if not cur.fetchone():
                effective_project_id = None
    raw = await photo.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Empty file")
    ext = os.path.splitext(photo.filename or "")[1][:10] or ".jpg"
    fname = f"{uuid.uuid4().hex[:12]}{ext.lower()}"
    try:
        stored = photo_store.save(raw, fname)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO job_photos (project_id, crew_id, filename, caption, is_punchlist) VALUES (%s,%s,%s,%s,%s);",
            (effective_project_id, worker.get("id"), stored["key"], caption, punchlist.lower() in ("on", "true", "1")),
        )
        db.commit()
    return JSONResponse(content={"status": "ok", "url": stored["url"],
                                 "key": stored["key"], "backend": stored["backend"],
                                 "persistent": stored["backend"] == "r2"})


# --- Crew app: Messages with the office ---------------------------------------
# --- Team messages: owner <-> crew -------------------------------------------
# One module (team_messages) owns the table, the visibility rule and the
# serializer. The crew PWA keeps its /api/crew/app/messages endpoints and
# payload shape; the owner gets /messages. Both share the authenticated
# WebSocket below.

def _message_actor(conn_or_ws) -> dict | None:
    """Admin session or crew session -> {role, id, name}; None otherwise.

    Works for both Request and WebSocket (both expose .cookies).
    """
    return team_messages.normalize_actor(current_actor(conn_or_ws), current_worker(conn_or_ws))


MSG_CLIENTS: dict = {}   # WebSocket -> actor


async def _push_message(row: dict) -> None:
    """Fan one serialized message out to every socket allowed to see it."""
    for ws, viewer in list(MSG_CLIENTS.items()):
        try:
            if team_messages.visible(row, viewer):
                await ws.send_json(row)
        except Exception:
            MSG_CLIENTS.pop(ws, None)


@app.get("/api/crew/app/messages")
async def worker_app_messages(request: Request, after: int = 0, db=Depends(get_db)):
    worker = require_worker(request, db=db)
    _require_crew_feature(db, "messages")
    actor = team_messages.normalize_actor(None, worker)
    return JSONResponse(content={"messages": team_messages.list_after(db, after, actor)})


@app.post("/api/crew/app/messages")
async def worker_app_messages_send(request: Request, body: str = Form(...), db=Depends(get_db)):
    worker = require_worker(request, db=db)
    _require_crew_feature(db, "messages")
    actor = team_messages.normalize_actor(None, worker)
    try:
        row = team_messages.send(db, actor, body)
    except ValueError as e:
        return JSONResponse(content={"status": "error", "error": str(e)}, status_code=400)
    await _push_message(row)
    return JSONResponse(content={"status": "ok", "id": row["id"]})


@app.get("/messages", response_class=HTMLResponse)
async def messages_page(request: Request):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    actor = _message_actor(request)
    if not actor:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Owner login required")
    return templates.TemplateResponse(request=request, name="messages.html", context={
        "user": {"email": user_email}, "actor": actor,
    })


@app.get("/api/messages")
async def messages_list(request: Request, after: int = 0, db=Depends(get_db)):
    actor = _message_actor(request)
    if not actor:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Login required")
    return JSONResponse(content={"ok": True, "messages": team_messages.list_after(db, after, actor)})


@app.get("/api/messages/roster")
async def messages_roster(request: Request, db=Depends(get_db)):
    require_admin(request)
    return JSONResponse(content={"ok": True, "roster": team_messages.roster(db)})


@app.post("/api/messages")
async def messages_send(request: Request, body: str = Form(...), kind: str = Form("dm"),
                        to_role: str = Form(""), to_id: str = Form(""), db=Depends(get_db)):
    actor = _message_actor(request)
    if not actor:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Login required")
    try:
        row = team_messages.send(db, actor, body, kind=kind, to_role=to_role, to_id=to_id)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    await _push_message(row)
    return JSONResponse(content={"ok": True, "message": row})


@app.post("/api/messages/clear")
async def messages_clear(request: Request, db=Depends(get_db)):
    require_admin(request)
    cleared = team_messages.clear(db)
    for ws in list(MSG_CLIENTS):
        try:
            await ws.send_json({"clear": True})
        except Exception:
            MSG_CLIENTS.pop(ws, None)
    return JSONResponse(content={"ok": True, "cleared": cleared})


@app.websocket("/ws/messages")
async def ws_messages(websocket: WebSocket):
    """Live feed. Authenticated, and filtered per viewer.

    The previous socket accepted anyone and broadcast every crew DM to every
    connection, so an anonymous client could read the office inbox. Now a
    session is required to connect (close 1008 otherwise -- the crew PWA
    already treats that code as "locked out"), and each push goes through
    team_messages.visible for that viewer. A client may send its last seen
    id as text to get a replay of what it missed.
    """
    actor = _message_actor(websocket)
    if not actor:
        await websocket.close(code=1008)
        return
    await websocket.accept()
    MSG_CLIENTS[websocket] = actor
    try:
        while True:
            text = await websocket.receive_text()
            try:
                after_id = int(text)
            except (TypeError, ValueError):
                continue
            conn = psycopg.connect(db_url, row_factory=dict_row)
            try:
                for row in team_messages.list_after(conn, after_id, actor, limit=200):
                    await websocket.send_json(row)
            finally:
                conn.close()
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        MSG_CLIENTS.pop(websocket, None)


# --- Owner inbox -------------------------------------------------------------
# One page to read real mail from the connected Zoho mailbox and answer a
# specific message. mail_inbox does the reading, grouping, drafting and the
# explicit send; these routes only authenticate, call it, and render.
#
# Read every route here as owner-only. The draft prompt is fed a real customer's
# email, and the send route moves mail, so neither is reachable with a crew
# session.

@app.get("/inbox", response_class=HTMLResponse)
async def inbox_page(request: Request):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    actor = current_actor(request) or {}
    if actor.get("role") != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Owner login required")
    return templates.TemplateResponse(request=request, name="inbox.html", context={
        "user": {"email": user_email},
        "company_line": os.getenv("COMPANY_PHONE") or "(757) 846-9275",
    })


@app.get("/api/inbox")
async def inbox_list(request: Request, days: int = 14, limit: int = 60):
    require_admin(request)
    import mail_inbox
    data = await asyncio.to_thread(mail_inbox.conversations, days, limit)
    return JSONResponse(content=data)


@app.get("/api/inbox/thread")
async def inbox_thread(request: Request, party: str = "", key: str = "",
                       days: int = 90, db=Depends(get_db)):
    require_admin(request)
    if not party:
        raise HTTPException(status_code=400, detail="party is required")
    import mail_inbox
    data = await asyncio.to_thread(mail_inbox.thread, party, key, days)
    if data.get("ok"):
        # Linking back to the lead is the point where inbox and pipeline stop
        # being two separate views of the same person.
        try:
            with db.cursor() as cur:
                cur.execute(
                    "SELECT id, name, status FROM leads "
                    "WHERE LOWER(email) = %s AND company = 'construction' "
                    "ORDER BY id DESC LIMIT 1;",
                    (party.strip().lower(),),
                )
                data["lead"] = cur.fetchone()
        except Exception:
            data["lead"] = None
    return JSONResponse(content=data)


@app.post("/api/inbox/draft")
async def inbox_draft(request: Request, party: str = Form(...), key: str = Form(""),
                      instruction: str = Form(""), tone: str = Form("professional")):
    require_admin(request)
    import mail_inbox
    result = await asyncio.to_thread(mail_inbox.draft, party, key, instruction, tone)
    return JSONResponse(content=result, status_code=200 if result.get("ok") else 502)


@app.post("/api/inbox/send")
async def inbox_send(request: Request, party: str = Form(...), key: str = Form(""),
                     subject: str = Form(""), body: str = Form(""), db=Depends(get_db)):
    """Send the reply the owner has actually read and edited.

    There is no "generate and send" path, by design: the draft route writes
    text into the page, and this route is only reachable by pressing Send.
    """
    require_admin(request)
    import mail_inbox
    result = await mail_inbox.send_reply(
        db, party=party, key=key, subject=subject, body=body)
    return JSONResponse(content=result, status_code=200 if result.get("ok") else 502)


# --- Training: safety orientation (OSHA-10 baseline) + trade skills tests -------------
# Crew portal page and phone-app API. Content lives in training_service.py. Company
# safety orientation module covers OSHA implementing rules (29 CFR 1926) and site
# safety requirements. It is informational company training — NOT official OSHA-10/30
# certification, which only an authorized OSHA trainer can issue.
TRAINING_DISCLAIMER = (f"This is {brand.short_name()} company training covering OSHA "
                       "implementing rules (29 CFR 1926) and site safety requirements. "
                       "It is informational and does NOT certify or replace official "
                       "OSHA-10/OSHA-30 training, which only an authorized OSHA trainer can provide.")


@app.get("/crew/training", response_class=HTMLResponse)
async def crew_training_page(request: Request):
    require_worker(request)
    worker = request.state.worker if hasattr(request.state, "worker") else None
    decks = [
        {
            "kind": "construction-trades",
            "name": "Tools of the Trade",
            "blurb": "Tape measure, math, framing, drywall, roofing, plumbing, electrical, HVAC, tile, painting, concrete.",
            "slides": training_service.deck_slides("construction-trades"),
        },
        {
            "kind": "construction-safety",
            "name": "Job Site Safety (OSHA-10)",
            "blurb": "The Fatal Four, fall protection, PPE, chemicals, LOTO, trenches, silica & asbestos.",
            "slides": training_service.deck_slides("construction-safety"),
        },
        {
            "kind": "construction-app",
            "name": "Crew App — Install & Time Reporting",
            "blurb": "Install the app, log in, jobs & map, clock in/out, time reporting & overtime, direct deposit.",
            "slides": training_service.deck_slides("construction-app"),
        },
        {
            "kind": "construction-ethics",
            "name": "Workplace Ethics & Conduct",
            "blurb": "Honesty, time reporting, client trust, confidentiality, zero tolerance for harassment.",
            "slides": training_service.deck_slides("construction-ethics"),
        },
    ]
    return templates.TemplateResponse(
        request=request,
        name="training.html",
        context={
            "disclaimer": TRAINING_DISCLAIMER,
            "decks": decks,
            "worker": worker or {},
        },
        headers={"Cache-Control": "no-cache, max-age=0"},
    )


DECK_FILENAMES = {
    "construction": "crew-safety-orientation.pptx",
    "construction-trades": "tools-of-the-trade.pptx",
    "construction-safety": "job-site-safety-osha10.pptx",
    "construction-app": "crew-app-install-and-time-reporting.pptx",
    "construction-ethics": "workplace-ethics-and-conduct.pptx",
    "worker": "worker-orientation.pptx",
}


@app.get("/crew/training/ppt")
@app.get("/crew/training/ppt/{deck}")
async def crew_training_ppt(request: Request, db=Depends(get_db), deck: str = "construction"):
    require_worker(request)
    kind = training_service.CONSTRUCTION_DECK_KINDS.get(deck, deck)
    if kind not in DECK_FILENAMES:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Unknown deck"})
    try:
        data = training_service.build_deck(kind)
    except Exception as e:
        return JSONResponse(status_code=500, content={"ok": False, "error": f"Could not build deck: {e}"})
    return Response(content=data, media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
                    headers={"Content-Disposition": f"attachment; filename={DECK_FILENAMES[kind]}"})


@app.get("/crew/training/content")
async def crew_training_content(request: Request, db=Depends(get_db)):
    worker = require_worker(request, db=db)
    _require_crew_feature(db, "training")
    with db.cursor() as cur:
        cur.execute(
            "SELECT test_slug, test_title, score, total, passed, created_at "
            "FROM worker_quiz_results WHERE worker_id = %s ORDER BY created_at DESC;",
            (worker.get("id"),),
        )
        history = [
            {
                "test_slug": r["test_slug"] or "osha",
                "test_title": r["test_title"] or "Site Safety Orientation (OSHA-10 baseline)",
                "score": r["score"], "total": r["total"], "passed": r["passed"],
                "at": r["created_at"].isoformat(),
            }
            for r in cur.fetchall()
        ]
    return JSONResponse(content={
        "status": "ok",
        "disclaimer": TRAINING_DISCLAIMER,
        "tests": [
            {"slug": t["slug"], "title": t["title"], "count": len(t["questions"]),
             "questions": [{"q": q["q"], "options": q.get("options"), "topic": q.get("topic"),
                            "type": q.get("type")} for q in t["questions"]]}
            for t in training_service.ALL_TRAININGS
        ],
        "history": history,
    })


@app.post("/api/crew/app/training/submit")
async def crew_training_submit(request: Request, test_slug: str = Form(...), answers: str = Form(...), db=Depends(get_db)):
    worker = require_worker(request)
    _require_crew_feature(db, "training")
    test = training_service.TRAINING_BY_SLUG.get(test_slug)
    if not test:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Unknown test"})
    try:
        parsed = json.loads(answers)
        if not isinstance(parsed, list):
            raise ValueError("not a list")
        grade = training_service.grade_training(parsed, test["questions"])
    except ValueError as e:
        return JSONResponse(status_code=400, content={"status": "error", "message": str(e)})
    with db.cursor() as cur:
        cur.execute("SELECT name FROM crew WHERE id = %s;", (worker.get("id"),))
        row = cur.fetchone()
        name = row["name"] if row else "Crew member"
        cur.execute(
            "INSERT INTO worker_quiz_results (worker_id, worker_name, score, total, passed, answers_json, test_slug, test_title) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id;",
            (worker.get("id"), name, grade["correct"], grade["total"], grade["passed"], answers,
             test["slug"], test["title"]),
        )
        result_id = cur.fetchone()["id"]
        db.commit()
    return JSONResponse(content={
        "status": "ok",
        "result_id": result_id,
        "test_slug": test["slug"],
        "test_title": test["title"],
        "total": grade["total"], "correct": grade["correct"], "percent": grade["percent"],
        "passed": grade["passed"], "missed_topics": grade["missed_topics"],
    })


# --- Payroll ----------------------------------------------------------------
def _default_pay_period():
    end = date.today()
    start = end - timedelta(days=13)
    return start, end


def _compute_gross(rate: float, sheets: list) -> tuple:
    weekly = {}
    for t in sheets:
        iso = t["work_date"].isocalendar()
        week = (iso[0], iso[1])
        weekly[week] = weekly.get(week, 0.0) + float(t["hours"] or 0)
    reg = sum(min(h, 40.0) for h in weekly.values())
    ot = sum(max(h - 40.0, 0.0) for h in weekly.values())
    gross = reg * float(rate) + ot * float(rate) * 1.5
    return round(reg, 2), round(ot, 2), int(round(gross * 100))


# The same four types the crew form offers, so an office-entered row cannot
# introduce a type the rest of the app does not understand.
PAY_WORK_TYPES = ("regular", "overtime", "travel", "material pickup")


def _payroll_back(request: Request, period_start: str = "", period_end: str = "",
                  **params) -> RedirectResponse:
    """Back to /payroll on the same pay period, with a message."""
    query = {"period_start": period_start, "period_end": period_end}
    query.update({k: v for k, v in params.items() if v not in (None, "")})
    return RedirectResponse(url="/payroll?" + urllib.parse.urlencode(query),
                            status_code=status.HTTP_303_SEE_OTHER)


def _punch_hours(punched_in, punched_out) -> float:
    """Hours for one completed clock punch, rounded to 2 dp.

    A double-tap (in, then out seconds later) rounds to 0.00. That is not a
    shift, and inserting it created an approved 0-hour timesheet which could
    then be locked into a pay run as a pointless $0 line. Callers must skip the
    insert when this returns 0.
    """
    if not punched_in or not punched_out:
        return 0.0
    return max(round((punched_out - punched_in).total_seconds() / 3600, 2), 0.0)


def _parse_timesheet_form(crew_id: int, project_id: int, work_date: str, hours: str,
                          work_type: str) -> tuple:
    """Validate one owner-entered timesheet row. Returns (values, error)."""
    try:
        hrs = round(float(hours), 2)
    except (TypeError, ValueError):
        return {}, "Hours must be a number."
    if hrs <= 0 or hrs > 24:
        return {}, "Hours must be more than 0 and no more than 24 in one entry."
    try:
        wd = date.fromisoformat((work_date or "").strip())
    except ValueError:
        return {}, "Pick a valid work date."
    if wd > date.today():
        return {}, "A work date cannot be in the future."
    wt = (work_type or "regular").strip().lower()
    if wt not in PAY_WORK_TYPES:
        return {}, "Unknown work type."
    if not crew_id or crew_id <= 0:
        return {}, "Choose the crew member these hours belong to."
    return {"crew_id": int(crew_id), "project_id": int(project_id or 0) or None,
            "work_date": wd, "hours": hrs, "work_type": wt}, ""


def _check_timesheet_links(cur, crew_id: int, project_id) -> str:
    """The crew and job must exist before an insert/update hits the foreign keys."""
    cur.execute("SELECT id FROM crew WHERE id = %s;", (crew_id,))
    if not cur.fetchone():
        return "That crew member no longer exists."
    if project_id:
        cur.execute("SELECT id FROM projects WHERE id = %s;", (project_id,))
        if not cur.fetchone():
            return "That job no longer exists."
    return ""


@app.get("/payroll", response_class=HTMLResponse)
async def payroll_page(request: Request, period_start: str = "", period_end: str = "", db=Depends(get_db)):
    require_admin(request)
    try:
        ps = date.fromisoformat(period_start) if period_start else None
    except ValueError:
        ps = None
    try:
        pe = date.fromisoformat(period_end) if period_end else None
    except ValueError:
        pe = None
    if not ps or not pe:
        ps, pe = _default_pay_period()
    with db.cursor() as cur:
        cur.execute("""
            SELECT t.crew_id, c.name, c.pay_type, c.pay_rate,
                   COALESCE(SUM(t.hours),0) AS h,
                   COUNT(t.id) AS ent
            FROM timesheets t JOIN crew c ON c.id = t.crew_id
            WHERE t.work_date BETWEEN %s AND %s
              AND t.status = 'approved' AND t.payroll_run_id IS NULL
            GROUP BY t.crew_id, c.name, c.pay_type, c.pay_rate
            ORDER BY c.name;
        """, (ps, pe))
        crew_totals = cur.fetchall()
        cur.execute("""
            SELECT t.*, c.name AS crew_name, p.name AS project_name,
                   p.bid_id AS project_bid_id
            FROM timesheets t
            JOIN crew c ON c.id = t.crew_id
            LEFT JOIN projects p ON p.id = t.project_id
            WHERE t.work_date BETWEEN %s AND %s ORDER BY t.work_date, c.name;
        """, (ps, pe))
        sheets = cur.fetchall()
        cur.execute("""
            SELECT pr.*, COALESCE(SUM(pl.gross_cents),0) AS gross
            FROM payroll_runs pr LEFT JOIN payroll_lines pl ON pl.run_id = pr.id
            GROUP BY pr.id ORDER BY pr.period_start DESC LIMIT 12;
        """)
        runs = cur.fetchall()
        # Payroll lines for the selected period, with crew and run info, so the
        # owner can see who is owed and pay them by direct deposit.
        cur.execute("""
            SELECT pl.id, pl.run_id, pl.crew_id, pl.hours, pl.overtime_hours, pl.gross_cents,
                   c.name AS crew_name, c.phone, c.email, c.stripe_account_id, c.bank_status, c.bank_method,
                   pr.period_start, pr.period_end, pr.status AS run_status
            FROM payroll_lines pl
            JOIN crew c ON c.id = pl.crew_id
            JOIN payroll_runs pr ON pr.id = pl.run_id
            WHERE pr.period_start = %s AND pr.period_end = %s
            ORDER BY c.name;
        """, (ps, pe))
        pay_lines = cur.fetchall()
        # Inactive crew stay in the picker: a final paycheck still has to be
        # enterable after someone stops working.
        cur.execute("SELECT id, name, COALESCE(is_active, TRUE) AS is_active FROM crew "
                    "ORDER BY COALESCE(is_active, TRUE) DESC, name;")
        crew_list = cur.fetchall()
        # Completed jobs stay selectable too -- missed hours are usually noticed
        # after the job is done, and the hours still belong to that job's cost.
        cur.execute("SELECT id, name, status, bid_id FROM projects "
                    "WHERE COALESCE(status, '') <> 'cancelled' ORDER BY name;")
        project_list = cur.fetchall()
        # A punch with no clock-out holds the crew member in "already clocked
        # in" and blocks the next one. Only the office can clear it.
        cur.execute("""
            SELECT ce.id, ce.crew_id, ce.project_id, ce.punch_in_at,
                   c.name AS crew_name, p.name AS project_name
            FROM clock_events ce JOIN crew c ON c.id = ce.crew_id
            LEFT JOIN projects p ON p.id = ce.project_id
            WHERE ce.punch_out_at IS NULL
            ORDER BY ce.punch_in_at;
        """)
        open_punches = cur.fetchall()
    direct_deposit.ensure_schema(db)
    bank_by_crew = {}
    if direct_deposit.enabled():
        with db.cursor() as cur:
            cur.execute("SELECT crew_id, account_last4, account_type FROM crew_bank_accounts;")
            bank_by_crew = {r["crew_id"]: r for r in cur.fetchall()}
    # The run row carries the file hash/date the page shows, and the reopen
    # action needs to know a paid run was actually settled.
    current_run = None
    if pay_lines:
        with db.cursor() as cur:
            cur.execute("SELECT * FROM payroll_runs WHERE id = %s;", (pay_lines[0]["run_id"],))
            current_run = cur.fetchone()
    # A bank account whose holder name does not match the crew name can be
    # returned or held. "Shsun OLeary" is exactly that kind of typo and cost a
    # real payout cycle; surface it before the file is uploaded, not after.
    holder_mismatches = []
    if current_run:
        import re as _re
        with db.cursor() as cur:
            cur.execute("""
                SELECT c.name AS crew_name, b.account_holder
                FROM payroll_lines pl
                JOIN crew c ON c.id = pl.crew_id
                JOIN crew_bank_accounts b ON b.crew_id = pl.crew_id
                WHERE pl.run_id = %s AND COALESCE(pl.gross_cents, 0) > 0;
            """, (current_run["id"],))
            for row in cur.fetchall():
                a = _re.sub(r"[^a-z]", "", (row["crew_name"] or "").lower())
                b = _re.sub(r"[^a-z]", "", (row["account_holder"] or "").lower())
                if a and b and a != b:
                    holder_mismatches.append({"crew": row["crew_name"],
                                              "holder": row["account_holder"]})
    # payroll.html prints the bank badge and the NACHA button from the line
    # itself; without these keys it silently rendered "No Bank Details" and an
    # empty run id.
    for pl in pay_lines:
        bank = bank_by_crew.get(pl["crew_id"]) or {}
        pl["has_bank"] = bool(bank)
        pl["account_type"] = bank.get("account_type") or ""
        pl["account_last4"] = bank.get("account_last4") or ""
    # What each job worked in this period made. cost_summary already refuses to
    # invent a margin when no real cost exists, and says whether the number is
    # actual or still an estimate.
    job_profit = []
    unattached_hours = 0.0
    with db.cursor() as cur:
        cur.execute("""
            SELECT p.bid_id, COALESCE(SUM(t.hours), 0) AS h
            FROM timesheets t JOIN projects p ON p.id = t.project_id
            WHERE t.work_date BETWEEN %s AND %s AND t.status <> 'rejected'
            GROUP BY p.bid_id ORDER BY p.bid_id NULLS LAST;
        """, (ps, pe))
        period_by_bid = cur.fetchall()
    for row in period_by_bid:
        if not row["bid_id"]:
            unattached_hours += float(row["h"] or 0)
            continue
        try:
            summary = bid_costing.cost_summary(db, row["bid_id"], _BID_COMPANY)
        except Exception as e:
            logger.warning("payroll: job profit failed for bid %s: %s", row["bid_id"], e)
            continue
        bid = summary.get("bid") or {}
        if summary.get("won") and summary.get("actual_margin") is not None:
            basis, cost = "actual", summary.get("actual_cost")
            margin, pct = summary.get("actual_margin"), summary.get("actual_margin_pct")
        else:
            basis, cost = "estimate", summary.get("estimated_cost")
            margin, pct = summary.get("est_margin"), summary.get("est_margin_pct")
        revenue = summary.get("revenue")
        if revenue is None and basis == "estimate" and bid.get("bid_amount"):
            revenue = float(bid["bid_amount"])
        job_profit.append({
            "bid_id": row["bid_id"],
            "name": bid.get("name") or f"Bid #{row['bid_id']}",
            "period_hours": float(row["h"] or 0),
            "hours": (summary.get("labor") or {}).get("hours", 0),
            "revenue": revenue,
            "cost": cost,
            "margin": margin,
            "margin_pct": pct,
            "basis": basis,
            "complete": summary.get("complete", True),
        })
    return templates.TemplateResponse(request=request, name="payroll.html", context={
        "crew_list": crew_list, "project_list": project_list, "bank_by_crew": bank_by_crew,
        "dd_enabled": direct_deposit.enabled(), "ach_missing": direct_deposit.missing(),
        "user": {"email": require_auth(request)[1]},
        "period_start": ps.isoformat(), "period_end": pe.isoformat(),
        "crew_totals": crew_totals, "sheets": sheets, "runs": runs,
        "pay_lines": pay_lines, "open_punches": open_punches,
        "run_id": pay_lines[0]["run_id"] if pay_lines else 0,
        "run": current_run, "holder_mismatches": holder_mismatches,
        "today": date.today().isoformat(), "work_types": PAY_WORK_TYPES,
        "job_profit": job_profit, "unattached_hours": round(unattached_hours, 2),
        "ok": request.query_params.get("ok", ""),
        "error": request.query_params.get("error", ""),
    })


@app.post("/api/payroll/timesheets/{sheet_id}/approve")
async def payroll_sheet_approve(sheet_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute(
            "UPDATE timesheets SET status = 'approved' "
            "WHERE id = %s AND status = 'submitted' AND payroll_run_id IS NULL;",
            (sheet_id,),
        )
        if not cur.rowcount:
            raise HTTPException(status_code=409, detail="Only an unassigned submitted timesheet can be approved.")
        db.commit()
    return RedirectResponse(url=request.headers.get("referer") or "/payroll", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/payroll/timesheets/{sheet_id}/reject")
async def payroll_sheet_reject(sheet_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute(
            "UPDATE timesheets SET status = 'rejected' "
            "WHERE id = %s AND status = 'submitted' AND payroll_run_id IS NULL;",
            (sheet_id,),
        )
        if not cur.rowcount:
            raise HTTPException(status_code=409, detail="Only an unassigned submitted timesheet can be rejected.")
        db.commit()
    return RedirectResponse(url=request.headers.get("referer") or "/payroll", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/payroll/run")
async def payroll_run_create(request: Request, period_start: str = Form(...), period_end: str = Form(...), db=Depends(get_db)):
    require_admin(request)
    ps = date.fromisoformat(period_start)
    pe = date.fromisoformat(period_end)
    with db.cursor() as cur:
        cur.execute("SELECT id FROM payroll_runs WHERE period_start = %s AND period_end = %s AND status = 'open';", (ps, pe))
        if cur.fetchone():
            return RedirectResponse(url=f"/payroll?period_start={ps}&period_end={pe}&error=run+exists",
                                    status_code=status.HTTP_303_SEE_OTHER)
        cur.execute("""
            SELECT t.crew_id, c.pay_type, c.pay_rate FROM timesheets t
            JOIN crew c ON c.id = t.crew_id
            WHERE t.work_date BETWEEN %s AND %s
              AND t.status = 'approved' AND t.payroll_run_id IS NULL
              AND t.hours > 0
            GROUP BY t.crew_id, c.pay_type, c.pay_rate;
        """, (ps, pe))
        crew_rows = cur.fetchall()
        if not crew_rows:
            return RedirectResponse(
                url=f"/payroll?period_start={ps}&period_end={pe}&error=no+approved+unassigned+hours",
                status_code=status.HTTP_303_SEE_OTHER,
            )
        cur.execute("INSERT INTO payroll_runs (period_start, period_end, status) VALUES (%s,%s,'open') RETURNING id;", (ps, pe))
        run_id = cur.fetchone()["id"]
        jobs_done = 0
        for crew in crew_rows:
            cur.execute("SELECT work_date, hours FROM timesheets WHERE crew_id = %s AND work_date BETWEEN %s AND %s "
                        "AND status = 'approved' AND payroll_run_id IS NULL AND hours > 0;", (crew["crew_id"], ps, pe))
            sheets = cur.fetchall()
            if not sheets:
                continue
            if crew["pay_type"] == "salary":
                reg, ot, gross = 0, 0, int(round(float(crew["pay_rate"]) * 100))
            else:
                reg, ot, gross = _compute_gross(float(crew["pay_rate"]), sheets)
            cur.execute(
                "INSERT INTO payroll_lines (run_id, crew_id, hours, overtime_hours, gross_cents) VALUES (%s,%s,%s,%s,%s);",
                (run_id, crew["crew_id"], reg, ot, gross),
            )
            # Assignment is not payment. Lock the sheets to this run so they
            # cannot enter a second one, and mark paid only after PNC confirms.
            cur.execute("UPDATE timesheets SET payroll_run_id = %s WHERE crew_id = %s AND work_date BETWEEN %s AND %s "
                        "AND status = 'approved' AND payroll_run_id IS NULL AND hours > 0;", (run_id, crew["crew_id"], ps, pe))
            jobs_done += 1
        db.commit()
    # Accrue the wages at run creation, not at payout. From this moment the
    # crew are owed the money whether or not it has been sent, and a job's
    # margin is wrong for the whole period if it waits until the money moves.
    try:
        ledger_sync.ensure_schema(db)
        ledger_sync.sync_payroll_accrual(db, run_id, company=_BID_COMPANY)
    except Exception as e:
        logger.warning("ledger not updated for payroll run %s: %s", run_id, e)
    return RedirectResponse(url=f"/payroll?period_start={ps}&period_end={pe}&ok=run+created+{jobs_done}",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/payroll/run/{run_id}/finalize")
async def payroll_run_finalize(run_id: int, request: Request, db=Depends(get_db)):
    """Close a run without paying it.

    Deliberately does NOT relieve the payroll liability. Closing a run only
    stops further hours being added; if the money has not moved the crew are
    still owed it and the books should still say so. Paying settles it, and
    that path posts its own entry.
    """
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("UPDATE payroll_runs SET status = 'closed' WHERE id = %s AND status = 'open' RETURNING id;", (run_id,))
        if not cur.fetchone():
            raise HTTPException(status_code=409, detail="Only an open payroll run can be finalized.")
        db.commit()
    try:
        ledger_sync.ensure_schema(db)
        ledger_sync.sync_payroll_accrual(db, run_id, company=_BID_COMPANY)
    except Exception as e:
        logger.warning("ledger not updated for payroll run %s: %s", run_id, e)
    return RedirectResponse(url=request.headers.get("referer") or "/payroll", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/leads/{lead_id}/enrich-contact")
async def enrich_lead_contact(lead_id: int, request: Request, db=Depends(get_db)):
    """Name + address -> email and phone, via Accurate Append. Admin-only.

    This is the step the owner lookup cannot do. RentCast returns an owner NAME
    from the assessor record; no public record contains an email address, so
    the name has to be turned into a contact detail by a consumer contact
    database. Costs up to two lookups against a monthly quota, so the result is
    cached on the lead and a repeat is free.

    Does not send anything. Phones are recorded but never dialled -- these are
    residential numbers and a cold call needs a DNC check first.

    Currently returns a 502 with the provider's own message: the configured key
    is recognised but the account has no active subscription, so every
    endpoint is unauthorized. See MEMORY.md.
    """
    require_admin(request)
    _, user_email = require_auth(request)

    with db.cursor() as cur:
        cur.execute("SELECT id, name, email, phone, address FROM leads WHERE id = %s;", (lead_id,))
        lead = cur.fetchone()
    if not lead:
        raise HTTPException(status_code=404, detail="No such lead")

    # Skip if we already hold both. Caching here is what keeps a monthly quota
    # from being spent re-discovering the same contact.
    have_email = (lead.get("email") or "").strip() and "@lead.local" not in (lead.get("email") or "")
    have_phone = bool((lead.get("phone") or "").strip())
    if have_email and have_phone:
        return JSONResponse(content={"ok": True, "skipped": True,
                                     "why": "this lead already has an email and a phone",
                                     "email": lead.get("email"), "phone": lead.get("phone")})

    full = (lead.get("name") or "").strip()
    if not full or full.lower() == "the homeowner":
        raise HTTPException(status_code=400,
                            detail="This lead has no owner name yet. Run the owner lookup first.")
    parts = full.split()
    first, last = parts[0], parts[-1]

    address = (lead.get("address") or "").strip()
    parsed = skiptrace_service.parse_address(address)
    if not parsed["ok"]:
        raise HTTPException(status_code=400,
                            detail=f"Cannot read this lead's address ({parsed['why']}).")

    result = await asyncio.to_thread(
        accurate_append.enrich_lead,
        first, last, parsed["street"], parsed["city"], parsed["state"], parsed["zipcode"])

    email = (result.get("email") or {}).get("email") or ""
    phone = (result.get("mobile") or {}).get("phone") or ""
    if not email and not phone:
        detail = ((result.get("email") or {}).get("error")
                  or (result.get("mobile") or {}).get("error") or "no match")
        # 424, not 502. Cloudflare substitutes its own plain-text error page for
        # a 502 and discards the response body, which threw away the provider's
        # actual explanation -- "no active subscription" is the whole reason this
        # is blocked, and a bare "error code: 502" is useless to whoever needs to
        # fix it. Failed Dependency is also the semantically correct code for "an
        # upstream refused us".
        raise HTTPException(status_code=424, detail=detail)

    # Never overwrite a real existing value; only fill blanks and @lead.local
    # placeholders, matching how skip_sherpa writes results back.
    with db.cursor() as cur:
        cur.execute(
            "UPDATE leads SET "
            "  email = CASE WHEN %s <> '' AND (BTRIM(COALESCE(email,'')) = '' "
            "                OR LOWER(email) LIKE '%%@lead.local') THEN %s ELSE email END, "
            "  phone = CASE WHEN %s <> '' AND BTRIM(COALESCE(phone,'')) = '' THEN %s ELSE phone END "
            "WHERE id = %s RETURNING id, email, phone;",
            (email, email, phone, phone, lead_id),
        )
        saved = cur.fetchone()
        cur.execute(
            "UPDATE leads SET analysis_json = CASE WHEN analysis_json IS NULL THEN %s::jsonb "
            "  ELSE analysis_json::jsonb || %s::jsonb END WHERE id = %s;",
            (json.dumps({"accurate_append": {"at": result["checked_at"],
                                             "email_match": (result.get("email") or {}).get("match_level"),
                                             "phone_match": (result.get("mobile") or {}).get("match_level")}}),
             json.dumps({"accurate_append": {"at": result["checked_at"]}}), lead_id),
        )
        db.commit()

    return JSONResponse(content={
        "ok": True,
        "lead_id": lead_id,
        "email": saved["email"],
        "phone": saved["phone"],
        "email_match_level": (result.get("email") or {}).get("match_level"),
        "phone_match_level": (result.get("mobile") or {}).get("match_level"),
        "rejected_weak_matches": ((result.get("email") or {}).get("rejected_weak", 0)
                                  + (result.get("mobile") or {}).get("rejected_weak", 0)),
        "note": "Phone recorded, never auto-dialled. A DNC check is required before calling.",
    })


@app.get("/api/leads/addresses.csv")
async def leads_addresses_csv(request: Request, company: str = "construction",
                              db=Depends(get_db)):
    """Every lead that has a street address, as CSV. Admin-only.

    This is the working list for mail: the permit-derived leads publish an
    address and no applicant, so `name` holds a city for most of them. Two
    things are worth knowing before using the file.

    First, DUPLICATES. The permit feeds emit one row per permit, so several
    rows share one address -- 177 leads covered only 58 distinct doors in the
    September batch. The `distinct_addresses` column marks the first row seen
    for each address so a mailing run can filter on it rather than paying twice
    for the same person.

    Second, `has_contact` marks whether the lead already has a usable phone or
    email. Those do not need chasing; they are already contactable and appear in
    the contactable lane instead.

    Sorted by address so related rows sit together, and the export is capped at
    5000 rows: past that a spreadsheet stops being usable and a paginated
    export is the right answer.
    """
    require_admin(request)
    co = "construction"
    with db.cursor() as cur:
        # No city/state/zip columns on `leads` -- the whole postal address lives
        # in `address` as one string. (job_leads has city/state; leads does
        # not.) Selecting them was a 500 on every request.
        cur.execute(
            "SELECT id, name, address, email, phone, status, source, "
            "       project_type, created_at "
            "FROM leads "
            "WHERE company = %(company)s AND address IS NOT NULL AND BTRIM(address) <> '' "
            "ORDER BY LOWER(BTRIM(address)), id "
            "LIMIT 5000;",
            {"company": co},
        )
        rows = cur.fetchall()

    def has_contact(r):
        email = (r.get("email") or "").strip()
        phone = (r.get("phone") or "").strip().lower()
        if email and "@lead.local" not in email.lower():
            return True
        return bool(phone and phone not in ("unknown", "n/a", "-", "none"))

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([
        "lead_id", "name", "address", "email", "phone", "has_contact",
        "status", "source", "project_type", "first_row_for_address",
        "distinct_addresses", "created_at",
    ])

    def addr_key(value):
        # Collapse whitespace and case so one house is one key. "  8494  Lynn
        # River ROAD " and "8494 Lynn River Road" are the same door.
        return " ".join((value or "").split()).strip().lower()

    totals = {}
    for r in rows:
        key = addr_key(r.get("address"))
        totals[key] = totals.get(key, 0) + 1

    # `first_row_for_address` marks the first row SEEN for each address, so a
    # mailing run can filter to one row per door. Comparing against the total
    # instead would mark every row of a duplicated address as "no" and leave
    # nothing to filter on.
    first_seen = set()
    written = 0
    for r in rows:
        key = addr_key(r.get("address"))
        first = key not in first_seen
        first_seen.add(key)
        w.writerow([
            r.get("id"),
            (r.get("name") or "").strip(),
            (r.get("address") or "").strip(),
            (r.get("email") or "").strip(),
            (r.get("phone") or "").strip(),
            "yes" if has_contact(r) else "no",
            (r.get("status") or "").strip(),
            (r.get("source") or "").strip(),
            (r.get("project_type") or "").strip(),
            "yes" if first else "no",
            totals[key],
            r.get("created_at").isoformat() if r.get("created_at") else "",
        ])
        written += 1

    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{co}-leads-with-addresses.csv"',
            "X-Row-Count": str(written),
            "X-Distinct-Addresses": str(len(totals)),
        },
    )


@app.get("/api/payroll/run/{run_id}/csv")
async def payroll_run_csv(run_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM payroll_runs WHERE id = %s;", (run_id,))
        run = cur.fetchone()
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")
        cur.execute("""
            SELECT c.name, c.role, c.pay_type, c.pay_rate, pl.hours, pl.overtime_hours, pl.gross_cents
            FROM payroll_lines pl JOIN crew c ON c.id = pl.crew_id
            WHERE pl.run_id = %s ORDER BY c.name;
        """, (run_id,))
        lines = cur.fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Pay period", str(run["period_start"]), str(run["period_end"]), "Status", run["status"]])
    w.writerow([])
    w.writerow(["Name", "Role", "Pay type", "Rate", "Regular hours", "Overtime hours", "Gross pay"])
    for l in lines:
        w.writerow([l["name"], l["role"], l["pay_type"], str(l["pay_rate"]) if l["pay_rate"] is not None else "",
                    l["hours"], l["overtime_hours"], f"${l['gross_cents']/100:.2f}"])
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="payroll-{run["period_start"]}-to-{run["period_end"]}.csv"'},
    )


@app.post("/api/payroll/timesheets/add")
async def payroll_add_hours(request: Request, crew_id: int = Form(0), project_id: int = Form(0),
                            work_date: str = Form(""), hours: str = Form(""), work_type: str = Form("regular"),
                            notes: str = Form(""), period_start: str = Form(""), period_end: str = Form(""),
                            db=Depends(get_db)):
    """Owner adds time for a crew member: a missed punch, a dead phone, no phone.

    Crew cannot add hours themselves. The row is created already approved so it
    enters the next pay run, and it carries the job it was worked on so the
    hours land on that job's cost -- not just on the payroll total.
    """
    require_admin(request)
    vals, err = _parse_timesheet_form(crew_id, project_id, work_date, hours, work_type)
    if err:
        return _payroll_back(request, period_start, period_end, error=err)
    with db.cursor() as cur:
        link_err = _check_timesheet_links(cur, vals["crew_id"], vals["project_id"])
        if link_err:
            return _payroll_back(request, period_start, period_end, error=link_err)
        cur.execute(
            "INSERT INTO timesheets (crew_id, project_id, work_date, hours, work_type, source, status, notes) "
            "VALUES (%s,%s,%s,%s,%s,'owner','approved',%s);",
            (vals["crew_id"], vals["project_id"], vals["work_date"], vals["hours"],
             vals["work_type"], (notes or "").strip()[:500] or None),
        )
        db.commit()
    ps = period_start or vals["work_date"].isoformat()
    return _payroll_back(request, ps, period_end or ps, ok="Hours added")


@app.post("/api/payroll/timesheets/{sheet_id}/edit")
async def payroll_sheet_edit(sheet_id: int, request: Request, crew_id: int = Form(0),
                             project_id: int = Form(0), work_date: str = Form(""),
                             hours: str = Form(""), work_type: str = Form("regular"),
                             notes: str = Form(""), period_start: str = Form(""),
                             period_end: str = Form(""), db=Depends(get_db)):
    """Correct a timesheet that is not yet in a pay run.

    Once ``payroll_run_id`` is set the sheet is locked: that run's gross, its
    accrual and the ACH file were all built from these hours, so changing them
    afterwards would make the books disagree with the money that moved.
    """
    require_admin(request)
    vals, err = _parse_timesheet_form(crew_id, project_id, work_date, hours, work_type)
    if err:
        return _payroll_back(request, period_start, period_end, error=err)
    with db.cursor() as cur:
        link_err = _check_timesheet_links(cur, vals["crew_id"], vals["project_id"])
        if link_err:
            return _payroll_back(request, period_start, period_end, error=link_err)
        cur.execute(
            "UPDATE timesheets SET crew_id=%s, project_id=%s, work_date=%s, hours=%s, "
            "work_type=%s, notes=%s "
            "WHERE id = %s AND payroll_run_id IS NULL AND status <> 'paid';",
            (vals["crew_id"], vals["project_id"], vals["work_date"], vals["hours"],
             vals["work_type"], (notes or "").strip()[:500] or None, sheet_id),
        )
        if not cur.rowcount:
            return _payroll_back(
                request, period_start, period_end,
                error="That hours entry is already in a pay run and cannot be changed.")
        db.commit()
    return _payroll_back(request, period_start, period_end, ok="Hours updated")


@app.post("/api/payroll/timesheets/{sheet_id}/delete")
async def payroll_sheet_delete(sheet_id: int, request: Request,
                               period_start: str = Form(""), period_end: str = Form(""),
                               db=Depends(get_db)):
    """Delete a timesheet that is not yet in a pay run."""
    require_admin(request)
    with db.cursor() as cur:
        cur.execute(
            "DELETE FROM timesheets WHERE id = %s AND payroll_run_id IS NULL AND status <> 'paid';",
            (sheet_id,),
        )
        if not cur.rowcount:
            return _payroll_back(
                request, period_start, period_end,
                error="That hours entry is already in a pay run and cannot be deleted.")
        db.commit()
    return _payroll_back(request, period_start, period_end, ok="Hours deleted")


@app.post("/api/payroll/clock/{event_id}/discard")
async def payroll_clock_discard(event_id: int, request: Request,
                                period_start: str = Form(""), period_end: str = Form(""),
                                db=Depends(get_db)):
    """Clear a clock-in that never got a clock-out.

    The stale punch is what leaves a crew member stuck on "already clocked in"
    and unable to start the next day. Discarding it creates no hours on purpose:
    the office adds the time they actually worked with the form above, so the
    paid number is explicit instead of inferred from a timestamp.
    """
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("DELETE FROM clock_events WHERE id = %s AND punch_out_at IS NULL;", (event_id,))
        if not cur.rowcount:
            return _payroll_back(request, period_start, period_end,
                                 error="That clock-in is already closed, so there is nothing to clear.")
        db.commit()
    return _payroll_back(request, period_start, period_end,
                         ok="Open clock-in cleared — now add the hours they worked")


def _payroll_ach_ready(db, run_id: int, allow_paid: bool = False):
    """Return a finalized, fully banked run, or refuse before money is posted.

    NACHA generation omits unbanked workers by design. The application must not
    then mark the whole run paid: either every positive line can settle through
    PNC, or the owner fixes the named bank records first. This all-or-nothing
    check keeps ACH cash, payroll status and the ledger in agreement.

    `allow_paid` lets a paid run be downloaded again. Downloading moves no money
    and is exactly what is needed when PNC rejects a file or a credit is
    returned -- the old code locked the file away at the moment it became
    important.
    """
    direct_deposit.ensure_schema(db)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM payroll_runs WHERE id = %s;", (run_id,))
        run = cur.fetchone()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    allowed = {"closed", "paid"} if allow_paid else {"closed"}
    if run.get("status") not in allowed:
        raise HTTPException(status_code=409, detail="Finalize the open payroll run before creating or confirming ACH.")
    lines = direct_deposit.run_lines(db, run_id)
    skipped = [str(l.get("name") or f"crew {l.get('crew_id')}") for l in lines if not l.get("has_bank")]
    if skipped:
        raise HTTPException(
            status_code=409,
            detail="Add PNC bank details for every worker before continuing: " + ", ".join(skipped),
        )
    if not lines:
        raise HTTPException(status_code=409, detail="This payroll run has no positive pay lines.")
    return run, lines


@app.get("/api/payroll/run/{run_id}/nacha")
async def payroll_run_nacha(run_id: int, request: Request, db=Depends(get_db)):
    """NACHA PPD credit file for this run -- upload to PNC ACH origination to pay crew.

    Downloadable for a paid run too: when PNC rejects a file or a credit comes
    back, the owner needs the exact bytes that were sent. Generating the file
    does not move money.
    """
    require_admin(request)
    run, lines = _payroll_ach_ready(db, run_id, allow_paid=True)
    missing = direct_deposit.missing()
    if missing:
        raise HTTPException(
            status_code=409,
            detail="PNC ACH file-header IDs are not set: " + ", ".join(missing)
                   + ". The file would be rejected; set these in construction.env first.",
        )
    try:
        text, summary = direct_deposit.nacha(
            lines, company_name=company().get("short_name") or brand.name())
    except direct_deposit.NotConfigured as e:
        raise HTTPException(status_code=503, detail=str(e))
    if summary.get("problems"):
        # Refuse to hand over a file PNC will bounce. This is what makes the
        # difference between "marked paid" and "paid".
        raise HTTPException(
            status_code=500,
            detail="The NACHA file failed its own checks: " + "; ".join(summary["problems"]),
        )
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    with db.cursor() as cur:
        cur.execute("UPDATE payroll_runs SET nacha_downloaded_at = now(), nacha_sha256 = %s "
                    "WHERE id = %s;", (digest, run_id))
        db.commit()
    logger.info("NACHA run %s generated: %s entries, $%.2f, sha256 %s",
                run_id, summary.get("entries"), (summary.get("total_cents") or 0) / 100, digest)
    return Response(content=text, media_type="text/plain",
                    headers={
                        "Content-Disposition": f'attachment; filename="pnc-ach-{run["period_start"]}-to-{run["period_end"]}.ach"',
                        "X-NACHA-SHA256": digest,
                        "Cache-Control": "no-store",
                    })


@app.get("/api/payroll/run/{run_id}/ach.csv")
async def payroll_run_ach_csv(run_id: int, request: Request, db=Depends(get_db)):
    """Same payments as CSV (name, routing, account, amount) for a bank portal that imports CSV."""
    require_admin(request)
    run, lines = _payroll_ach_ready(db, run_id, allow_paid=True)
    try:
        text = direct_deposit.ach_csv(lines)
    except direct_deposit.NotConfigured as e:
        raise HTTPException(status_code=503, detail=str(e))
    return Response(content=text, media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="pnc-ach-{run["period_start"]}-to-{run["period_end"]}.csv"'})


@app.post("/api/payroll/run/{run_id}/ach-sent")
async def payroll_run_ach_sent(run_id: int, request: Request, db=Depends(get_db)):
    """Owner confirms the ACH file was uploaded to PNC: mark the run paid and post it to the books."""
    require_admin(request)
    run, lines = _payroll_ach_ready(db, run_id)
    if not run.get("nacha_downloaded_at"):
        raise HTTPException(
            status_code=409,
            detail="Download the NACHA file first. Marking a run paid without generating "
                   "the file is how a payroll can look settled when nothing was sent.",
        )
    with db.cursor() as cur:
        cur.execute("UPDATE payroll_runs SET status = 'paid', ach_sent_at = now() "
                    "WHERE id = %s AND status = 'closed' RETURNING id;", (run_id,))
        if not cur.fetchone():
            raise HTTPException(status_code=409, detail="This payroll run was already settled or is no longer finalized.")
        cur.execute("UPDATE timesheets SET status = 'paid' WHERE payroll_run_id = %s;", (run_id,))
        db.commit()
    try:
        ledger_sync.ensure_schema(db)
        ledger_sync.sync_payroll_paid(db, run_id, company=_BID_COMPANY)
    except Exception as e:
        logger.warning("ledger not updated for ACH payroll run %s: %s", run_id, e)
    return RedirectResponse(url="/payroll?ok=payroll+sent+to+PNC", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/payroll/run/{run_id}/reopen")
async def payroll_run_reopen(run_id: int, request: Request, db=Depends(get_db)):
    """Undo 'Uploaded to PNC' when the money did not land.

    An ACH can be rejected at upload or returned by the receiving bank days
    later. Without this, the run stayed 'paid' forever, the timesheets stayed
    locked, and the books carried a payment that never happened. Reopening puts
    the run back to closed, unlocks the timesheets for the next attempt, and
    reverses the payroll-paid journal entry so the liability is real again.
    """
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM payroll_runs WHERE id = %s;", (run_id,))
        run = cur.fetchone()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    if run.get("status") != "paid":
        raise HTTPException(status_code=409,
                            detail="Only a run marked paid can be reopened.")

    with db.cursor() as cur:
        cur.execute("UPDATE payroll_runs SET status = 'closed', ach_sent_at = NULL, "
                    "nacha_downloaded_at = NULL, nacha_sha256 = NULL, "
                    "note = COALESCE(note, '') || %s "
                    "WHERE id = %s AND status = 'paid' RETURNING id;",
                    (f"\n[{date.today().isoformat()}] reopened as unpaid: ACH did not land; "
                     f"ledger reversed and hours unlocked", run_id))
        if not cur.fetchone():
            raise HTTPException(status_code=409, detail="This run was already reopened.")
        cur.execute("UPDATE timesheets SET status = 'approved' "
                    "WHERE payroll_run_id = %s AND status = 'paid';", (run_id,))
        db.commit()

    reversed_entry = None
    try:
        import ledger
        with db.cursor() as cur:
            cur.execute(
                "SELECT id FROM ledger_entries WHERE company = %s AND source_type = 'payroll_paid' "
                "AND source_id = %s ORDER BY id DESC LIMIT 1;",
                (_BID_COMPANY, str(run_id)),
            )
            row = cur.fetchone()
        if row:
            ledger.reverse_entry(
                db, row["id"],
                memo=f"Payroll run {run_id} reopened — ACH did not land")
            reversed_entry = row["id"]
    except Exception as exc:
        # The status change is the important part; the failed reversal is said
        # out loud rather than hidden. /books shows the missing entry.
        logger.warning("ledger reversal failed for reopened payroll run %s: %s", run_id, exc)
        try:
            with db.cursor() as cur:
                cur.execute("UPDATE payroll_runs SET note = COALESCE(note,'') || %s WHERE id = %s;",
                            (f"\nWARNING: ledger reversal failed ({str(exc)[:160]}); reverse it on /books.",
                             run_id))
            db.commit()
        except Exception:
            pass

    logger.info("payroll run %s reopened as unpaid (reversal entry %s)",
                run_id, reversed_entry)
    return RedirectResponse(
        url="/payroll?ok=run+reopened+as+unpaid+%E2%80%94+fix+the+bank+file+and+re-upload",
        status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/payroll/run/{run_id}/pay/{crew_id}")
async def payroll_pay_worker(run_id: int, crew_id: int, request: Request, db=Depends(get_db)):
    """Legacy Stripe payout path, retired when payroll moved to PNC."""
    require_admin(request)
    raise HTTPException(
        status_code=410,
        detail="Stripe payroll is retired. Finalize the run and use its PNC ACH file instead.",
    )


@app.post("/api/webhooks/tidy")
async def tidy_outbound_webhook(request: Request):
    payload = await request.json()
    print(f"🧹 [tidy-webhook] event received: {payload}", flush=True)
    res = await asyncio.to_thread(tidy_service.record_tidy_event, payload)
    return {"ok": True, **res}


@app.post("/api/payments/connect-webhook")
async def connect_webhook(request: Request, db=Depends(get_db)):
    payload = await request.body()
    sig = request.headers.get("stripe-signature", "")
    try:
        event = stripe_svc.construct_connect_event(payload, sig)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Connect webhook failed: {e}")
    if isinstance(event, dict):
        etype = event.get("type")
        eobj = (event.get("data") or {}).get("object") or {}
    else:
        etype = event.type
        eobj = event.data.object if event.data else {}
    if etype in ("account.updated",):
        # stripe>=8 objects are NOT mappings: eobj.get() raises AttributeError
        # (->500 on every Connect event, so Stripe retries and gives up). Same
        # fix as the payments webhook above; to_dict() exists on StripeObject
        # but not on a plain dict, hence the hasattr guard.
        eobj = eobj.to_dict() if hasattr(eobj, "to_dict") else dict(eobj)
        account_id = eobj.get("id")
        payouts_enabled = bool(eobj.get("payouts_enabled"))
        with db.cursor() as cur:
            cur.execute("UPDATE crew SET bank_status = %s WHERE stripe_account_id = %s;",
                        ("connected" if payouts_enabled else "pending", account_id))
            db.commit()
    return Response(content='{"received": true}', media_type="application/json")


# --- Owner copilot ----------------------------------------------------------
@app.get("/copilot", response_class=HTMLResponse)
async def copilot_page(request: Request, db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    response = templates.TemplateResponse(
        request=request, name="copilot.html", context={"user": {"email": user_email}})
    # This page's JavaScript decides how a failure is displayed, so a cached copy
    # is a correctness problem and not just a stale asset: a browser holding the
    # pre-fix version renders every 503 as an empty "(no response)" bubble,
    # because it only ever looks at json.reply. The Copilot is an operator tool
    # used one at a time, so re-fetching it costs nothing.
    response.headers["Cache-Control"] = "no-store, must-revalidate"
    return response


def _copilot_owner_email(request: Request) -> str:
    """Require an admin session and return its email as the memory scope key."""
    require_admin(request)
    email = str((current_actor(request) or {}).get("email") or "").strip()
    if not email:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No owner email on session")
    return email


@app.post("/api/copilot")
async def copilot_chat(request: Request, message: str = Form(...), db=Depends(get_db)):
    owner_email = _copilot_owner_email(request)
    history = copilot_memory.load_history(db, "copilot", owner_email)
    agent = BusinessAIAgent(
        knowledge_path="construction_knowledge.md",
        tool_handlers=build_copilot_handlers(db, owner_email),
        subset="copilot",
    )

    def _log_copilot_tool(name: str, args: dict, ok: bool, error: str | None) -> None:
        """Persist every Copilot tool call so /monitor can show live activity."""
        try:
            with db.cursor() as cur:
                cur.execute(
                    "INSERT INTO copilot_tool_log (tool_name, tool_args, ok, error) "
                    "VALUES (%s, %s, %s, %s);",
                    (name, json.dumps(args), ok, error),
                )
            db.commit()
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass

    con_ai_agent.copilot_agent_tool_logger(_log_copilot_tool)

    try:
        # Off the event loop: a Copilot turn can run tools for up to
        # COPILOT_TOOL_DEADLINE_SECONDS (180 in production). Synchronous here,
        # that was 180 seconds during which no homeowner could load any page.
        reply = await asyncio.to_thread(agent.process_conversation, history, message)
    except ToolBudgetExhausted as exc:
        # Surfaced as a real error on purpose. Returning the fallback string here
        # is what made this look like missing data: the agent would report it
        # "couldn't access the information" and the owner would go hunting through
        # lead records when the actual fault was one tool failing repeatedly.
        print(f"🚨 Copilot tool budget exhausted: {exc}")
        return JSONResponse(
            status_code=502,
            content={"error": str(exc), "tooling": True},
        )
    except ModelUnavailable as exc:
        # Almost always an exhausted OpenAI balance. The old fallback told the
        # owner "Message received. Our team will follow up with you shortly",
        # which reads like a working assistant with nothing to say.
        print(f"🚨 Copilot model unavailable: {exc}")
        return JSONResponse(
            status_code=503,
            content={"error": str(exc), "billing": True},
        )
    copilot_memory.append_turn(db, "copilot", owner_email, "user", message)
    copilot_memory.append_turn(db, "copilot", owner_email, "assistant", reply)
    return JSONResponse(content={"reply": reply})


@app.get("/api/places/autocomplete")
async def places_autocomplete_api(request: Request, input: str = "", sessiontoken: str = ""):
    """Address typeahead. Keyless OSM data -- no Google key involved.

    Named /api/places/autocomplete for the templates that already call it, but
    `sessiontoken` is accepted and ignored: that is a Google billing concept and
    there is no billing here.
    """
    import open_geo

    result = open_geo.suggest_addresses(input or "")
    return JSONResponse({
        "predictions": result.get("suggestions", []),
        "source": result.get("source", ""),
    }, headers={"Cache-Control": "public, max-age=300"})


@app.get("/api/property/lookup")
async def property_lookup_api(request: Request, address: str = ""):
    try:
        import property_service
        result = property_service.lookup_address(address or "")
        if result:
            return JSONResponse({"ok": True, "sqft": result.get("sqft"), "beds": result.get("beds"), "baths": result.get("baths"), "address": result.get("address")})
        return JSONResponse({"ok": False})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=200)


@app.get("/api/copilot/history")
async def copilot_history(request: Request, db=Depends(get_db)):
    """Replay the stored conversation so a refresh doesn't lose the thread."""
    owner_email = _copilot_owner_email(request)
    return JSONResponse(
        content={"messages": copilot_memory.load_history(db, "copilot", owner_email, limit=200)}
    )


@app.post("/api/copilot/reset")
async def copilot_reset(request: Request, db=Depends(get_db)):
    """Forget this conversation. Stored tasks are untouched."""
    owner_email = _copilot_owner_email(request)
    return JSONResponse(content={"ok": True, "cleared": copilot_memory.clear_history(db, "copilot", owner_email)})


# --- Training deck downloads (PPTX served from generated_documents) ----------
@app.get("/docs/download/{doc_id}", response_class=Response)
async def docs_download(doc_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM generated_documents WHERE id = %s;", (doc_id,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Document not found")
    media = (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation"
        if row["file_type"] == "pptx"
        else ("application/pdf" if row["file_type"] == "pdf" else "application/octet-stream")
    )
    headers = {"Content-Disposition": f"attachment; filename=\"{row['file_name']}\""}
    return Response(content=bytes(row["file_data"]), media_type=media, headers=headers)


@app.post("/api/training/deck")
async def training_deck_build(request: Request, kind: str = Form("worker"), db=Depends(get_db)):
    require_admin(request)
    kind = "construction" if kind in ("construction", "construction-osha", "osha") else kind
    if kind not in ("worker", "construction"):
        return JSONResponse({"ok": False, "error": f"Unknown deck kind: {kind}"})
    try:
        data = training_service.build_deck(kind)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"Could not build deck: {e}"})
    label = (
        "Crew Orientation + OSHA-10 Baseline" if kind == "construction"
        else "Worker Orientation"
    )
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO generated_documents (title, category, file_name, file_type, file_data) "
            "VALUES (%s, 'training', %s, 'pptx', %s) RETURNING id;",
            (label, f"{kind}-orientation.pptx", data),
        )
        doc_id = cur.fetchone()["id"]
        db.commit()
    return JSONResponse({"ok": True, "doc_id": doc_id, "download_url": f"/docs/download/{doc_id}"})


@app.post("/api/training/quiz")
async def training_quiz_submit(request: Request, worker_name: str = Form(...), email: str = Form(""), answers: str = Form(...), db=Depends(get_db)):
    require_admin(request)
    try:
        parsed = json.loads(answers)
        if not isinstance(parsed, list):
            raise ValueError("expected a list of answers")
        answers_parsed = parsed
    except Exception:
        return JSONResponse({"ok": False, "error": "Answers came through malformed."})
    try:
        grade = training_service.grade_osha_quiz(answers_parsed)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)})
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO worker_quiz_results (worker_id, worker_name, email, score, total, passed, answers_json) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id;",
            (None, worker_name, email, grade["correct"], grade["total"], grade["passed"], answers),
        )
        result_id = cur.fetchone()["id"]
        db.commit()
    return JSONResponse({"ok": True, "correct": grade["correct"], "total": grade["total"],
                         "percent": grade["percent"], "passed": grade["passed"],
                         "missed_topics": grade.get("missed_topics", []), "result_id": result_id})


# --- Appearance / theme -----------------------------------------------------
@app.get("/appearance", response_class=HTMLResponse)
async def appearance_page(request: Request):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    state = site_theme.state(force=True)
    schedule = []
    for skin, (sm, sd), (em, ed) in site_theme.SEASON_SCHEDULE:
        label = site_theme.PRESETS.get(skin, {}).get("label", skin)
        schedule.append((label, f"{sm}/{sd}", f"{em}/{ed}"))
    return templates.TemplateResponse(request=request, name="appearance.html", context={
        "user": {"email": user_email},
        "state": state,
        "presets": site_theme.PRESETS,
        "schedule": schedule,
        "fonts": [(k, site_theme.FONT_LABELS.get(k, k)) for k in site_theme.FONTS],
        "font_labels": site_theme.FONT_LABELS,
    })


@app.post("/appearance", response_class=HTMLResponse)
async def appearance_save(
    request: Request,
    auto: str = Form(""),
    skin: str = Form("default"),
    bg: str = Form(""),
    accent: str = Form(""),
    font: str = Form(""),
    emoji: str = Form(""),
    decor: str = Form(""),
    db=Depends(get_db),
):
    require_admin(request)
    # Unticked checkboxes post nothing, so "" means off for both switches.
    site_theme.save_theme(
        db,
        skin=skin, bg=bg or None, accent=accent or None,
        font=font or None, emoji=emoji,
        auto=(auto.lower() in ("on", "true", "1", "yes")),
        decor=(decor.lower() in ("on", "true", "1", "yes")),
    )
    return RedirectResponse(url="/appearance?saved=1", status_code=status.HTTP_303_SEE_OTHER)


# --- Bid Proposal & Submission ---
@app.post("/api/bids/{bid_id}/price")
async def bid_set_price(bid_id: int, request: Request, markup_pct: str = Form("0"), bid_amount: str = Form(""), back: str = Form(""), db=Depends(get_db)):
    require_admin(request)
    try:
        mp = float(markup_pct or 0)
    except Exception:
        mp = 0
    try:
        bid_opportunities._set_markup(db, bid_id, mp, _BID_COMPANY)
    except Exception:
        pass
    if bid_amount.strip():
        try:
            ba = float(bid_amount.replace("$", "").replace(",", "").strip())
            bid_opportunities.set_bid_amount(db, bid_id, ba, _BID_COMPANY)
        except Exception:
            pass
    else:
        # A markup with a blank amount means "price it from the card": the same
        # calculation the Recalculate button uses, so a revised quote cannot
        # leave the old total in place.
        try:
            total, base, _mp = bid_costing.quote_total(db, bid_id, _BID_COMPANY)
            if base > 0:
                bid_opportunities.set_bid_amount(db, bid_id, total, _BID_COMPANY)
        except Exception:
            pass
    if back.startswith("/bids/"):
        return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url=f"/bids/{bid_id}", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/recalculate")
async def bid_recalculate(bid_id: int, request: Request, back: str = Form(""),
                          db=Depends(get_db)):
    """Set the bid amount from the cost lines on this card plus the markup.

    Uploading a revised quote or editing the lines changes the cost of the job,
    but nothing used to move ``bid_amount``. The card, the generated Scope of
    Work, the itemized pricing, the contract and the deposit schedule all read
    that one number, so it has to be recomputed rather than retyped.
    """
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    try:
        total, base, _markup = bid_costing.quote_total(db, bid_id, _BID_COMPANY)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Could not total the cost lines: {e}")
    target = back if back.startswith("/bids/") else f"/bids/{bid_id}"
    if base <= 0:
        join = "&" if "?" in target else "?"
        return RedirectResponse(
            url=f"{target}{join}error=Add+cost+lines+first%3B+there+is+nothing+to+total.",
            status_code=status.HTTP_303_SEE_OTHER)
    bid_opportunities.set_bid_amount(db, bid_id, total, _BID_COMPANY)
    join = "&" if "?" in target else "?"
    return RedirectResponse(url=f"{target}{join}recalculated={total:.2f}",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/revision")
async def bid_save_revision(bid_id: int, request: Request, note: str = Form(""),
                            back: str = Form(""), db=Depends(get_db)):
    """Save the current price as the next numbered revision: 1, 2, 3...

    A revision is what the customer was shown, not every keystroke. The card
    and every generated document print the number so two copies can never be
    confused for the same price.
    """
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    target = back if back.startswith("/bids/") else f"/bids/{bid_id}"
    try:
        saved = bid_costing.list_revisions(db, bid_id, _BID_COMPANY, limit=1)
        if saved and not bid_costing.revision_dirty(db, bid_id, _BID_COMPANY):
            join = "&" if "?" in target else "?"
            return RedirectResponse(
                url=f"{target}{join}error=Nothing+has+changed+since+Revision"
                    f"+{int(saved[0].get('revision') or 0)}.",
                status_code=status.HTTP_303_SEE_OTHER)
        number = bid_costing.save_revision(db, bid_id, _BID_COMPANY, note=note,
                                           created_by=_owner_email())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    join = "&" if "?" in target else "?"
    return RedirectResponse(url=f"{target}{join}revision={number}",
                            status_code=status.HTTP_303_SEE_OTHER)


def _package_signature(db, bid_id: int) -> dict | None:
    """The stored signature in the shape the PDF builders want, or None.

    Every send path asks for this rather than reading the table itself, so the
    proposal, the package and the contract cannot disagree about whether the
    document is signed.
    """
    try:
        bid_signing.ensure_schema(db)
        row = bid_signing.latest(db, bid_id, _BID_COMPANY)
        if not row:
            return None
        png = bid_signing.image_png(db, row["id"])
        if not png:
            return None
        when = row.get("signed_at")
        return {
            "png": png,
            "name": row.get("signer_name") or "",
            "date": when.strftime("%B %d, %Y") if hasattr(when, "strftime") else "",
            "company": bid_package_pdf.COMPANY,
        }
    except Exception as exc:
        # A missing signature table must not cost the owner the document.
        print(f"[bids] signature unavailable for bid {bid_id}: {exc}", flush=True)
        return None


@app.get("/bids/{bid_id}/package.pdf")
async def bid_package_pdf_route(bid_id: int, request: Request, db=Depends(get_db)):
    """The full bid package: scope, assumptions, itemised price, terms, signature.

    Generated from the card's own rows on every request, so it can never drift
    from what /bids/{id} shows and nothing has to be stored on ephemeral disk.
    The short email attachment in bid_proposal stays separate.
    """
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    try:
        bid_costing.ensure_accounting_schema(db)
        costs = bid_costing.cost_lines(db, bid_id, _BID_COMPANY)
    except Exception:
        costs = []
    try:
        markup = float(bid.get("markup_pct") or 0)
    except Exception:
        markup = 0
    pdf = bid_package_pdf.generate_bid_package_pdf(
        dict(bid), costs, markup, signature=_package_signature(db, bid_id))
    name = bid_package_pdf.package_filename(dict(bid))
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{name}"',
            # Dynamic, per-bid, per-request document: must never be cached by
            # the CDN or the browser, or a stale copy (wrong address, no
            # signature) keeps being served after a deploy or a re-price.
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.post("/api/bids/{bid_id}/signature")
async def bid_signature_save(bid_id: int, request: Request,
                             signature: str = Form(""), signer_name: str = Form(""),
                             back: str = Form(""), db=Depends(get_db)):
    """Store the owner's drawn signature, with an audit record.

    The hash stored alongside it is of the package PDF as it stands right now,
    so the record answers "what exactly did he sign" and not just "he signed".
    """
    require_admin(request)
    _, user_email = require_auth(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")

    digest = ""
    try:
        bid_costing.ensure_accounting_schema(db)
        costs = bid_costing.cost_lines(db, bid_id, _BID_COMPANY)
        try:
            markup = float(bid.get("markup_pct") or 0)
        except Exception:
            markup = 0
        unsigned = bid_package_pdf.generate_bid_package_pdf(dict(bid), costs, markup)
        digest = bid_signing.sha256_of(unsigned)
    except Exception as exc:
        print(f"[bids] could not hash package for bid {bid_id}: {exc}", flush=True)

    try:
        bid_signing.save(
            db, bid_id,
            signature_data=signature,
            signer_name=signer_name or "Shaun David OLeary",
            signer_email=user_email or "",
            document_sha256=digest,
            ip=(request.client.host if request.client else ""),
            user_agent=request.headers.get("user-agent", ""),
            company=_BID_COMPANY,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if back.startswith("/bids/"):
        return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url=f"/bids/{bid_id}?signed=1",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/deposit")
async def bid_deposit_request(bid_id: int, request: Request, to_email: str = Form(""),
                              force: str = Form(""), db=Depends(get_db)):
    """Ask the client for the 30% deposit, as an invoice and an email.

    The invoice is raised as a draft and only marked sent once the email has
    actually gone. A failed send must not leave a receivable on the books for a
    request the client never received.
    """
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    recipient = (to_email or bid.get("contact_email") or "").strip()
    if not recipient:
        raise HTTPException(
            status_code=400,
            detail="No contact email on this bid. Add one under Contact first.")

    try:
        bid_costing.ensure_accounting_schema(db)
        invoice = bid_deposit.ensure_deposit_invoice(db, dict(bid), _BID_COMPANY)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not invoice:
        raise HTTPException(status_code=500, detail="Could not raise the deposit invoice")

    number = (invoice.get("invoice_number") or str(bid_id))
    # A double-click, a refresh or a retried POST must not send the same
    # invoice twice. The explicit "Email again" button sends force=1; every
    # send, forced or not, is written to comms_logs below.
    if not force:
        with db.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM comms_logs WHERE direction = 'outbound' AND channel = 'email' "
                "AND LOWER(recipient) = LOWER(%s) AND message_body LIKE %s "
                "AND created_at > now() - interval '1 day' LIMIT 1;",
                (recipient, f"%invoice {number}%"),
            )
            already_sent = cur.fetchone()
        if already_sent:
            return RedirectResponse(
                url=(f"/bids/{bid_id}?error=Already+emailed+"
                     f"{urllib.parse.quote(number)}+in+the+last+24h"),
                status_code=status.HTTP_303_SEE_OTHER,
            )

    try:
        pay_lines = deposit_instructions.payment_lines(
            company()["name"], lambda k: _get_setting(db, k),
            phone=company()["phone"], reference=f"invoice {number}")
        pdf = bid_deposit.build_deposit_pdf(dict(bid), dict(invoice), pay_lines=pay_lines)
        subject, body = bid_deposit.build_deposit_email(dict(bid), dict(invoice), pay_lines=pay_lines)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to build the deposit request: {e}")

    try:
        cfg = documents_service.smtp_config_from_env()
        ok = await documents_service.send_email(
            cfg, recipient, subject, body, attachment=pdf,
            filename=f"Deposit-Request-{number}.pdf")
        if not ok:
            raise HTTPException(status_code=502, detail="Email send failed")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Email send failed: {e}")

    # The old route sent mail without writing anything down, so repeats were
    # invisible and the Copilot guard could not see them. Log every delivery.
    try:
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) "
                "VALUES ('outbound', 'email', %s, %s, %s);",
                (cfg.get("SMTP_FROM") or "", recipient, body),
            )
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning("deposit email was sent but could not be logged for bid %s: %s", bid_id, e)

    bid_costing.set_invoice_status(db, invoice["id"], "sent", _BID_COMPANY)
    try:
        ledger_sync.ensure_schema(db)
        ledger_sync.sync_invoice(db, invoice["id"], _BID_COMPANY)
    except Exception as e:
        logger.warning("ledger not updated for deposit invoice %s: %s", invoice["id"], e)

    return RedirectResponse(url=f"/bids/{bid_id}?deposit={number}",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/project")
async def bid_start_project(bid_id: int, request: Request, db=Depends(get_db)):
    """Turn a bid into a project so crew hours land against it.

    Idempotent on projects.bid_id: pressing it twice must not create a second
    project and split the hours, which would understate the job's labour cost
    while the timesheet still looks complete.
    """
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    try:
        bid_costing.ensure_accounting_schema(db)
        project_id = bid_costing.convert_bid_to_project(db, bid_id, _BID_COMPANY)
    except ValueError:
        raise HTTPException(status_code=404, detail="Bid not found")
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return RedirectResponse(url=f"/bids/{bid_id}?project={project_id}",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/submit")
async def bid_submit(bid_id: int, request: Request, markup_pct: str = Form("0"), to_email: str = Form(""), message: str = Form(""), back: str = Form(""), db=Depends(get_db)):
    require_admin(request)
    bid_opportunities.ensure_schema(db)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    try:
        bid_costing.ensure_accounting_schema(db)
        costs = bid_costing.cost_lines(db, bid_id, _BID_COMPANY)
        summary = bid_costing.cost_summary(db, bid_id, _BID_COMPANY)
    except Exception:
        costs, summary = [], {}
    try:
        mp = float(markup_pct or bid.get("markup_pct") or 0)
    except Exception:
        mp = 0
    subtotal = sum(float(c.get("estimated") or 0) for c in costs)
    if costs and subtotal > 0:
        total = subtotal + (subtotal * mp / 100.0) if mp else subtotal
    else:
        # No itemised cost lines (e.g. a pulled solicitation priced as a
        # single number): fall back to the bid amount already on the card
        # instead of silently pricing the job at $0.00.
        try:
            total = float(bid.get("bid_amount") or 0)
        except (TypeError, ValueError):
            total = 0.0
    try:
        bid_opportunities._set_markup(db, bid_id, mp, _BID_COMPANY)
    except Exception:
        pass
    # Never overwrite a real price with zero just because this submit had no
    # cost lines to sum.
    if total and total > 0:
        try:
            bid_opportunities.set_bid_amount(db, bid_id, total, _BID_COMPANY)
        except Exception:
            pass
    
    try:
        import bid_proposal
        docs = bid_opportunities.list_documents(db, bid_id, _BID_COMPANY)
        active = [d for d in docs if not d.get("superseded_at")]
        quote = next((d for d in active if (d.get("document_type") or "") == "quote"), None)
        rfi = next((d for d in active
                    if (d.get("document_type") or "") == "other"
                    and "rfi" in (d.get("filename") or "").lower()), None)
        plans = [d for d in active if (d.get("document_type") or "") == "plans"]

        attachments = []
        quote_error = ""
        if quote and quote.get("key"):
            try:
                raw, _ = photo_store.read(quote["key"])
                attachments.append((raw, quote.get("filename") or f"Bid-{bid_id}.pdf"))
            except Exception as exc:
                quote_error = str(exc)
                logger.warning("uploaded quote unreadable for bid %s: %s", bid_id, exc)
        if quote and not attachments:
            # Never send a bid email that says "attached" with no bid attached.
            raise HTTPException(
                status_code=502,
                detail=("The uploaded bid PDF could not be attached"
                        + (f": {quote_error}" if quote_error else " (no file on the card)")
                        + ". Nothing was sent. Re-upload the bid PDF and try again."))
        if not attachments:
            pdf = bid_proposal.generate_proposal_pdf(
                bid, costs, summary, mp, signature=_package_signature(db, bid_id))
            attachments.append((pdf, f"BuildStack_Proposal_{bid_id}.pdf"))
        if rfi and rfi.get("key"):
            try:
                raw, _ = photo_store.read(rfi["key"])
                attachments.append((raw, rfi.get("filename") or f"RFI-{bid_id}.pdf"))
            except Exception as exc:
                logger.warning("uploaded RFI unreadable for bid %s: %s", bid_id, exc)
                raise HTTPException(
                    status_code=502,
                    detail=(f"The uploaded RFI could not be attached: {exc}. "
                            "Nothing was sent. Re-upload the RFI and try again."))

        subject, body = bid_proposal.build_proposal_email(bid, total)
        if message.strip():
            body = message + "\n\n" + body
        if plans:
            links = [f"- {p.get('filename')}: https://{company()['domain']}{photo_store.url_for(p.get('key') or '')}"
                     for p in plans if p.get("key")]
            if links:
                body += "\n\nPlan set:\n" + "\n".join(links)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to build the bid package: {e}")
    
    recipient = (to_email or bid.get("contact_email") or "").strip()
    if not recipient:
        raise HTTPException(status_code=400, detail="No recipient email - add a contact email to the bid")
    
    try:
        cfg = documents_service.smtp_config_from_env()
        ok = await documents_service.send_email(cfg, recipient, subject, body, attachments=attachments)
        if not ok:
            raise HTTPException(status_code=502, detail="Email send failed")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Email send failed: {e}")

    try:
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) "
                "VALUES ('outbound', 'email', %s, %s, %s);",
                (cfg.get("SMTP_FROM") or "", recipient, body),
            )
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning("bid submit email was sent but not logged for bid %s: %s", bid_id, exc)
    
    try:
        bid_opportunities.set_status(db, bid_id, "sent", _BID_COMPANY)
    except Exception:
        pass
    
    if back.startswith("/bids/"):
        return RedirectResponse(url=back + "?sent=1", status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url=f"/bids/{bid_id}?sent=1", status_code=status.HTTP_303_SEE_OTHER)


# --- Client portal -----------------------------------------------------------
def _portal_actor(request: Request):
    return auth_service.actor_from_token(request.cookies.get(portal_service.COOKIE))


def _portal_token_iat(request: Request):
    """When this session was issued, or 0 for legacy tokens without an iat."""
    payload = auth_service.verify_token(request.cookies.get(portal_service.COOKIE))
    if not payload:
        return 0
    return payload.get("iat") or 0


def _require_portal_client(request: Request, db):
    actor = _portal_actor(request)
    if not actor or actor.get("role") != portal_service.ROLE:
        return None
    client = portal_service.client_by_id(db, actor.get("id"))
    if not client:
        return None
    # Session revocation: if the client changed their password after this
    # session was issued, the session is no longer valid. Tokens issued before
    # the iat field existed (iat == 0) are allowed through once, so a live
    # deploy does not log every customer out.
    iat = _portal_token_iat(request)
    pwc = client.get("password_changed_at")
    if iat and pwc:
        try:
            import time as _time
            from datetime import timezone as _tz
            if getattr(pwc, "tzinfo", None) is None:
                pwc_ts = pwc.replace(tzinfo=_tz.utc).timestamp()
            else:
                pwc_ts = pwc.timestamp()
            if iat < pwc_ts:
                return None
        except Exception:
            pass
    return client


@app.get("/portal/login", response_class=HTMLResponse)
async def portal_login_page(request: Request):
    if _portal_actor(request):
        return RedirectResponse(url="/portal", status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(request=request, name="portal_login.html", context={
        "error": request.query_params.get("error", ""),
        "ok": request.query_params.get("ok", ""),
        "email": request.query_params.get("email", ""),
    })


@app.post("/portal/login")
async def portal_login_submit(request: Request, email: str = Form(""), password: str = Form(""),
                              db=Depends(get_db)):
    email = portal_service.normalize_email(email)
    ip = request.client.host if request.client else ""
    keys = (f"portal:{email}", f"portal-ip:{ip}")
    wait = login_throttle.locked(db, *keys)
    if wait:
        return RedirectResponse(
            url="/portal/login?error=" + urllib.parse.quote(
                f"Too many attempts. Try again in {login_throttle.human(wait)}."),
            status_code=status.HTTP_303_SEE_OTHER)
    row = portal_service.client_by_email(db, email)
    if not row or not portal_service.verify_password(password, row.get("password_hash") or ""):
        login_throttle.fail(db, *keys)
        return RedirectResponse(
            url="/portal/login?error=" + urllib.parse.quote("Email or password is incorrect.")
                + "&email=" + urllib.parse.quote(email),
            status_code=status.HTTP_303_SEE_OTHER)
    login_throttle.clear(db, *keys)

    # Every client login gets an emailed code. A stolen password on its own
    # must not open a page that lists a customer's invoices and documents.
    if portal_service.otp_enabled(db):
        code = portal_service.issue_login_code(db, row)
        ok, err = await _deliver_portal_code(row, code, "login")
        if not ok:
            return RedirectResponse(
                url="/portal/login?error=" + urllib.parse.quote(err)
                    + "&email=" + urllib.parse.quote(email),
                status_code=status.HTTP_303_SEE_OTHER)
        resp = RedirectResponse(url="/portal/verify", status_code=status.HTTP_303_SEE_OTHER)
        resp.set_cookie(
            key=portal_service.PENDING_COOKIE,
            value=auth_service.issue_pending(
                portal_service.ROLE, row["id"], row["email"], row.get("name") or ""),
            httponly=True, samesite="lax", secure=_secure_cookies(),
            max_age=auth_service.OTP_TTL_SECONDS)
        return resp

    portal_service.touch_login(db, row["id"])
    return _finish_portal_login(row)

def _finish_portal_login(row: dict) -> RedirectResponse:
    target = "/portal/account?first=1" if row.get("must_change_password") else "/portal"
    resp = RedirectResponse(url=target, status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie(
        key=portal_service.COOKIE,
        value=auth_service.issue_session(
            portal_service.ROLE, row["id"], row["email"], row.get("name") or ""),
        httponly=True, samesite="lax", secure=_secure_cookies(),
        max_age=auth_service.SESSION_TTL_SECONDS)
    return resp



@app.post("/portal/payment-confirmation")
async def portal_payment_confirmation(request: Request, bid_id: int = Form(...), amount: str = Form(""), method: str = Form("zelle"), reference: str = Form(""), db=Depends(get_db)):
    client = _require_portal_client(request, db)
    if not client:
        return RedirectResponse(url="/portal/login", status_code=status.HTTP_303_SEE_OTHER)
    if not portal_service.can_view_bid(db, client["id"], client.get("email",""), bid_id):
        return RedirectResponse(url="/portal?error=Not+allowed", status_code=status.HTTP_303_SEE_OTHER)
    try:
        amount_cents = int(round(float(amount) * 100))
    except Exception:
        amount_cents = 0
    if amount_cents <= 0:
        return RedirectResponse(url=f"/portal?bid={bid_id}&error=Enter+a+valid+amount", status_code=status.HTTP_303_SEE_OTHER)
    pid = f"confirm_{bid_id}_{int(time.time())}_{uuid.uuid4().hex[:8]}"
    try:
        with db.cursor() as cur:
            cur.execute("""INSERT INTO portal_payments (bid_id, invoice_id, payments_session_id, payment_id, amount_cents, status, raw)
                           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                        (int(bid_id), 0, "self-serve", pid, amount_cents, "pending_verification",
                         json.dumps({"method": method, "reference": reference, "client_id": client.get("id"), "email": client.get("email"), "source": "portal_confirmation"})))
            db.commit()
    except Exception as exc:
        logger.warning("[portal] payment confirmation failed bid=%s: %s", bid_id, exc)
        return RedirectResponse(url=f"/portal?bid={bid_id}&error=Could+not+save+confirmation", status_code=status.HTTP_303_SEE_OTHER)
    try:
        portal_service.post_message(db, bid_id, client.get("id"), f"Payment confirmation submitted: ${amount_cents/100:,.2f} via {method}. Ref: {reference or 'n/a'}. (Pending verification)", role="client")
    except Exception:
        pass
    return RedirectResponse(url=f"/portal?bid={bid_id}&notice=Payment+confirmation+received.+We+will+verify+it+shortly.", status_code=status.HTTP_303_SEE_OTHER)

@app.post("/portal/logout")
async def portal_logout():
    resp = RedirectResponse(url="/portal/login", status_code=status.HTTP_303_SEE_OTHER)
    resp.delete_cookie(portal_service.COOKIE)
    return resp


@app.get("/portal", response_class=HTMLResponse)
async def portal_home(request: Request, bid: str = "", db=Depends(get_db)):
    client = _require_portal_client(request, db)
    if not client:
        return RedirectResponse(url="/portal/login", status_code=status.HTTP_303_SEE_OTHER)
    if client.get("must_change_password"):
        return RedirectResponse(url="/portal/account?first=1", status_code=status.HTTP_303_SEE_OTHER)
    try:
        bid_int = int(bid) if bid else 0
    except (TypeError, ValueError):
        return RedirectResponse(url="/portal", status_code=status.HTTP_303_SEE_OTHER)
    bids = portal_service.accessible_bids(db, client["id"], client["email"])
    selected = None
    data = None
    if bids:
        selected = next((b for b in bids if int(b["id"]) == int(bid_int)), bids[0])
        data = _decorate_portal_data(portal_service.portal_data(db, selected["id"], client["id"]))
    pay = deposit_instructions.details(lambda k: _get_setting(db, k))
    try:
        ach = deposit_instructions.ach_details(lambda k: _get_setting(db, k))
    except Exception:
        ach = pay
    return templates.TemplateResponse(request=request, name="portal.html", context={
        "client": client, "bids": bids, "selected": selected, "data": data,
        "portal_client": client, "preview": False,
        "pay": {**pay, "account": ach.get("account", ""), "routing": ach.get("routing", pay.get("routing",""))},
        "notice": request.query_params.get("notice", ""),
        "error": request.query_params.get("error", ""),
    })


@app.get("/portal/preview/{bid_id}", response_class=HTMLResponse)
async def portal_preview(bid_id: int, request: Request, db=Depends(get_db)):
    """Owner-only, read-only view of exactly what the client sees."""
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    data = _decorate_portal_data(portal_service.portal_data(db, bid_id, 0))
    pay = deposit_instructions.details(lambda k: _get_setting(db, k))
    try:
        ach = deposit_instructions.ach_details(lambda k: _get_setting(db, k))
    except Exception:
        ach = pay
    return templates.TemplateResponse(request=request, name="portal.html", context={
        "client": {"name": "Owner preview", "email": "", "id": 0},
        "bids": [bid], "selected": bid, "data": data,
        "preview": True, "notice": "", "error": "",
        "pay": {**pay, "account": ach.get("account", ""), "routing": ach.get("routing", pay.get("routing",""))},
    })


@app.get("/portal/inbox", response_class=HTMLResponse)
async def portal_inbox(request: Request, db=Depends(get_db)):
    """Owner-only list of client portal threads."""
    require_admin(request)
    try:
        threads = portal_service.inbox_threads(db)
    except Exception as exc:
        print(f"[portal] inbox unavailable: {exc}", flush=True)
        threads = []
    return templates.TemplateResponse(request=request, name="portal_inbox.html", context={
        "threads": threads,
    })


@app.post("/api/portal/messages")
async def portal_office_message(request: Request, bid_id: int = Form(...), message: str = Form(""),
                                db=Depends(get_db)):
    """Owner reply into a client's portal thread."""
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    client = portal_service.linked_client_for_bid(db, bid_id)
    text = (message or "").strip()
    try:
        portal_service.post_message(db, bid_id, client["id"] if client else None, text, role="office")
    except ValueError:
        return RedirectResponse(url=f"/bids/{bid_id}#client-messages",
                                status_code=status.HTTP_303_SEE_OTHER)
    to = ((client["email"] if client else "") or bid.get("contact_email") or "").strip()
    if to:
        try:
            cfg = documents_service.smtp_config_from_env()
            await documents_service.send_email(
                cfg, to,
                f"New message on your {bid.get('name') or 'project'} portal",
                (f"You have a new message from BuildStack Construction about "
                 f"{bid.get('name') or 'your project'}.\n\n{text}\n\n"
                 f"Sign in at https://{company()['domain']}/portal/login to reply."),
            )
        except Exception as exc:
            logger.warning("portal reply email failed for bid %s: %s", bid_id, exc)
    return RedirectResponse(url=f"/bids/{bid_id}#client-messages",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/portal/messages")
async def portal_message(request: Request, bid_id: str = Form(""), message: str = Form(""),
                         db=Depends(get_db)):
    client = _require_portal_client(request, db)
    if not client:
        return RedirectResponse(url="/portal/login", status_code=status.HTTP_303_SEE_OTHER)
    try:
        bid_id = int(bid_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid project")
    if not portal_service.can_view_bid(db, client["id"], client["email"], bid_id):
        raise HTTPException(status_code=403, detail="Not your project")
    text = (message or "").strip()
    try:
        portal_service.post_message(db, bid_id, client["id"], text)
    except ValueError:
        pass
    if text:
        bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
        try:
            cfg = documents_service.smtp_config_from_env()
            await documents_service.send_email(
                cfg, admin_email(),
                f"Client portal message — {(bid or {}).get('name') or ('Bid #' + str(bid_id))}",
                (f"{client.get('name') or client.get('email')} wrote in the client portal:\n\n"
                 f"{text}\n\nOpen https://{company()['domain']}/bids/{bid_id}#client-messages to reply."),
            )
        except Exception as exc:
            logger.warning("portal owner notification failed for bid %s: %s", bid_id, exc)
    return RedirectResponse(url=f"/portal?bid={bid_id}#messages",
                            status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/portal/clients")
async def portal_client_create(request: Request, bid_id: int = Form(...), email: str = Form(""),
                               name: str = Form(""), password: str = Form(""),
                               db=Depends(get_db)):
    """Owner-only: create or reset the client login for one bid."""
    require_admin(request)
    portal_service.ensure_schema(db)
    try:
        client_id = portal_service.create_client(db, email, name, password)
    except ValueError as e:
        return RedirectResponse(
            url=f"/bids/{bid_id}?portal_error=" + urllib.parse.quote(str(e)),
            status_code=status.HTTP_303_SEE_OTHER)
    portal_service.link_project(db, client_id, bid_id)
    return RedirectResponse(url=f"/bids/{bid_id}?portal=1",
                            status_code=status.HTTP_303_SEE_OTHER)


# --- Client portal: verification codes, password reset, account ----------------
def _portal_link() -> str:
    return f"https://{company()['domain']}/portal/login"


def _mask_email_addr(email: str) -> str:
    text = (email or "").strip()
    if "@" not in text:
        return text
    name, domain = text.split("@", 1)
    shown = name[:1] + ("•" * max(0, min(4, len(name) - 1)))
    return f"{shown}@{domain}"


async def _deliver_portal_code(client: dict, code: str, purpose: str = "login") -> tuple[bool, str]:
    """Email a one-time code to a portal client. Never includes payment details."""
    cfg = _smtp_cfg()
    if not (cfg.get("from") or "").strip():
        print(f"[portal OTP] email not configured — code for {client.get('email')}: {code}", flush=True)
        return False, "Email delivery is not set up yet. Call or text the office."
    name = (client.get("name") or "there").split()[0]
    if purpose == portal_service.OTP_RESET:
        subject = f"Reset your {cfg['name']} client portal password"
        lead = "Use this code to choose a new password:"
    else:
        subject = f"Your {cfg['name']} client portal sign-in code"
        lead = "Use this code to finish signing in:"
    body = (
        f"Hi {name},\n\n{lead}\n\n    {code}\n\n"
        f"It expires in 10 minutes and can be used once.\n\n"
        f"Sign in at {_portal_link()}\n\n"
        f"If you did not ask for this, ignore this email — your password has not changed.\n\n"
        f"— {cfg['name']}\n")
    try:
        ok = await documents_service.send_email(
            {"SMTP_FROM": cfg["from"], "SMTP_NAME": cfg["name"]},
            client.get("email") or "", subject, body)
        if not ok:
            logger.warning("portal code email returned False for %s", client.get("email"))
            return False, "We could not send the email. Call or text the office."
        return True, ""
    except Exception as e:
        logger.warning("portal code email failed for %s: %s", client.get("email"), e)
        return False, "We could not send the email. Call or text the office."


def _portal_pending(request: Request):
    return auth_service.pending_from_token(
        request.cookies.get(portal_service.PENDING_COOKIE))


@app.get("/portal/verify", response_class=HTMLResponse)
async def portal_verify_page(request: Request, db=Depends(get_db)):
    pending = _portal_pending(request)
    if not pending or pending.get("role") != portal_service.ROLE:
        return RedirectResponse(url="/portal/login", status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(request=request, name="portal_verify.html", context={
        "email": pending.get("email") or "",
        "masked_email": _mask_email_addr(pending.get("email") or ""),
        "error": request.query_params.get("error", ""),
        "resent": request.query_params.get("resent", ""),
    })


@app.post("/portal/verify")
async def portal_verify_submit(request: Request, code: str = Form(""), db=Depends(get_db)):
    pending = _portal_pending(request)
    if not pending or pending.get("role") != portal_service.ROLE:
        return RedirectResponse(url="/portal/login", status_code=status.HTTP_303_SEE_OTHER)
    ok, reason = portal_service.verify_otp_code(
        db, int(pending["id"]), portal_service.OTP_LOGIN, code)
    if not ok:
        return RedirectResponse(
            url="/portal/verify?error=" + urllib.parse.quote(reason),
            status_code=status.HTTP_303_SEE_OTHER)
    client = portal_service.client_by_id(db, int(pending["id"]))
    if not client:
        return RedirectResponse(url="/portal/login", status_code=status.HTTP_303_SEE_OTHER)
    portal_service.touch_login(db, int(client["id"]))
    resp = _finish_portal_login(client)
    resp.delete_cookie(portal_service.PENDING_COOKIE)
    return resp


@app.post("/portal/resend-code")
async def portal_resend_code(request: Request, db=Depends(get_db)):
    pending = _portal_pending(request)
    if not pending or pending.get("role") != portal_service.ROLE:
        return RedirectResponse(url="/portal/login", status_code=status.HTTP_303_SEE_OTHER)
    client = portal_service.client_by_id(db, int(pending["id"]))
    if not client:
        return RedirectResponse(url="/portal/login", status_code=status.HTTP_303_SEE_OTHER)
    keys = (f"portal-otp:{client['id']}", f"portal-otp-ip:{request.client.host if request.client else ''}")
    wait = login_throttle.locked(db, *keys)
    if wait:
        return RedirectResponse(
            url="/portal/verify?error=" + urllib.parse.quote(
                f"Too many codes requested. Try again in {login_throttle.human(wait)}."),
            status_code=status.HTTP_303_SEE_OTHER)
    login_throttle.fail(db, *keys)
    code = portal_service.issue_login_code(db, client)
    ok, err = await _deliver_portal_code(client, code, "login")
    if not ok:
        return RedirectResponse(url="/portal/verify?error=" + urllib.parse.quote(err),
                                status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url="/portal/verify?resent=1", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/portal/forgot", response_class=HTMLResponse)
async def portal_forgot_page(request: Request):
    return templates.TemplateResponse(request=request, name="portal_forgot.html", context={
        "error": request.query_params.get("error", ""),
        "sent": request.query_params.get("sent", ""),
        "email": request.query_params.get("email", ""),
    })


@app.post("/portal/forgot")
async def portal_forgot_submit(request: Request, email: str = Form(""), db=Depends(get_db)):
    email = portal_service.normalize_email(email)
    ip = request.client.host if request.client else ""
    keys = (f"portal-forgot:{email}", f"portal-forgot-ip:{ip}")
    if login_throttle.locked(db, *keys):
        return RedirectResponse(
            url="/portal/forgot?error=" + urllib.parse.quote(
                "Too many reset requests. Try again later."),
            status_code=status.HTTP_303_SEE_OTHER)
    login_throttle.fail(db, *keys)
    client = portal_service.client_by_email(db, email)
    # The page says the same thing whether or not the address exists: a public
    # form must not double as a customer list. A delivery failure is also
    # reported as success to the user — a real client who does not receive the
    # code can call the office, but an enumeration oracle helps an attacker.
    if client:
        code = auth_service.generate_otp()
        portal_service.store_otp(db, int(client["id"]), email, code, portal_service.OTP_RESET)
        ok, err = await _deliver_portal_code(client, code, portal_service.OTP_RESET)
        if not ok:
            logger.warning("forgot-password email failed for %s: %s", email, err)
    return RedirectResponse(
        url="/portal/forgot?sent=1&email=" + urllib.parse.quote(email),
        status_code=status.HTTP_303_SEE_OTHER)


@app.get("/portal/reset", response_class=HTMLResponse)
async def portal_reset_page(request: Request):
    return templates.TemplateResponse(request=request, name="portal_reset.html", context={
        "error": request.query_params.get("error", ""),
        "email": request.query_params.get("email", ""),
    })


@app.post("/portal/reset")
async def portal_reset_submit(request: Request, email: str = Form(""), code: str = Form(""),
                              password: str = Form(""), confirm: str = Form(""),
                              db=Depends(get_db)):
    email = portal_service.normalize_email(email)
    back = "/portal/reset?email=" + urllib.parse.quote(email)
    if (password or "") != (confirm or ""):
        return RedirectResponse(url=back + "&error=" + urllib.parse.quote("The passwords do not match."),
                                status_code=status.HTTP_303_SEE_OTHER)
    client = portal_service.client_by_email(db, email)
    if not client:
        return RedirectResponse(url=back + "&error=" + urllib.parse.quote("That code is not valid."),
                                status_code=status.HTTP_303_SEE_OTHER)
    ok, reason = portal_service.verify_otp_code(
        db, int(client["id"]), portal_service.OTP_RESET, code)
    if not ok:
        return RedirectResponse(url=back + "&error=" + urllib.parse.quote(reason),
                                status_code=status.HTTP_303_SEE_OTHER)
    try:
        portal_service.set_password(db, int(client["id"]), password, must_change=False)
    except ValueError as e:
        return RedirectResponse(url=back + "&error=" + urllib.parse.quote(str(e)),
                                status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(
        url="/portal/login?email=" + urllib.parse.quote(email)
            + "&ok=" + urllib.parse.quote("Password changed. Sign in with your new password."),
        status_code=status.HTTP_303_SEE_OTHER)


@app.get("/portal/account", response_class=HTMLResponse)
async def portal_account_page(request: Request, db=Depends(get_db)):
    client = _require_portal_client(request, db)
    if not client:
        return RedirectResponse(url="/portal/login", status_code=status.HTTP_303_SEE_OTHER)
    if client.get("must_change_password"):
        return RedirectResponse(url="/portal/account?first=1", status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(request=request, name="portal_account.html", context={
        "client": client,
        "first": request.query_params.get("first", ""),
        "error": request.query_params.get("error", ""),
        "ok": request.query_params.get("ok", ""),
        "otp_on": portal_service.otp_enabled(db),
    })


@app.post("/portal/account/password")
async def portal_account_password(request: Request, current: str = Form(""),
                                  password: str = Form(""), confirm: str = Form(""),
                                  db=Depends(get_db)):
    client = _require_portal_client(request, db)
    if not client:
        return RedirectResponse(url="/portal/login", status_code=status.HTTP_303_SEE_OTHER)
    back = "/portal/account"
    if not portal_service.verify_password(current or "", client.get("password_hash") or ""):
        return RedirectResponse(url=back + "?error=" + urllib.parse.quote("Current password is incorrect."),
                                status_code=status.HTTP_303_SEE_OTHER)
    if (password or "") != (confirm or ""):
        return RedirectResponse(url=back + "?error=" + urllib.parse.quote("The new passwords do not match."),
                                status_code=status.HTTP_303_SEE_OTHER)
    try:
        portal_service.set_password(db, int(client["id"]), password, must_change=False)
    except ValueError as e:
        return RedirectResponse(url=back + "?error=" + urllib.parse.quote(str(e)),
                                status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url=back + "?ok=1", status_code=status.HTTP_303_SEE_OTHER)


# --- Client portal: pay an invoice ---------------------------------------------
def _decorate_portal_data(data: dict) -> dict:
    """Add per-invoice amount due so the template does not do money maths."""
    if not data:
        return data
    bid_id = (data.get("bid") or {}).get("id")
    for inv in data.get("invoices") or []:
        inv["due"] = portal_service.amount_due(inv)
        if bid_id and inv.get("id"):
            try:
                inv["public_pay_url"] = _portal_pay_link(None, bid_id, inv["id"])
            except Exception:
                inv["public_pay_url"] = f"/portal/pay/{bid_id}/{inv['id']}"
    data["payable"] = portal_service.open_invoices(data.get("invoices") or [])
    return data


def _payment_reference(bid_id: int, invoice_id: int) -> str:
    """The reference Zoho echoes back, and the one we trust on the webhook."""
    return f"BID-{int(bid_id)}-INV-{int(invoice_id)}"


def _parse_payment_reference(reference: str):
    match = re.match(r"BID-(\d+)-INV-(\d+)", str(reference or ""))
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _portal_pay_token(bid_id: int, invoice_id: int, days: int = 30) -> str:
    return auth_service.sign_token({"t": "portal_pay", "bid": int(bid_id), "inv": int(invoice_id),
                                    "exp": time.time() + days * 86400})


def _portal_pay_from_token(token: str, bid_id: int, invoice_id: int) -> bool:
    payload = auth_service.verify_token((token or "").strip())
    if not payload or payload.get("t") != "portal_pay":
        return False
    try:
        return int(payload.get("bid")) == int(bid_id) and int(payload.get("inv")) == int(invoice_id)
    except (TypeError, ValueError):
        return False


def _portal_pay_link(db, bid_id: int, invoice_id: int) -> str:
    token = _portal_pay_token(bid_id, invoice_id)
    return f"https://{company()['domain']}/portal/pay/{int(bid_id)}/{int(invoice_id)}?token={token}"


def _apply_card_payment(db, *, bid_id: int, invoice_id: int, payment_id: str,
                        amount_cents: int, payments_session_id: str = "",
                        raw: str = "") -> dict:
    """Record one verified card payment and post it everywhere exactly once.

    The money reaches three places: the bid invoice (what the client and the
    office see), the local ledger through ledger_sync, and Zoho Books through
    zoho_books_sync. portal_payments.payment_id is the idempotency key, so a
    browser retry and the Zoho webhook cannot both post the same money.
    """
    row, created = portal_service.record_payment(
        db, bid_id=bid_id, invoice_id=invoice_id, payment_id=payment_id,
        amount_cents=amount_cents, payments_session_id=payments_session_id, raw=raw)
    if not created:
        return {"ok": True, "duplicate": True, "payment": row}

    bid_costing.ensure_accounting_schema(db)
    inv = None
    for candidate in bid_costing.list_invoices(db, bid_id, _BID_COMPANY):
        if int(candidate["id"]) == int(invoice_id):
            inv = candidate
            break
    if not inv:
        raise ValueError("Invoice not found")

    inv_amount = float(inv.get("amount") or 0)
    already = float(inv.get("collected") or 0)
    pay = min(amount_cents / 100.0, max(0.0, inv_amount - already))
    # The value the invoice will hold after this payment. It used to be
    # referenced as `new_collected` without ever being assigned, so a successful
    # card payment raised NameError after recording the money and the customer
    # was told to "call the office".
    new_collected = round(already + pay, 2)
    inv_status = "paid" if new_collected >= inv_amount - 0.005 else "partial"
    try:
        # Pass the delta (pay), not the cumulative total. set_invoice_status
        # ADDs the value to the existing collected, so passing the cumulative
        # would double-count everything previously collected.
        bid_costing.set_invoice_status(db, invoice_id, inv_status, _BID_COMPANY, pay)
    except Exception as exc:
        # The payment row is already committed (record_payment does its own
        # commit), so the money is recorded but the invoice still shows the
        # old collected amount. Surface to the owner via the pending ledger
        # retry path so it is visible, not silent.
        logger.error("invoice status update failed for payment %s on invoice %s: %s — "
                     "payment is recorded but invoice needs manual reconciliation",
                     payment_id, invoice_id, exc)
        try:
            ledger_sync.ensure_schema(db)
            with db.cursor() as cur:
                cur.execute(
                    "INSERT INTO ledger_pending (kind, ref_id, detail, last_error) "
                    "VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT (company, kind, ref_id) WHERE resolved_at IS NULL DO NOTHING;",
                    ("card_payment_invoice_update", str(invoice_id),
                     json.dumps({"payment_id": payment_id, "bid_id": bid_id,
                                 "invoice_id": invoice_id, "status": inv_status,
                                 "collected": new_collected}),
                     str(exc)[:500]))
            db.commit()
        except Exception as pend_exc:
            logger.warning("could not queue pending invoice update for %s: %s",
                           invoice_id, pend_exc)

    try:
        ledger_sync.ensure_schema(db)
        ledger_sync.sync_invoice_status(db, invoice_id, _BID_COMPANY)
    except Exception as exc:
        logger.warning("ledger sync failed for card payment on invoice %s: %s", invoice_id, exc)

    # Zoho Books is downstream, exactly like the rest of the money flow. A
    # failure leaves zoho_pushed_at NULL so it is visibly not reconciled yet.
    try:
        zoho_books_sync.record_payment_in_zoho(
            db, dict(inv), round(pay, 2), "card",
            reference=f"Zoho Payments {payment_id}")
        portal_service.mark_zoho_pushed(db, payment_id)
    except Exception as exc:
        logger.warning("zoho books payment push failed for invoice %s: %s", invoice_id, exc)

    return {"ok": True, "duplicate": False, "paid": round(pay, 2),
            "invoice_status": inv_status, "collected": new_collected}


async def _notify_card_payment(db, bid_id: int, invoice_id: int, amount: float,
                               payment_id: str, client: dict, invoice_number: str) -> str:
    """Tell the owner and the client, both with the same confirmation number."""
    confirmation = portal_service.confirmation_number(payment_id)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY) or {}
    project = bid.get("name") or f"Bid #{bid_id}"
    note = (f"Card payment ${amount:,.2f} received on invoice {invoice_number} for "
            f"{project}. Confirmation {confirmation}. Posted to the invoice, the ledger "
            f"and Zoho Books. Zoho payment {payment_id}.")
    try:
        portal_service.post_message(db, bid_id, None, note, role="office")
    except Exception:
        pass
    try:
        cfg = documents_service.smtp_config_from_env()
        await documents_service.send_email(
            cfg, admin_email(),
            f"💰 Payment received — ${amount:,.2f} — {confirmation}",
            (f"{client.get('name') or client.get('email')} paid by card.\n\n"
             f"Confirmation: {confirmation}\n"
             f"Invoice: {invoice_number}\n"
             f"Amount: ${amount:,.2f}\n"
             f"Project: {project}\n"
             f"Zoho payment id: {payment_id}\n\n"
             f"Open https://{company()['domain']}/bids/{bid_id} to see the invoice."))
    except Exception as exc:
        logger.warning("owner payment alert failed for %s: %s", payment_id, exc)
    try:
        cfg = documents_service.smtp_config_from_env()
        await documents_service.send_email(
            cfg, client.get("email") or "",
            f"Payment received — {confirmation}",
            (f"Hi {(client.get('name') or 'there').split(' ')[0]},\n\n"
             f"We received your card payment of ${amount:,.2f} for invoice "
             f"{invoice_number}.\n\nConfirmation number: {confirmation}\n\n"
             "Keep this number for your records. It is also on your portal.\n\n"
             f"— {company()['name']}\n{company()['phone']}\n"))
    except Exception as exc:
        logger.warning("client receipt failed for %s: %s", payment_id, exc)
    try:
        with db.cursor() as cur:
            cur.execute("""
                INSERT INTO comms_logs (direction, channel, sender, recipient, message_body)
                VALUES ('outbound', 'email', %s, %s, %s);
            """, ("", admin_email(), note[:4000]))
        db.commit()
    except Exception:
        db.rollback()
    return confirmation


@app.get("/portal/pay/{bid_id}/{invoice_id}", response_class=HTMLResponse)
async def portal_pay_page(bid_id: int, invoice_id: int, request: Request,
                          db=Depends(get_db)):
    token = (request.query_params.get("token") or "").strip()
    token_ok = _portal_pay_from_token(token, bid_id, invoice_id)
    client = _require_portal_client(request, db)
    if not client and not token_ok:
        return RedirectResponse(url="/portal/login", status_code=status.HTTP_303_SEE_OTHER)
    if client and client.get("must_change_password") and not token_ok:
        return RedirectResponse(url="/portal/account?first=1", status_code=status.HTTP_303_SEE_OTHER)
    inv = None
    if client:
        inv = portal_service.invoice_for_client(
            db, int(client["id"]), client["email"], bid_id, invoice_id)
    if not inv and token_ok:
        for candidate in bid_costing.list_invoices(db, bid_id, _BID_COMPANY):
            if int(candidate["id"]) == int(invoice_id):
                inv = candidate
                break
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found")
    try:
        pay = deposit_instructions.ach_details(lambda k: _get_setting(db, k))
        # The full decrypted account number is never needed in the template —
        # only the last 4 digits are shown. Strip the full number so it cannot
        # leak if the template accidentally renders it.
        pay.pop("account", None)
    except deposit_instructions.NotConfigured as exc:
        logger.warning("[portal pay] payment details unavailable: %s", exc)
        pay = {"zelle": "", "zelle_display": "", "account": "", "routing": "",
               "ach_ready": False, "ready": False}
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY) or {"id": bid_id}
    if not client:
        client = {"name": bid.get("contact_name") or "Client", "email": bid.get("contact_email") or "", "id": 0}
    return templates.TemplateResponse(request=request, name="portal_pay.html", context={
        "client": client,
        "bid": bid,
        "invoice": inv,
        "due": portal_service.amount_due(inv),
        "pay": pay,
        "reference": (inv.get("invoice_number") or f"INV-{invoice_id}"),
        "zoho_ready": zoho_payments.configured(_setting_getter(db)),
        "zoho_widget": zoho_payments.widget_configured(_setting_getter(db)),
        "zoho_account_id": zoho_payments.account_id(_setting_getter(db)),
        "zoho_api_key": zoho_payments.api_key(_setting_getter(db)),
        "zoho_domain": zoho_payments.domain(_setting_getter(db)),
        "paid": request.query_params.get("paid", ""),
        "paid_verified": bool(
            request.query_params.get("paid")
            and portal_service.payment_by_confirmation(
                db, request.query_params.get("confirmation", ""))
        ),
        "claimed": request.query_params.get("claimed", ""),
        "claimed_verified": bool(
            request.query_params.get("claimed")
            and request.query_params.get("confirmation")
        ),
        "confirmation": request.query_params.get("confirmation", ""),
        "error": request.query_params.get("error", ""),
    })


@app.get("/portal/pay/{bid_id}/{invoice_id}/stripe-checkout")
async def portal_pay_stripe_checkout(bid_id: int, invoice_id: int, request: Request,
                                     db=Depends(get_db)):
    """Redirect to a Stripe Checkout Session for the invoice's remaining amount."""
    if not stripe_svc.is_configured():
        return JSONResponse(status_code=503, content={"ok": False, "error": "Stripe is not configured."})
    with db.cursor() as cur:
        cur.execute(
            """SELECT COALESCE(amount,0) - COALESCE(collected,0) AS due
               FROM bid_invoices WHERE bid_id=%s AND id=%s AND company=%s;""",
            (bid_id, invoice_id, _BID_COMPANY),
        )
        inv = cur.fetchone()
    if not inv or float(inv["due"] or 0) <= 0:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Invoice not found or already paid."})
    due_cents = int(round(float(inv["due"]) * 100))
    try:
        result = stripe_svc.create_invoice_checkout(
            bid_id=bid_id, invoice_id=invoice_id,
            amount_cents=due_cents,
            base_url="https://" + company()["domain"],
        )
    except Exception as exc:
        return JSONResponse(status_code=502, content={"ok": False, "error": str(exc)})
    return RedirectResponse(url=result["url"])


@app.post("/portal/pay/{bid_id}/{invoice_id}/session")
async def portal_pay_session(bid_id: int, invoice_id: int, request: Request,
                             db=Depends(get_db)):
    token = (request.query_params.get("token") or "").strip()
    token_ok = _portal_pay_from_token(token, bid_id, invoice_id)
    client = _require_portal_client(request, db)
    if not client and not token_ok:
        return JSONResponse(status_code=401, content={"ok": False, "error": "Sign in again."})
    inv = None
    if client:
        inv = portal_service.invoice_for_client(
            db, int(client["id"]), client["email"], bid_id, invoice_id)
    if not inv and token_ok:
        for candidate in bid_costing.list_invoices(db, bid_id, _BID_COMPANY):
            if int(candidate["id"]) == int(invoice_id):
                inv = candidate
                break
    if not inv:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Invoice not found"})
    due = portal_service.amount_due(inv)
    if due <= 0:
        return JSONResponse(status_code=400, content={"ok": False, "error": "This invoice is already paid."})
    try:
        token_q = f"&token={urllib.parse.quote(token)}" if token else ""
        pay_email = (client or {}).get("email") or inv.get("contact_email") or (bid_opportunities.get_bid(db, bid_id, _BID_COMPANY) or {}).get("contact_email") or ""
        pay_name = (client or {}).get("name") or inv.get("contact_name") or (bid_opportunities.get_bid(db, bid_id, _BID_COMPANY) or {}).get("contact_name") or ""
        session = await asyncio.to_thread(
            zoho_payments.create_session, due,
            description=(f"{company()['name']} - {inv.get('description') or 'Project payment'}"),
            invoice_number=(inv.get("invoice_number") or f"INV-{invoice_id}"),
            reference=_payment_reference(bid_id, invoice_id),
            email=pay_email, name=pay_name,
            success_url=f"https://{company()['domain']}/portal/pay/{bid_id}/{invoice_id}?paid=1{token_q}",
            failure_url=f"https://{company()['domain']}/portal/pay/{bid_id}/{invoice_id}?error=" + urllib.parse.quote("The card payment did not complete") + token_q,
            setting=_setting_getter(db))
    except zoho_payments.ZohoPaymentsError as exc:
        return JSONResponse(status_code=502, content={"ok": False, "error": str(exc)})
    except Exception as exc:
        logger.warning("zoho payment session failed for invoice %s: %s", invoice_id, exc)
        return JSONResponse(status_code=502, content={"ok": False,
                            "error": "Card payments are unavailable right now."})
    try:
        portal_service.record_session(
            db, session_id=session.get("payments_session_id") or "",
            bid_id=bid_id, invoice_id=invoice_id, amount_cents=int(round(due * 100)))
    except Exception as exc:
        logger.warning("could not store payment session for invoice %s: %s", invoice_id, exc)
        return JSONResponse(status_code=500, content={"ok": False,
                            "error": "Card payments are unavailable right now."})
    return JSONResponse(content={"ok": True,
                                 "session_id": session.get("payments_session_id"),
                                 "amount": f"{due:.2f}"})


@app.post("/portal/pay/{bid_id}/{invoice_id}/confirm")
async def portal_pay_confirm(bid_id: int, invoice_id: int, request: Request,
                             payment_id: str = Form(""), session_id: str = Form(""),
                             db=Depends(get_db)):
    token = (request.query_params.get("token") or "").strip()
    token_ok = _portal_pay_from_token(token, bid_id, invoice_id)
    client = _require_portal_client(request, db)
    if not client and not token_ok:
        return JSONResponse(status_code=401, content={"ok": False, "error": "Sign in again."})
    inv = None
    if client:
        inv = portal_service.invoice_for_client(
            db, int(client["id"]), client["email"], bid_id, invoice_id)
    if not inv and token_ok:
        for candidate in bid_costing.list_invoices(db, bid_id, _BID_COMPANY):
            if int(candidate["id"]) == int(invoice_id):
                inv = candidate
                break
    if not inv:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Invoice not found"})
    session_row = portal_service.session_for_invoice(db, session_id, bid_id, invoice_id)
    if not session_row:
        return JSONResponse(status_code=400, content={"ok": False,
                            "error": "This card form has expired. Start the payment again."})
    try:
        payment = await asyncio.to_thread(
            zoho_payments.retrieve_payment, payment_id, setting=_setting_getter(db))
    except zoho_payments.ZohoPaymentsError as exc:
        return JSONResponse(status_code=502, content={"ok": False, "error": str(exc)})
    except Exception as exc:
        logger.warning("zoho payment verify failed for %s: %s", payment_id, exc)
        return JSONResponse(status_code=502, content={"ok": False,
                            "error": "We could not verify that payment yet."})

    if not zoho_payments.payment_succeeded(payment):
        return JSONResponse(status_code=400, content={"ok": False,
                            "error": "That payment did not complete. No money was taken."})
    zoho_session = str(payment.get("payments_session_id") or "").strip()
    if zoho_session and zoho_session != str(session_id).strip():
        logger.warning("zoho payment %s belongs to session %s, not %s",
                       payment_id, zoho_session, session_id)
        return JSONResponse(status_code=400, content={"ok": False,
                            "error": "That payment does not match this invoice."})
    reference = str(payment.get("reference_number") or payment.get("reference") or "")
    parsed = _parse_payment_reference(reference)
    if parsed and parsed != (int(bid_id), int(invoice_id)):
        logger.warning("zoho payment %s reference %r does not match invoice %s/%s",
                       payment_id, reference, bid_id, invoice_id)
        return JSONResponse(status_code=400, content={"ok": False,
                            "error": "That payment belongs to a different invoice."})

    paid = zoho_payments.paid_amount(payment)
    due = portal_service.amount_due(inv)
    if paid + 0.01 < due:
        return JSONResponse(status_code=400, content={"ok": False,
                            "error": f"Zoho recorded ${paid:,.2f} but ${due:,.2f} is due. "
                                     "Nothing has been marked paid — call the office."})
    try:
        result = _apply_card_payment(
            db, bid_id=bid_id, invoice_id=invoice_id, payment_id=payment_id,
            amount_cents=int(round(paid * 100)), payments_session_id=session_id,
            raw=str(payment)[:4000])
    except Exception as exc:
        logger.warning("recording card payment %s failed: %s", payment_id, exc)
        return JSONResponse(status_code=500, content={"ok": False,
                            "error": "The payment succeeded but could not be recorded. Call the office."})
    if result.get("duplicate"):
        confirmation = portal_service.confirmation_number(payment_id)
        return JSONResponse(content={"ok": True, "confirmation": confirmation,
                                     "redirect": f"/portal/pay/{bid_id}/{invoice_id}"
                                                 f"?paid=1&confirmation={urllib.parse.quote(confirmation)}"})
    portal_service.mark_session_used(db, session_id)
    confirmation = await _notify_card_payment(
        db, bid_id, invoice_id, float(result.get("paid") or paid), payment_id,
        client, inv.get("invoice_number") or f"INV-{invoice_id}")
    return JSONResponse(content={"ok": True, "confirmation": confirmation,
                                 "redirect": f"/portal/pay/{bid_id}/{invoice_id}"
                                             f"?paid=1&confirmation={urllib.parse.quote(confirmation)}"})


@app.post("/portal/pay/{bid_id}/{invoice_id}/claim")
async def portal_pay_claim(bid_id: int, invoice_id: int, request: Request,
                           method: str = Form("zelle"), db=Depends(get_db)):
    """The client says they sent Zelle/ACH. Nothing is marked paid."""
    client = _require_portal_client(request, db)
    if not client:
        return RedirectResponse(url="/portal/login", status_code=status.HTTP_303_SEE_OTHER)
    inv = portal_service.invoice_for_client(
        db, int(client["id"]), client["email"], bid_id, invoice_id)
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found")
    method = "zelle" if (method or "").lower() == "zelle" else "ach"
    due = portal_service.amount_due(inv)
    invoice_number = inv.get("invoice_number") or f"INV-{invoice_id}"
    claim = portal_service.record_claim(
        db, bid_id=bid_id, invoice_id=invoice_id, method=method,
        amount_cents=int(round(due * 100)))
    ref = claim["reference"]
    note = (f"{client.get('name') or client.get('email')} says they sent ${due:,.2f} by "
            f"{method.upper()} for invoice {invoice_number}. Confirmation {ref}. "
            "The office has not confirmed it yet — record it under /pipeline when it lands.")
    try:
        portal_service.post_message(db, bid_id, client["id"], note, role="client")
    except Exception:
        pass
    try:
        cfg = documents_service.smtp_config_from_env()
        await documents_service.send_email(
            cfg, admin_email(),
            f"Payment sent — {ref} — {invoice_number}",
            note + f"\n\nOpen https://{company()['domain']}/bids/{bid_id} to record it.")
        await documents_service.send_email(
            cfg, client.get("email") or "",
            f"Payment notice received — {ref}",
            (f"Hi {(client.get('name') or 'there').split(' ')[0]},\n\n"
             f"We have your notice that ${due:,.2f} was sent by {method.upper()} for "
             f"invoice {invoice_number}.\n\nConfirmation number: {ref}\n\n"
             "This confirms we received your notice, not that the money has landed yet. "
             "The office will mark the invoice paid once it clears.\n\n"
             f"— {company()['name']}\n{company()['phone']}\n"))
    except Exception as exc:
        logger.warning("payment claim email failed for invoice %s: %s", invoice_id, exc)
    return RedirectResponse(
        url=f"/portal/pay/{bid_id}/{invoice_id}?claimed=1&confirmation="
            + urllib.parse.quote(ref),
        status_code=status.HTTP_303_SEE_OTHER)


# --- Click-and-sign contract ---------------------------------------------------
def _sign_contract_pdf(db, bid_id: int) -> tuple[bytes, str]:
    """The unsigned agreement the client is being asked to sign, and its hash."""
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise ValueError("Bid not found")
    try:
        bid_costing.ensure_accounting_schema(db)
        costs = bid_costing.cost_lines(db, bid_id, _BID_COMPANY)
    except Exception:
        costs = []
    try:
        photos = [p for p, _ in _project_photo_paths(db, bid_id)]
    except Exception:
        photos = []
    pdf = build_bid_documents.build_contract(
        dict(bid), costs, photos,
        signature=_package_signature(db, bid_id), client_signature=None)
    return pdf, bid_signing.sha256_of(pdf)


def _sign_link(token: str) -> str:
    return f"https://{company()['domain']}/sign/{token}"


def _client_signature(db, bid_id: int) -> dict | None:
    """The homeowner's drawn acceptance signature, ready for the PDF."""
    try:
        bid_signing.ensure_schema(db)
        row = bid_signing.latest_client(db, bid_id, _BID_COMPANY)
        if not row:
            return None
        png = bid_signing.image_png(db, int(row["id"]))
        if not png:
            return None
        when = row.get("signed_at")
        return {"png": png, "name": row.get("signer_name") or "",
                "date": when.strftime("%Y-%m-%d %H:%M UTC") if hasattr(when, "strftime")
                        else str(when or "")}
    except Exception:
        return None


def _sign_email_body(bid: dict, link: str, expires, contact_name: str) -> str:
    total = _contract_amount(dict(bid))
    when = expires.strftime("%B %d, %Y") if hasattr(expires, "strftime") else str(expires or "")
    return (
        f"Hi {contact_name or 'there'},\n\n"
        f"{company()['name']} has prepared the Renovation Agreement for "
        f"{bid.get('name') or 'your project'} at {bid.get('location') or 'the property'}.\n\n"
        f"Contract total: ${total:,.2f}\n\n"
        "How to sign — it takes about two minutes:\n"
        f"  1. Open this private link: {link}\n"
        "  2. Read the agreement on the page (or download the attached PDF).\n"
        "  3. Type your full name, draw your signature with your finger or mouse,\n"
        "     tick the box confirming you accept the terms, and press Sign.\n"
        "  4. You will get a signed copy and your client portal login straight away.\n\n"
        f"The link is for you and expires on {when}. If it has expired, call or text "
        f"{company()['phone']} and we will send a new one.\n\n"
        f"— {company()['name']}\n{company()['phone']}\n")


async def _send_sign_request(db, bid: dict, to_email: str) -> dict:
    bid_id = int(bid["id"])
    pdf, digest = _sign_contract_pdf(db, bid_id)
    contract_signing.ensure_schema(db)
    row = contract_signing.create_request(
        db, bid_id, sent_to=to_email, document_sha256=digest, company=_BID_COMPANY)
    link = _sign_link(row["token"])
    cfg = documents_service.smtp_config_from_env()
    body = _sign_email_body(dict(bid), link, row["expires_at"],
                            bid.get("contact_name") or "")
    subject = f"Sign your agreement — {bid.get('name') or ('Bid #' + str(bid_id))}"
    sent = await documents_service.send_email(
        cfg, to_email, subject, body, attachment=pdf,
        filename=f"BuildStack-Contract-Bid-{bid_id}.pdf")
    if not sent:
        raise RuntimeError("The signing email could not be sent.")
    try:
        with db.cursor() as cur:
            cur.execute("""
                INSERT INTO comms_logs (direction, channel, sender, recipient, message_body)
                VALUES ('outbound', 'email', %s, %s, %s);
            """, (cfg.get("SMTP_FROM") or "", to_email, body[:4000]))
        db.commit()
    except Exception:
        db.rollback()
    return {"token": row["token"], "link": link, "expires_at": row["expires_at"],
            "sent_to": to_email}


@app.post("/api/bids/{bid_id}/signing/send")
async def bid_signing_send(bid_id: int, request: Request, to_email: str = Form(""),
                           db=Depends(get_db)):
    """Email the client a private click-and-sign link for the agreement."""
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    recipient = (to_email or bid.get("contact_email") or "").strip()
    if "@" not in recipient or " " in recipient:
        return RedirectResponse(
            url=f"/bids/{bid_id}?error=Add+a+contact+email+before+sending+for+signature",
            status_code=status.HTTP_303_SEE_OTHER)
    try:
        sent = await _send_sign_request(db, dict(bid), recipient)
    except Exception as exc:
        logger.warning("signing link send failed for bid %s: %s", bid_id, exc)
        return RedirectResponse(
            url=f"/bids/{bid_id}?error=" + urllib.parse.quote(
                f"Could not send the signing link: {exc}"[:200]),
            status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(
        url=f"/bids/{bid_id}?sign_sent=" + urllib.parse.quote(sent["sent_to"]),
        status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/bids/{bid_id}/signing/revoke")
async def bid_signing_revoke(bid_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    contract_signing.ensure_schema(db)
    contract_signing.revoke(db, bid_id, _BID_COMPANY)
    return RedirectResponse(url=f"/bids/{bid_id}?sign_revoked=1",
                            status_code=status.HTTP_303_SEE_OTHER)


async def _send_portal_credentials(db, bid: dict, *, force: bool = False,
                                  password_override: str = "") -> dict:
    """Create the client account if needed and email the login + portal link."""
    cred = portal_service.ensure_client_for_bid(db, dict(bid))
    portal_service.link_bid(db, int(cred["client_id"]), int(bid["id"]))
    temp = (password_override or cred.get("password") or "").strip()
    email = cred["email"]
    link = f"https://{company()['domain']}/portal/login"
    if temp:
        body = (
            f"Hi {(bid.get('contact_name') or 'there').split(' ')[0]},\n\n"
            f"Thank you — the agreement for {bid.get('name') or 'your project'} is signed.\n\n"
            f"Your {company()['name']} client portal is ready. It shows the contract, "
            "invoices, progress photos and messages with the office, and it lets you "
            "pay an invoice by card.\n\n"
            f"  Sign in: {link}\n"
            f"  Email: {email}\n"
            f"  Temporary password: {temp}\n\n"
            "You will be asked to choose your own password the first time you sign in. "
            "If you forget it later, use “Forgot password?” on the sign-in page.\n\n"
            f"— {company()['name']}\n{company()['phone']}\n")
        subject = "Your client portal login — signed agreement"
    else:
        body = (
            f"Hi {(bid.get('contact_name') or 'there').split(' ')[0]},\n\n"
            f"Thank you — the agreement for {bid.get('name') or 'your project'} is signed.\n\n"
            f"Your client portal is at {link}. Sign in with {email} and your existing "
            "password. If you have forgotten it, use “Forgot password?” on that page.\n\n"
            f"— {company()['name']}\n{company()['phone']}\n")
        subject = "Your signed agreement and client portal"
    cfg = documents_service.smtp_config_from_env()
    sent = await documents_service.send_email(cfg, email, subject, body)
    if not sent:
        raise RuntimeError("The portal email could not be sent.")
    try:
        with db.cursor() as cur:
            cur.execute("""
                INSERT INTO comms_logs (direction, channel, sender, recipient, message_body)
                VALUES ('outbound', 'email', %s, %s, %s);
            """, (cfg.get("SMTP_FROM") or "", email, body[:4000]))
        db.commit()
    except Exception:
        db.rollback()
    return {"email": email, "created": cred.get("created"),
            "temporary": bool(temp)}


@app.post("/api/bids/{bid_id}/signing/credentials")
async def bid_signing_credentials(bid_id: int, request: Request, reset: str = Form(""),
                                  db=Depends(get_db)):
    """Resend the client's portal login. With reset=1, issue a new temporary password."""
    require_admin(request)
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    try:
        if (reset or "").strip().lower() in ("1", "on", "true", "yes"):
            cred = portal_service.ensure_client_for_bid(db, dict(bid))
            password = portal_service.temporary_password()
            portal_service.set_password(db, int(cred["client_id"]), password, must_change=True)
            result = await _send_portal_credentials(
                db, dict(bid), password_override=password)
        else:
            result = await _send_portal_credentials(db, dict(bid))
    except Exception as exc:
        logger.warning("portal credentials send failed for bid %s: %s", bid_id, exc)
        return RedirectResponse(
            url=f"/bids/{bid_id}?error=" + urllib.parse.quote(
                f"Could not send the login: {exc}"[:200]),
            status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(
        url=f"/bids/{bid_id}?portal_sent=" + urllib.parse.quote(result["email"]),
        status_code=status.HTTP_303_SEE_OTHER)


def _complete_signed_contract(db, bid_id: int, *, signer_name: str, signer_email: str,
                              request_id: int) -> dict:
    """Everything that must happen once, after the client accepts.

    Won bid -> job card (active, deliberately with no crew assigned) -> 30%
    deposit invoice -> ledger -> Zoho Books -> portal account. Each step is
    individually guarded so one downstream failure cannot leave the bid
    unsigned on the board.
    """
    bid = bid_opportunities.get_bid(db, bid_id, _BID_COMPANY)
    if not bid:
        raise ValueError("Bid not found")
    out = {"bid_id": bid_id, "project_id": None, "invoice_id": None,
           "portal_email": None, "errors": []}

    try:
        bid_opportunities.set_status(db, bid_id, "won", _BID_COMPANY)
    except Exception as exc:
        out["errors"].append(f"status: {exc}")

    # The crew portal lists jobs from project_assignments. Creating the project
    # with no assignment is exactly "unassigned until the owner assigns it".
    try:
        bid_costing.ensure_accounting_schema(db)
        out["project_id"] = bid_costing.convert_bid_to_project(db, bid_id, _BID_COMPANY)
    except Exception as exc:
        out["errors"].append(f"project: {exc}")

    # A signed contract is a 30% deposit receivable. Under the accrual model
    # the deposit invoice is what reaches the books; the whole contract is not
    # recognised as revenue until billed.
    try:
        invoice = bid_deposit.ensure_deposit_invoice(db, dict(bid), _BID_COMPANY)
        if invoice:
            out["invoice_id"] = int(invoice["id"])
            if str(invoice.get("status") or "") in ("draft", ""):
                bid_costing.set_invoice_status(db, invoice["id"], "sent", _BID_COMPANY)
            ledger_sync.ensure_schema(db)
            ledger_sync.sync_invoice(db, invoice["id"], _BID_COMPANY)
            try:
                zoho_books_sync.push_invoice_to_zoho(db, bid_id, dict(invoice))
            except Exception as exc:
                logger.warning("zoho books push failed for signed bid %s: %s", bid_id, exc)
    except Exception as exc:
        out["errors"].append(f"deposit invoice: {exc}")

    try:
        cred = portal_service.ensure_client_for_bid(db, dict(bid))
        portal_service.link_bid(db, int(cred["client_id"]), bid_id)
        out["portal_email"] = cred["email"]
        out["portal_created"] = cred.get("created")
        out["temporary_password"] = cred.get("password")
    except Exception as exc:
        out["errors"].append(f"portal account: {exc}")
    return out


async def _email_signed_contract(db, bid: dict, result: dict, *, signer_name: str,
                                 signer_email: str) -> bool:
    """A copy of the signed agreement back to the owner, with what happened."""
    bid_id = int(bid["id"])
    try:
        pdf = build_bid_documents.build_contract(
            dict(bid),
            bid_costing.cost_lines(db, bid_id, _BID_COMPANY),
            [p for p, _ in _project_photo_paths(db, bid_id)],
            signature=_package_signature(db, bid_id),
            client_signature=_client_signature(db, bid_id))
    except Exception as exc:
        logger.warning("signed contract PDF build failed for bid %s: %s", bid_id, exc)
        pdf = None
    lines = [
        f"{signer_name} signed and accepted the agreement for "
        f"{bid.get('name') or ('Bid #' + str(bid_id))}.",
        f"Signer: {signer_name} <{signer_email}>",
        f"Project: #{result.get('project_id')} (active, no crew assigned yet)",
        f"Deposit invoice: #{result.get('invoice_id')} raised and posted to the ledger",
        f"Portal login: {result.get('portal_email') or 'not created'}",
    ]
    if result.get("errors"):
        lines.append("Needs attention: " + "; ".join(result["errors"]))
    lines.append(f"Open https://{company()['domain']}/bids/{bid_id}")
    body = "\n".join(lines)
    try:
        cfg = documents_service.smtp_config_from_env()
        await documents_service.send_email(
            cfg, admin_email(),
            f"Signed: {bid.get('name') or ('Bid #' + str(bid_id))} — {signer_name}",
            body, attachment=pdf,
            filename=f"BuildStack-Contract-Signed-Bid-{bid_id}.pdf")
        return True
    except Exception as exc:
        logger.warning("signed contract email failed for bid %s: %s", bid_id, exc)
        return False


@app.get("/sign/{token}", response_class=HTMLResponse)
async def sign_contract_page(token: str, request: Request, db=Depends(get_db)):
    contract_signing.ensure_schema(db)
    row = contract_signing.by_token(db, token)
    if not row:
        return templates.TemplateResponse(request=request, name="sign_contract.html", context={
            "expired": True, "token": token})
    if row.get("signed_at"):
        return RedirectResponse(url=f"/sign/{token}/done", status_code=status.HTTP_303_SEE_OTHER)
    bid = bid_opportunities.get_bid(db, row["bid_id"], row["company"])
    if not bid:
        return templates.TemplateResponse(request=request, name="sign_contract.html", context={
            "expired": True, "token": token})
    total = _contract_amount(dict(bid))
    return templates.TemplateResponse(request=request, name="sign_contract.html", context={
        "expired": False, "token": token, "bid": bid, "total": total,
        "deposit": round(total * bid_package_pdf.DEPOSIT_PCT / 100.0, 2),
        "progress": round(total * bid_package_pdf.PROGRESS_PCT / 100.0, 2),
        "final": round(total - round(total * bid_package_pdf.DEPOSIT_PCT / 100.0, 2)
                       - round(total * bid_package_pdf.PROGRESS_PCT / 100.0, 2), 2),
        "expires_at": row.get("expires_at"),
        "contact_name": bid.get("contact_name") or "",
        "contact_email": bid.get("contact_email") or "",
        "error": request.query_params.get("error", ""),
    })


@app.get("/sign/{token}/contract.pdf")
async def sign_contract_pdf(token: str, request: Request, db=Depends(get_db)):
    contract_signing.ensure_schema(db)
    row = contract_signing.by_token(db, token)
    if not row:
        raise HTTPException(status_code=404, detail="This signing link has expired")
    pdf, _digest = _sign_contract_pdf(db, row["bid_id"])
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition":
                             f'inline; filename="BuildStack-Contract-Bid-{row["bid_id"]}.pdf"',
                             "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})


@app.post("/sign/{token}")
async def sign_contract_submit(token: str, request: Request, signature: str = Form(""),
                               signer_name: str = Form(""), signer_email: str = Form(""),
                               agree: str = Form(""), db=Depends(get_db)):
    contract_signing.ensure_schema(db)
    row = contract_signing.by_token(db, token)
    if not row:
        return RedirectResponse(url=f"/sign/{token}?error=" + urllib.parse.quote(
            "This signing link has expired. Ask the office for a new one."),
            status_code=status.HTTP_303_SEE_OTHER)
    if row.get("signed_at"):
        return RedirectResponse(url=f"/sign/{token}/done", status_code=status.HTTP_303_SEE_OTHER)
    if not (agree or "").strip():
        return RedirectResponse(url=f"/sign/{token}?error=" + urllib.parse.quote(
            "Tick the box confirming you accept the agreement."),
            status_code=status.HTTP_303_SEE_OTHER)
    bid = bid_opportunities.get_bid(db, row["bid_id"], row["company"])
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    email = (signer_email or bid.get("contact_email") or "").strip()
    ip = request.client.host if request.client else ""
    agent = request.headers.get("user-agent", "")
    try:
        saved = bid_signing.save(
            db, row["bid_id"], signature_data=signature, signer_name=signer_name,
            signer_email=email, document_sha256=row.get("document_sha256") or "",
            ip=ip, user_agent=agent, company=row["company"], signer_role="client")
    except ValueError as exc:
        return RedirectResponse(url=f"/sign/{token}?error=" + urllib.parse.quote(str(exc)),
                                status_code=status.HTTP_303_SEE_OTHER)
    claimed = contract_signing.mark_signed(
        db, int(row["id"]), signature_id=int(saved["id"]), signer_name=signer_name,
        signer_email=email, ip=ip, user_agent=agent)
    if not claimed:
        return RedirectResponse(url=f"/sign/{token}/done", status_code=status.HTTP_303_SEE_OTHER)

    try:
        result = _complete_signed_contract(
            db, int(row["bid_id"]), signer_name=signer_name,
            signer_email=email, request_id=int(row["id"]))
    except Exception as exc:
        logger.warning("post-signature work failed for bid %s: %s", row["bid_id"], exc)
        result = {"project_id": None, "invoice_id": None, "portal_email": None,
                  "errors": [str(exc)]}

    try:
        await _email_signed_contract(db, dict(bid), result,
                                     signer_name=signer_name, signer_email=email)
    except Exception as exc:
        logger.warning("owner signed-copy email failed for bid %s: %s", row["bid_id"], exc)
    try:
        await _send_portal_credentials(
            db, dict(bid),
            password_override=(result.get("temporary_password") or ""))
    except Exception as exc:
        logger.warning("client portal credentials failed for bid %s: %s", row["bid_id"], exc)
    return RedirectResponse(url=f"/sign/{token}/done", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/sign/{token}/done", response_class=HTMLResponse)
async def sign_contract_done(token: str, request: Request, db=Depends(get_db)):
    return templates.TemplateResponse(request=request, name="sign_done.html", context={
        "token": token,
        "portal_link": f"https://{company()['domain']}/portal/login",
        "phone": company()["phone"],
    })


# --- Crew: change and recover a PIN --------------------------------------------
CREW_RESET_PURPOSE = "crew_reset"


def _crew_by_identifier(db, identifier: str):
    ident = (identifier or "").strip()
    if not ident:
        return None
    with db.cursor() as cur:
        if "@" in ident:
            cur.execute("SELECT * FROM crew WHERE LOWER(email) = LOWER(%s) AND is_active = TRUE "
                        "ORDER BY id DESC LIMIT 1;", (ident,))
        else:
            digits = "".join(ch for ch in ident if ch.isdigit())
            cur.execute("SELECT * FROM crew WHERE REGEXP_REPLACE(phone, '[^0-9]', '', 'g') = %s "
                        "AND is_active = TRUE ORDER BY id DESC LIMIT 1;", (digits,))
        return cur.fetchone()


def _crew_store_otp(db, crew_id: int, email: str, code: str) -> None:
    with db.cursor() as cur:
        cur.execute("""
            UPDATE login_otps SET consumed = TRUE
             WHERE role = 'worker' AND actor_id = %s AND purpose = %s AND consumed = FALSE;
        """, (int(crew_id), CREW_RESET_PURPOSE))
        cur.execute("""
            INSERT INTO login_otps (role, actor_id, email, code_hash, purpose, expires_at)
            VALUES ('worker', %s, %s, %s, %s, now() + interval '10 minutes');
        """, (int(crew_id), (email or "")[:255], auth_service.hash_otp(code), CREW_RESET_PURPOSE))
    db.commit()


def _crew_verify_otp(db, crew_id: int, code: str) -> tuple[bool, str]:
    with db.cursor() as cur:
        cur.execute("""
            SELECT * FROM login_otps
             WHERE role = 'worker' AND actor_id = %s AND purpose = %s AND consumed = FALSE
             ORDER BY id DESC LIMIT 1;
        """, (int(crew_id), CREW_RESET_PURPOSE))
        row = cur.fetchone()
        if not row:
            return False, "That code has expired. Request a new one."
        expires = row.get("expires_at")
        if expires is not None and getattr(expires, "tzinfo", None) is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires and expires < datetime.now(timezone.utc):
            return False, "That code has expired. Request a new one."
        if int(row.get("attempts") or 0) >= auth_service.MAX_OTP_ATTEMPTS:
            return False, "Too many attempts. Request a new code."
        if not auth_service.verify_otp((code or "").strip(), row.get("code_hash") or ""):
            cur.execute("UPDATE login_otps SET attempts = attempts + 1 WHERE id = %s;", (row["id"],))
            db.commit()
            return False, "That code is not correct."
        cur.execute("UPDATE login_otps SET consumed = TRUE WHERE id = %s;", (row["id"],))
    db.commit()
    return True, ""


async def _deliver_crew_code(row: dict, code: str) -> tuple[bool, str]:
    cfg = _smtp_cfg()
    to = (row.get("email") or "").strip()
    if not to:
        return False, "There is no email on file for you. Call the office to reset your PIN."
    if not (cfg.get("from") or "").strip():
        print(f"[crew OTP] email not configured — code for {to}: ***REDACTED***", flush=True)
        return False, "Email delivery is not set up. Call the office."
    name = (row.get("name") or "there").split()[0]
    body = (
        f"Hi {name},\n\nUse this code to choose a new PIN:\n\n    {code}\n\n"
        "It expires in 10 minutes and works once. If you did not ask for this, ignore it — "
        "your PIN has not changed.\n\n"
        f"— {company()['name']}\n{company()['phone']}\n")
    try:
        await documents_service.send_email(
            {"SMTP_FROM": cfg["from"], "SMTP_NAME": cfg["name"]},
            to, f"Your {cfg['name']} crew PIN reset code", body)
        return True, ""
    except Exception as e:
        logger.warning("crew reset code email failed for %s: %s", to, e)
        return False, "We could not send the email. Call the office."


def _valid_pin(pin: str) -> bool:
    return 4 <= len((pin or "").strip()) <= 6 and (pin or "").strip().isdigit()


@app.get("/crew/account", response_class=HTMLResponse)
async def crew_account_page(request: Request, db=Depends(get_db)):
    worker = current_worker(request)
    if not worker:
        return RedirectResponse(url="/crew", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("SELECT id, name, phone, email, role FROM crew WHERE id = %s;",
                    (worker.get("id"),))
        row = cur.fetchone()
    return templates.TemplateResponse(request=request, name="crew_account.html", context={
        "worker": row or worker,
        "error": request.query_params.get("error", ""),
        "ok": request.query_params.get("ok", ""),
        "has_email": bool((row or {}).get("email")),
    })


@app.post("/crew/account/pin")
async def crew_account_pin(request: Request, current: str = Form(""), pin: str = Form(""),
                           confirm: str = Form(""), db=Depends(get_db)):
    worker = require_worker(request)
    back = "/crew/account"
    with db.cursor() as cur:
        cur.execute("SELECT id, name, pin_hash FROM crew WHERE id = %s AND is_active = TRUE;",
                    (worker.get("id"),))
        row = cur.fetchone()
    if not row or not _verify_pin((current or "").strip(), row.get("pin_hash") or ""):
        return RedirectResponse(url=back + "?error=" + urllib.parse.quote("Current PIN is incorrect."),
                                status_code=status.HTTP_303_SEE_OTHER)
    if (pin or "").strip() != (confirm or "").strip():
        return RedirectResponse(url=back + "?error=" + urllib.parse.quote("The new PINs do not match."),
                                status_code=status.HTTP_303_SEE_OTHER)
    if not _valid_pin(pin):
        return RedirectResponse(url=back + "?error=" + urllib.parse.quote("PIN must be 4-6 digits."),
                                status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("UPDATE crew SET pin_hash = %s WHERE id = %s;",
                    (_hash_pin(pin.strip()), int(row["id"])))
        db.commit()
    return RedirectResponse(url=back + "?ok=1", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/crew/forgot", response_class=HTMLResponse)
async def crew_forgot_page(request: Request):
    return templates.TemplateResponse(request=request, name="crew_forgot.html", context={
        "error": request.query_params.get("error", ""),
        "sent": request.query_params.get("sent", ""),
        "identifier": request.query_params.get("identifier", ""),
    })


@app.post("/crew/forgot")
async def crew_forgot_submit(request: Request, identifier: str = Form(""), db=Depends(get_db)):
    ident = (identifier or "").strip()
    # Use _client_ip to respect x-forwarded-for/cf-connecting-ip behind proxies.
    keys = (f"crew-forgot:{ident.lower()}", f"crew-forgot-ip:{_client_ip(request)}")
    if login_throttle.locked(db, *keys):
        return RedirectResponse(
            url="/crew/forgot?error=" + urllib.parse.quote("Too many requests. Try again later."),
            status_code=status.HTTP_303_SEE_OTHER)
    login_throttle.fail(db, *keys)
    row = _crew_by_identifier(db, ident)
    if row:
        code = auth_service.generate_otp()
        _crew_store_otp(db, int(row["id"]), row.get("email") or "", code)
        ok, err = await _deliver_crew_code(row, code)
        if not ok:
            return RedirectResponse(url="/crew/forgot?error=" + urllib.parse.quote(err),
                                    status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(
        url="/crew/forgot?sent=1&identifier=" + urllib.parse.quote(ident),
        status_code=status.HTTP_303_SEE_OTHER)


@app.get("/crew/reset", response_class=HTMLResponse)
async def crew_reset_page(request: Request):
    return templates.TemplateResponse(request=request, name="crew_reset.html", context={
        "error": request.query_params.get("error", ""),
        "identifier": request.query_params.get("identifier", ""),
    })


@app.post("/crew/reset")
async def crew_reset_submit(request: Request, identifier: str = Form(""), code: str = Form(""),
                            pin: str = Form(""), confirm: str = Form(""),
                            db=Depends(get_db)):
    ident = (identifier or "").strip()
    back = "/crew/reset?identifier=" + urllib.parse.quote(ident)
    row = _crew_by_identifier(db, ident)
    if not row:
        return RedirectResponse(url=back + "&error=" + urllib.parse.quote("That code is not valid."),
                                status_code=status.HTTP_303_SEE_OTHER)
    if (pin or "").strip() != (confirm or "").strip():
        return RedirectResponse(url=back + "&error=" + urllib.parse.quote("The new PINs do not match."),
                                status_code=status.HTTP_303_SEE_OTHER)
    if not _valid_pin(pin):
        return RedirectResponse(url=back + "&error=" + urllib.parse.quote("PIN must be 4-6 digits."),
                                status_code=status.HTTP_303_SEE_OTHER)
    ok, reason = _crew_verify_otp(db, int(row["id"]), code)
    if not ok:
        return RedirectResponse(url=back + "&error=" + urllib.parse.quote(reason),
                                status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("UPDATE crew SET pin_hash = %s WHERE id = %s;",
                    (_hash_pin(pin.strip()), int(row["id"])))
        db.commit()
    return RedirectResponse(url="/crew?error=" + urllib.parse.quote(
        "PIN changed. Sign in with your new PIN."), status_code=status.HTTP_303_SEE_OTHER)


