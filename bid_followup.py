"""The status check-in for a submitted bid that has gone quiet.

Kept as plain text on purpose: the owner edits it in the card before sending,
and nothing here touches the mail transport. `construction_main` owns the send
and the suppression gate.
"""
from __future__ import annotations


def draft(bid: dict, company: dict) -> dict:
    """A short, professional check-in for one bid."""
    project = (bid.get("name") or "the project").strip()
    contact = (bid.get("contact_name") or "").strip()
    greeting = f"Hi {contact.split()[0]}," if contact else "Hello,"
    reference = (bid.get("reference") or "").strip()
    ref = f" (ref {reference})" if reference else ""
    name = (company.get("name") or "BuildStack Construction").strip()
    phone = (company.get("phone") or "").strip()
    email = (company.get("email") or "").strip()
    signoff = "\n".join(part for part in (name, phone, email) if part)

    body = (
        f"{greeting}\n\n"
        f"I'm following up on our bid for {project}{ref}. We submitted it before "
        "the due date and wanted to check where things stand — has the project "
        "been awarded, or is it still under review?\n\n"
        "If more information would help, or if the scope has changed, let me know "
        "and we'll turn it around quickly.\n\n"
        f"Thanks,\n{signoff}\n"
    )
    return {
        "subject": f"Status update — {project}"[:200],
        "body": body,
        "to_email": (bid.get("contact_email") or "").strip(),
    }
