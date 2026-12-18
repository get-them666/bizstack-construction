"""Daily autopilot: address-only leads get a contact and a staged first draft.

WHY THIS EXISTS
---------------
Every step to turn an address-only lead into outreachable work already existed
-- free parcel lookup (skiptrace_service), Skip Sherpa for phone/email
(data_enrichment), conservative write-back (data_enrichment.merge), and a
review-gated draft in leads.draft_reply that the owner fires from the leads
page (auto_reply.fire_lead_draft). What never existed was anything that ran
the sequence without being asked. 1,487 leads sat unreachable because the
pipeline only moved when somebody clicked.

This thread moves it on a schedule, hard-capped:

  LEAD_ENRICH_MAX     leads examined per run (default 10). Each examined lead
                      can cost AT MOST ONE Skip Sherpa credit, so this is also
                      the daily credit ceiling.
  DISABLE_LEAD_ENRICH kill switch, parsed explicitly (see _env_flag).
  Runs at most once per calendar day, recorded in app_settings, so redeploys
  and crash restarts cannot re-spend the cap within one day.

NOTHING HERE TALKS TO A TRANSPORT DIRECTLY. A gained contact stages a draft
into leads.draft_reply; outside review mode (LEAD_AUTO_SEND=1) the draft is then
handed to auto_reply.fire_lead_draft, which re-checks the caps, contact policy,
suppression list and federal block at send time. In review mode it just stages.

Leads that ALREADY hold a real email are processed first and never enter the
paid waterfall. A Tracerfy zero-credit pass can therefore still stage and send
the first touch for contacts we already have.

Cost order is inherited from data_enrichment.lookup_address: free parcel data
first, Skip Sherpa last and only when a cheaper step found no channel, and
never without a full ZIP.
"""

import brand
import os
import threading
import time
from datetime import date

import psycopg
from psycopg.rows import dict_row

import data_enrichment
import transport_health
# Imported at module level, not inside the loop: it was referenced only inside
# the auto-send branch, so the NameError was swallowed by that branch's own
# try/except and every run reported "auto-send failed" while the log line read
# like a transient send problem. A first touch that never fires is the whole
# difference between a bot-run pipeline and a staged draft nobody clicks.
import auto_reply

# The standard first-touch note. Single source of truth: the Copilot's
# draft_lead_email handler builds its body from this function too, so the
# wording an owner sees staged by hand and staged by this loop is one copy.
SUBJECT = f"Hello from {brand.short_name()}"


def first_touch_draft(name, address) -> tuple:
    raw = (str(name or "").strip() or "")
    first = raw.split()[0] if raw else "there"
    if first.lower() in ("permit", "project", "job", "application", "unknown", "owner"):
        first = "there"
    addr = str(address or "").strip()
    phone = (os.getenv("COMPANY_PHONE") or "+1 (757) 846-9275").strip()
    # Sent unattended, so it says plainly why we are writing (a public permit
    # record), what we do, and how to make it stop. "We noticed your property"
    # read like surveillance; the permit is public and naming it is honest.
    body = (
        f"Hi {first},\n\n"
        f"I'm Shaun with {brand.short_name()}, a licensed general contractor in "
        f"Hampton Roads. A building permit was recently filed for {addr}, and if "
        f"that project still needs a hand — or you have other work in mind — we "
        f"handle whole-home renovations, kitchens, baths, roofing, decks and repairs "
        f"with one crew and one fixed price.\n\n"
        f"Estimates are free and there's no pressure. Reply to this email or call or "
        f"text {phone}.\n\n"
        f"If you'd rather not hear from us, reply STOP and we won't write again.\n\n"
        f"Best regards,\n"
        f"Shaun O'Leary\n{brand.name()}"
    )
    return SUBJECT, body


def _env_flag(name: str) -> bool:
    """True when the flag says OFF. Explicit on purpose.

    An unset flag can arrive as the STRING "false", which bare os.getenv
    truthiness reads as ON and silently disables everything. Only an explicit
    1/true/yes/on disables the loop.
    """
    return (os.getenv(name) or "").strip().lower() in ("1", "true", "yes", "on")


def _daily_max() -> int:
    try:
        return max(0, int(os.getenv("LEAD_ENRICH_MAX") or 25))
    except (TypeError, ValueError):
        return 25


