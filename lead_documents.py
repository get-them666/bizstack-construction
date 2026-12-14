"""Prepare and attach permit-job paperwork to a lead card.

The client portal lists documents from ``bid_documents`` keyed by a bid id, but
a permit-sourced lead has no bid. This module uses the same synthetic-bid
bridge that ``job_documents`` uses for signing, stores the generated PDFs on
that bid, and links the client's portal account. It never sends email or SMS.

The quote content below is deliberately free of customer identifiers: names,
addresses and contact details come from the lead row at generation time.
"""
from __future__ import annotations

import bid_opportunities
import job_documents
import labor_estimating
import photo_store

COMPANY = "construction"

# Same derivation as docs/quotes/build_vb_french_doors_quote.py. test_lead_documents
# pins the two together so the PDF and the portal quote cannot drift.
_HOURS = labor_estimating.small_partition_wall(stair_railing=True)["active_hours"]
_MID_HOURS = (_HOURS[0] + _HOURS[1]) / 2
MATERIALS = 2390.0  # original allowance, incl. 10% waste and 25% O&P
QUOTE_A_PRICE = 1650.0
QUOTE_B_PRICE = round(_MID_HOURS * labor_estimating.DEFAULT_RATE + MATERIALS)  # 5,140
COMBINED_DISCOUNT = 50.0
TOTAL = QUOTE_A_PRICE + QUOTE_B_PRICE - COMBINED_DISCOUNT  # 6,740, one mobilization
QUOTE_B_WITH_A = TOTAL - QUOTE_A_PRICE  # 5,090; B alone is 5,140

# Two priced items from the approved Virginia Beach estimate. The combined
# acceptance carries a $50 reduction, so B is shown at its with-A price to keep
# the itemized lines and the contract total in agreement. Per-task prices are
# not invented: the scope and assumptions live in the SOW and contract.
COSTS = [
    {
        "id": 1,
        "description": (
            "Quote A - French doors in the existing opening: remove casing both "
            "faces, field-verify the 52 in x 80 in rough opening, set and adjust "
            "the homeowner-supplied pair, new casing, caulk/fill and one coat of "
            "trim enamel. No framing, header or structural work."
        ),
        "qty": 1, "unit": "lot", "unit_cost": QUOTE_A_PRICE, "estimated": QUOTE_A_PRICE,
    },
    {
        "id": 2,
        "description": (
            "Quote B - New 7 ft x 9 ft partition wall with 32 in doorway and "
            "built-up header, 1/2 in drywall both faces with three-coat "
            "tape/mud/sand, primer and two wall coats, prehung door set, "
            "base/crown trim, and 2 in trim-back of four stair treads with the "
            "railing relocated on new blocking. Priced from 21-29 active hours "
            "at $110/hour (18-24 base plus 3-5 stair modifier), not calendar "
            "days x 8. $5,140 standalone; $5,090 when accepted together with "
            "Quote A."
        ),
        "qty": 1, "unit": "lot", "unit_cost": QUOTE_B_WITH_A,
        "estimated": QUOTE_B_WITH_A,
    },
]

DOCUMENTS = (
    ("sow", "01-Scope-of-Work.pdf"),
    ("itemized", "02-Itemized-Quote.pdf"),
    ("contract", "03-Renovation-Agreement.pdf"),
)


def job_for_lead(lead: dict) -> dict:
    """Shape a leads row for the universal document builders."""
    job = job_documents._build_job_dict_from_lead(dict(lead))
    job["name"] = "French doors and partition wall"
    job["location"] = lead.get("address") or ""
    job["bid_amount"] = TOTAL
    job["reference"] = lead.get("source_ref") or ""
    # Preserve timestamps so generated PDFs show a real date (not 1970 epoch).
    for k in ("created_at", "updated_at"):
        if lead.get(k) and not job.get(k):
            job[k] = lead.get(k)
    return job


def job_for_job_lead(job_lead: dict) -> dict:
    """Shape a permit/job_leads row for the universal document builders."""
    addr = ", ".join([x for x in [job_lead.get("address"), job_lead.get("city"), job_lead.get("state")] if x])
    contact = (job_lead.get("owner_contact") or "").strip()
    return {
        "id": int(job_lead["id"]),
        "source": "job_lead",
        "name": (job_lead.get("work_type") or job_lead.get("job_description") or "Permit job").strip()[:120],
        "location": addr,
        "contact_name": job_lead.get("contractor_name") or "",
        "contact_email": contact if "@" in contact else "",
        "contact_phone": contact if "@" not in contact else "",
        "bid_amount": TOTAL,
        "owner": job_lead.get("contractor_name") or "",
        "description": job_lead.get("job_description") or "",
        "reference": job_lead.get("permit_number") or "",
        "created_at": job_lead.get("created_at"),
        "updated_at": job_lead.get("updated_at"),
    }


def attach_documents(conn, lead: dict) -> dict:
    """Generate SOW / quote / contract and store them on the lead's portal bid.

    Idempotent: regenerating supersedes the previous file in each slot, so the
    lead card and the client portal can never show two current contracts.
    No outbound message is produced by this function.
    """
    job = job_for_lead(lead)
    email = (job.get("contact_email") or "").strip()
    if not email or "@" not in email:
        return {"ok": False, "error": "Lead has no usable email address",
                "documents": [], "bid_id": None}

    bid_id = job_documents.ensure_synthetic_bid(conn, job["id"], job)

    # The PDF title block prints this id, so build with the real anchor id.
    pdf_job = dict(job)
    pdf_job["id"] = bid_id
    sow = job_documents.generate_sow(pdf_job, COSTS)
    itemized = job_documents.generate_itemized_pricing(pdf_job, COSTS)
    owner_sig = job_documents.get_owner_signature(conn, job["id"], "lead")
    contract = job_documents.generate_contract(pdf_job, COSTS, signature=owner_sig)

    # Internal signing request only -- it is not sent to the client here.
    sign = job_documents.create_signing_request(conn, job, email, contract)

    pdfs = (("sow", "01-Scope-of-Work.pdf", sow),
            ("itemized", "02-Itemized-Quote.pdf", itemized),
            ("contract", "03-Renovation-Agreement.pdf", contract))
    stored = []
    for kind, filename, pdf in pdfs:
        saved = photo_store.save(pdf, filename, key_prefix=f"bids/{bid_id}")
        doc_id = bid_opportunities.add_document(
            conn, bid_id, COMPANY, filename, saved["key"],
            url=saved.get("url"), content_type="application/pdf",
            bytes_count=len(pdf), uploaded_by="owner",
            document_type=kind, supersede=True)
        stored.append({"id": doc_id, "type": kind, "filename": filename})

    cred = job_documents.provision_portal_account(conn, job)
    return {
        "ok": True,
        "bid_id": bid_id,
        "documents": stored,
        "portal_email": cred.get("email", ""),
        "portal_error": cred.get("error", ""),
        "signing_link": sign.get("token", ""),
    }