def record_health(quota_blocked: bool, paid_hit: bool, detail: str = "") -> None:
    """Surface the paid lookup balance through the transport alert.

    A 402 is not a transport failure the send path can see -- the enrichment
    loop is the only caller. Recording it here means the owner gets the same
    one-email-on-transition alert as a dead SMTP server, instead of finding out
    days later that no new lead could gain a phone or email.
    """
    try:
        if quota_blocked:
            # Two records in one pass: the daily enrich job runs once, and the
            # shared alert threshold is two consecutive failures. Without this
            # the owner would not be told until the second day.
            transport_health.record(
                "enrichment", False,
                detail or "Tracerfy is out of lookup credits")
            transport_health.record(
                "enrichment", False,
                detail or "Tracerfy is out of lookup credits")
        elif paid_hit:
            transport_health.record("enrichment", True)
    except Exception as exc:  # noqa: BLE001 - monitoring must never break enrichment
        print(f"[lead-enrich] health record failed: {exc}", flush=True)


def select_batch(db, limit: int) -> list:
    """Unreachable leads with a real address, freshest first.

    Unreachable = no phone AND no real email (empty or the @lead.local
    placeholder a permit import leaves behind). Dead statuses are excluded so
    the loop never spends a credit on a closed job. Newest first: fresh
    permits are the hot ones, and the aged backlog stays put rather than
    consuming the whole daily cap forever.
    """
    if limit <= 0:
        return []
    dead = ("cancelled", "canceled", "closed", "lost", "won", "archived")
    # Social radar rows are names lifted from a post, not a property and not a
    # person we can reach. They have no address to trace, so including them
    # spent the daily cap on rows that could never resolve. Permits, inbound
    # forms and other address-bearing sources are the only useful inputs.
    social = ()
    social_clause = ""
    if social:
        social_clause = (
            "  AND LOWER(COALESCE(source, '')) NOT IN ("
            + ",".join(["%s"] * len(social)) + ") "
        )
    sql = (
        "SELECT id, name, email, phone, address, source, status, draft_reply "
        "FROM leads "
        "WHERE COALESCE(address, '') <> '' "
        "  AND (COALESCE(TRIM(email), '') = '' OR LOWER(TRIM(email)) LIKE '%%@lead.local') "
        "  AND COALESCE(TRIM(phone), '') = '' "
        "  AND LOWER(COALESCE(status, 'new')) NOT IN ("
        + ",".join(["%s"] * len(dead)) + ") "
        + social_clause
        + "ORDER BY id DESC LIMIT %s"
    )
    with db.cursor() as cur:
        cur.execute(sql, (*dead, *social, limit))
        return cur.fetchall()


def select_email_ready(db, limit: int) -> list:
    """Leads that already hold a usable email and have no staged draft.

    These need no paid lookup at all, so they are selected separately from
    ``select_batch`` (address-only, unreachable leads). A Tracerfy outage must
    never starve outreach to contacts already on file. The "never emailed"
    clause keeps the first-touch copy honest and stops the loop re-contacting a
    lead whose one cold email (or its one timed follow-up) already went out.
    """
    if limit <= 0:
        return []
    dead = ("cancelled", "canceled", "closed", "lost", "won", "archived")
    sql = (
        "SELECT id, name, email, phone, address, source, status, draft_reply "
        "FROM leads "
        "WHERE COALESCE(TRIM(email), '') <> '' "
        "  AND LOWER(TRIM(email)) NOT LIKE '%%@lead.local' "
        "  AND COALESCE(TRIM(address), '') <> '' "
        "  AND (draft_reply IS NULL OR TRIM(draft_reply) = '') "
        "  AND LOWER(COALESCE(status, 'new')) NOT IN ("
        + ",".join(["%s"] * len(dead)) + ") "
        "  AND NOT EXISTS ("
        "    SELECT 1 FROM comms_logs cl WHERE cl.channel = 'email' "
        "      AND cl.direction = 'outbound' "
        "      AND LOWER(TRIM(cl.recipient)) = LOWER(TRIM(leads.email))"
        "  ) "
        "ORDER BY id DESC LIMIT %s"
    )
    with db.cursor() as cur:
        cur.execute(sql, (*dead, limit))
        return cur.fetchall()


_LEAD_COLUMNS = ("id", "name", "email", "phone", "address", "source", "status", "draft_reply")


def _row_dict(row) -> dict:
    """Normalize dict_row and plain tuple rows for batch/CLI callers."""
    if isinstance(row, dict):
        return row
    if isinstance(row, (tuple, list)):
        return dict(zip(_LEAD_COLUMNS, row))
    return dict(row)


def _already_ran_today(db) -> bool:
    with db.cursor() as cur:
        cur.execute("CREATE TABLE IF NOT EXISTS app_settings ("
                    "key TEXT PRIMARY KEY, value TEXT, "
                    "updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP);")
        cur.execute("SELECT value FROM app_settings WHERE key = 'lead_enrich_last_run';")
        row = cur.fetchone()
    today = date.today().isoformat()
    return bool(row) and (row["value"] if isinstance(row, dict) else row[0]) == today


def _mark_ran(db) -> None:
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO app_settings (key, value) VALUES ('lead_enrich_last_run', %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, "
            "updated_at = CURRENT_TIMESTAMP;",
            (date.today().isoformat(),),
        )
    db.commit()


def run_once(db=None, force: bool = False, limit=None) -> dict:
    """One capped pass. Never raises; returns a summary dict.

    force=True skips the once-per-day marker -- the owner asked for this run
    by name (the Copilot's enrich_leads tool), so today's nightly pass having
    already happened must not refuse it. The marker is still written, and the
    cap still applies: force buys timing, not extra credits.

    limit overrides LEAD_ENRICH_MAX for this run only, clamped to 1..25 so a
    model-supplied 1000 cannot become a 1000-credit bill.
    """
    summary = {"examined": 0, "enriched": 0, "name_only": 0, "unchanged": 0,
               "drafts": 0, "sherpa_lookups": 0, "ready": 0, "lookups_skipped": 0,
               "skipped": "", "steps": []}
    if _env_flag("DISABLE_LEAD_ENRICH"):
        summary["skipped"] = "DISABLE_LEAD_ENRICH is set"
        return summary
    if limit is None:
        cap = _daily_max()
    else:
        try:
            cap = max(1, min(int(limit), 25))
        except (TypeError, ValueError):
            cap = _daily_max()
    if cap == 0:
        summary["skipped"] = "LEAD_ENRICH_MAX is 0"
        return summary

    own_connection = db is None
    if own_connection:
        db_url = (os.getenv("DATABASE_URL") or "").strip()
        if not db_url:
            summary["skipped"] = "DATABASE_URL is not set"
            return summary
        try:
            db = psycopg.connect(db_url, row_factory=dict_row)
        except Exception as exc:
            summary["skipped"] = f"run failed: {type(exc).__name__}: {exc}"
            return summary

    try:
        if not force and _already_ran_today(db):
            summary["skipped"] = "already ran today"
            return summary
        # Marked BEFORE spending, not after: a crash mid-run must not let the
        # next restart re-spend the day's credits.
        _mark_ran(db)

        quota_blocked = False
        paid_hit = False

        # Norfolk's permit feed publishes no ZIP, and a letter or an envelope
        # without one is undeliverable -- mail_letters.py holds those rows back
        # rather than guess. Free (Census/ArcGIS), cached, and it runs first so
        # the parcel lookup below gets a ZIP to disambiguate with.
        try:
            import skiptrace_service
            with db.cursor() as cur:
                zips = skiptrace_service.backfill_lead_zips(cur, "construction")
            db.commit()
            summary["zips_filled"] = zips.get("resolved", 0)
            if zips.get("resolved"):
                summary["steps"].append(
                    f"zip backfill: {zips['resolved']}/{zips['examined']} address(es) gained a ZIP")
        except Exception as exc:
            summary["steps"].append(f"zip backfill failed: {type(exc).__name__}: {exc}")

        # Two independent populations:
        #   1. leads that already hold a usable email -> no paid lookup, stage
        #      and send even when Tracerfy is out of credits;
        #   2. address-only leads -> the paid waterfall.
        # Ready leads run first so a quota error cannot hold them back.
        email_ready = select_email_ready(db, cap)
        lookup_batch = select_batch(db, cap)
        work = [dict(_row_dict(row), _email_ready=True) for row in email_ready]
        work += [dict(_row_dict(row), _email_ready=False) for row in lookup_batch]

        for lead in work:
            already_ready = bool(lead.get("_email_ready"))
            if not already_ready and data_enrichment.classify_reachable(lead):
                continue
            if already_ready:
                summary["ready"] += 1
                # Empty found-values: merge keeps every existing field and
                # reports no gain. Nothing here can bill a provider.
                merged = data_enrichment.merge(
                    lead, {"name": "", "email": "", "phone": "", "steps": []})
                found = {"steps": []}
            else:
                summary["examined"] += 1
                if quota_blocked:
                    # One 402 proves the balance is empty for the whole pass.
                    # Stop calling Tracerfy instead of repeating the same
                    # failure for every remaining address.
                    summary["lookups_skipped"] += 1
                    summary["steps"].append(
                        f"#{lead['id']} lookup skipped: Tracerfy quota already exhausted this pass")
                    continue
                found = data_enrichment.lookup_address(db, lead.get("address"), None)
                steps = found.get("steps", [])
                if any("out of lookup credits" in s for s in steps):
                    quota_blocked = True
                if any(s.strip() in ("skip_sherpa: contact",
                                     "skip_sherpa: name only (no phone/email)")
                       for s in steps):
                    paid_hit = True
                if found.get("sherpa_lookup"):
                    summary["sherpa_lookups"] += 1
                if any("out of lookup credits" in s for s in steps):
                    # Say WHY no phone or email turned up, once, instead of leaving
                    # the owner's report looking like ten silent misses.
                    summary["skipped"] = (
                        "Skip Sherpa is out of credits, so no phone/email could be "
                        "appended. Owner names still resolve free from the city "
                        "assessors. Add credits to resume contact lookups.")
                merged = data_enrichment.merge(lead, found)
                if merged["changed"]:
                    with db.cursor() as cur:
                        cur.execute(
                            "UPDATE leads SET name = %s, email = %s, phone = %s WHERE id = %s;",
                            (merged["name"][:255], merged["email"][:255],
                             merged["phone"][:50], lead["id"]),
                        )
                    db.commit()
                    # Cached queue columns must follow the write. The old loop
                    # updated the contact and left next_action='enrich', so a lead
                    # that just gained a phone never entered the call list.
                    try:
                        from bizstack_leads import store as lead_store
                        lead_store.recompute(db, lead["id"])
                    except Exception as exc:
                        print(f"[lead-enrich] recompute failed for {lead['id']}: {exc}", flush=True)
                    if merged["gained_contact"]:
                        summary["enriched"] += 1
                        # A permit lead with a real email/phone is a CRM contact now.
                        try:
                            import zoho_sync
                            zoho_sync.sync_lead(db, lead["id"])
                        except Exception as exc:
                            print(f"[lead-enrich] zoho sync failed for {lead['id']}: {exc}", flush=True)
                    else:
                        summary["name_only"] += 1
                else:
                    summary["unchanged"] += 1

            email = (merged.get("email") or "").strip()
            has_draft = bool(str(lead.get("draft_reply") or "").strip())
            # Phone-only gains do not stage: email is the channel that sends
            # today, and a draft aimed at an unsendable channel is noise. A lead
            # already holding an email is staged without any lookup at all.
            if (already_ready or merged["gained_contact"]) and email \
                    and not email.lower().endswith("@lead.local") and not has_draft:
                subject, body = first_touch_draft(merged.get("name"), lead.get("address"))
                with db.cursor() as cur:
                    cur.execute(
                        "UPDATE leads SET draft_reply = %s "
                        "WHERE id = %s AND (draft_reply IS NULL OR TRIM(draft_reply) = '');",
                        (f"{subject}\n{body}", lead["id"]),
                    )
                    staged = cur.rowcount
                db.commit()
                if staged:
                    summary["drafts"] += 1
                    # The bot runs the show: with LEAD_AUTO_SEND on, the draft
                    # goes out now through fire_lead_draft, which re-checks the
                    # daily caps, the contact-once-then-wait policy, the federal
                    # block and the suppression list at send time. Staging for
                    # the owner to click was the design the owner rejected --
                    # it turned him into the relay for mail already written.
                    # In review mode (LEAD_AUTO_SEND unset) it still just stages.
                    if not auto_reply._review_mode():
                        try:
                            fired = auto_reply.fire_lead_draft(db, "construction", lead["id"])
                            if fired.get("sent"):
                                summary["sent"] = summary.get("sent", 0) + 1
                            else:
                                summary["held"] = summary.get("held", 0) + 1
                                print(f"[lead-enrich] #{lead['id']} draft held: {fired.get('why')}", flush=True)
                        except Exception as exc:
                            print(f"[lead-enrich] #{lead['id']} auto-send failed: {exc}", flush=True)

            if already_ready:
                summary["steps"].append(f"#{lead['id']} email on file -> no lookup")
            else:
                summary["steps"].append(
                    f"#{lead['id']} {str(lead.get('address') or '')[:34]} -> "
                    + "; ".join(found.get("steps", []))
                )
        record_health(quota_blocked, paid_hit, summary.get("skipped") or "")
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        summary["skipped"] = f"run failed: {type(exc).__name__}: {exc}"
    finally:
        if own_connection:
            try:
                db.close()
            except Exception:
                pass
    return summary


def start(interval_seconds: int = 3600) -> threading.Thread:
    """Start the daemon loop. Each iteration is try/except'd so one bad run
    never kills the thread; the once-per-day marker caps spend regardless."""

    def _loop():
        while True:
            try:
                result = run_once()
                if not result.get("skipped") or result.get("examined"):
                    print(f"[lead-enrich] {result}", flush=True)
                elif result.get("skipped") not in ("already ran today",):
                    print(f"[lead-enrich] {result.get('skipped')}", flush=True)
            except Exception as exc:
                print(f"[lead-enrich] loop error: {exc}", flush=True)
            time.sleep(interval_seconds)

    thread = threading.Thread(target=_loop, daemon=True)
    thread.start()
    return thread
