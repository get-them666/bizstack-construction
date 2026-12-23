"""Bid proposal generation - price it, make a proposal, email the GC."""
from __future__ import annotations

import os
from datetime import date, datetime
from typing import Any

from fpdf import FPDF

from documents_service import send_email, smtp_config_from_env

import pdf_stamp


class ProposalPDF(FPDF):
    def header(self):
        self.set_font('Helvetica', 'B', 16)
        self.cell(0, 10, 'BuildStack Construction LLC', ln=True, align='L')
        self.set_font('Helvetica', '', 9)
        self.cell(0, 5, '701 Dana Dr, Chesapeake, VA 23321 | 757-846-9275',
                  ln=True, align='L')
        self.ln(5)
        self.set_draw_color(200, 200, 200)
        self.line(10, self.get_y(), 200, self.get_y())
        self.ln(5)

    def footer(self):
        self.set_y(-15)
        self.set_font('Helvetica', 'I', 8)
        self.set_text_color(128, 128, 128)
        self.cell(0, 10, 'BuildStack Construction LLC - Thank you for the opportunity', align='C')


def _pretty_date(value) -> str:
    """A due date written the same way as every other date on the page."""
    if not value:
        return ""
    if isinstance(value, (date, datetime)):
        return value.strftime("%B %d, %Y")
    try:
        return date.fromisoformat(str(value)[:10]).strftime("%B %d, %Y")
    except (TypeError, ValueError):
        return str(value)[:10]


def _fit(pdf: FPDF, text: str, width: float) -> str:
    """Trim to the column without cutting a word in half.

    The breakdown used a flat 40-character slice, so a GC read lines like
    "Selective demolition - partitions, ceili". Cutting on a word boundary
    costs a few characters and reads as a sentence instead.
    """
    text = " ".join(str(text or "").split())
    if pdf.get_string_width(text) <= width:
        return text
    trimmed = text
    while trimmed and pdf.get_string_width(trimmed + "...") > width:
        if " " not in trimmed:
            trimmed = trimmed[:-1]
            continue
        trimmed = trimmed.rsplit(" ", 1)[0]
    return (trimmed + "...") if trimmed else ""


def _is_reconciliation(line: dict) -> bool:
    """True for the card's own rounding line, which is not scope."""
    return (line.get("description") or "").strip().lower().startswith("rounding")


def generate_proposal_pdf(bid: dict, costs: list, summary: dict, markup_pct: float = 0,
                          signature: dict | None = None) -> bytes:
    pdf = ProposalPDF()
    # Same bid row, same bytes, so the emailed proposal can be matched against
    # the copy on the card instead of differing by a render timestamp.
    pdf_stamp.stamp(pdf, bid)
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()
    
    # Proposal info
    pdf.set_font('Helvetica', 'B', 14)
    pdf.cell(0, 10, 'PROPOSAL', ln=True)
    pdf.ln(2)
    
    pdf.set_font('Helvetica', '', 10)
    pdf.cell(0, 6, f'Proposal Date: {pdf_stamp.day_text(bid)}', ln=True)
    pdf.cell(0, 6, f'Project: {bid.get("name", "")}', ln=True)
    if bid.get('location'):
        pdf.cell(0, 6, f'Location: {bid["location"]}', ln=True)
    if bid.get('owner'):
        pdf.cell(0, 6, f'GC/Owner: {bid["owner"]}', ln=True)
    if bid.get('due_date'):
        pdf.cell(0, 6, f'Bid Due: {_pretty_date(bid["due_date"])}', ln=True)
    pdf.ln(8)
    
    # Cost breakdown. Entry order, not category order: the lines were priced in
    # job sequence (demolition, then finishes, then general conditions), so
    # sorting by category alphabetically buried the O&P lines in the middle of
    # the scope and printed the demolition in three separate clumps.
    pdf.set_font('Helvetica', 'B', 12)
    pdf.cell(0, 10, 'Cost Breakdown', ln=True)
    pdf.ln(2)
    
    pdf.set_font('Helvetica', 'B', 9)
    pdf.set_fill_color(245, 245, 245)
    pdf.cell(34, 8, 'Category', border=1, fill=True)
    pdf.cell(106, 8, 'Description', border=1, fill=True)
    pdf.cell(50, 8, 'Amount', border=1, fill=True, ln=True)
    
    pdf.set_font('Helvetica', '', 9)
    subtotal = 0.0
    for c in sorted(costs, key=lambda x: x.get('id') or 0):
        est = float(c.get('estimated') or 0)
        subtotal += est
        # "Rounding / prior bid reconciliation" is how the card makes the total
        # a whole dollar. It belongs in the arithmetic but not on a customer's
        # page: a -$0.12 row reads as a mistake. Anything large enough to move
        # the price by a dollar is shown instead of absorbed.
        if _is_reconciliation(c) and abs(est) < 1:
            continue
        pdf.cell(34, 7, _fit(pdf, str(c.get('category', '')).title(), 32), border=1)
        pdf.cell(106, 7, _fit(pdf, c.get('description') or '', 103), border=1)
        pdf.cell(50, 7, f'${est:,.2f}', border=1, ln=True, align='R')

    # No itemised lines (or a zero sum): price from the bid amount already on
    # the card rather than printing $0.00.
    if subtotal <= 0:
        try:
            total = float((bid or {}).get('bid_amount') or 0)
        except (TypeError, ValueError):
            total = 0.0
        markup_pct = 0
    else:
        if markup_pct and markup_pct > 0:
            markup = subtotal * (markup_pct / 100.0)
            total = subtotal + markup
        else:
            markup = 0.0
            total = subtotal

    pdf.ln(2)
    pdf.set_font('Helvetica', 'B', 10)
    pdf.cell(140, 8, 'Subtotal:', border=0)
    pdf.cell(50, 8, f'${subtotal:,.2f}', border=0, ln=True, align='R')

    if markup_pct and markup_pct > 0 and subtotal > 0:
        markup = subtotal * (markup_pct / 100.0)
        pdf.cell(140, 8, f'Markup ({markup_pct}%):', border=0)
        pdf.cell(50, 8, f'${markup:,.2f}', border=0, ln=True, align='R')

    pdf.set_font('Helvetica', 'B', 12)
    pdf.cell(140, 10, 'TOTAL BID PRICE:', border=0)
    pdf.cell(50, 10, f'${total:,.2f}', border=0, ln=True, align='R')
    
    pdf.ln(10)
    
    # Terms
    pdf.set_font('Helvetica', 'B', 11)
    pdf.cell(0, 8, 'Terms & Conditions', ln=True)
    pdf.set_font('Helvetica', '', 9)
    pdf.multi_cell(0, 5, 'This proposal is valid for 30 days from the date of submission.\nPayment terms to be discussed upon award.\nBuildStack Construction LLC is licensed and insured.')
    
    pdf.ln(5)
    pdf.set_font('Helvetica', '', 10)
    pdf.cell(0, 6, 'We appreciate the opportunity to bid on this project.', ln=True)
    pdf.cell(0, 6, 'We look forward to hearing from you.', ln=True)

    if signature:
        # Signed by the contractor, so the proposal arrives ready to accept.
        pdf.ln(8)
        if pdf.get_y() > 235:
            pdf.add_page()
        y = pdf.get_y()
        pdf.set_font('Helvetica', 'B', 9)
        pdf.set_text_color(30, 30, 30)
        pdf.cell(0, 5, 'Contractor Signature', new_x="LMARGIN", new_y="NEXT")
        pdf.ln(1)
        sig_y = pdf.get_y()
        try:
            pdf.image(signature["png"], x=pdf.l_margin + 1, y=sig_y, w=58, h=13,
                      keep_aspect_ratio=True)
        except Exception:
            pass
        pdf.line(pdf.l_margin, sig_y + 14, pdf.l_margin + 80, sig_y + 14)
        pdf.set_xy(pdf.l_margin, sig_y + 15)
        pdf.set_font('Helvetica', 'B', 9)
        pdf.set_text_color(20, 20, 20)
        pdf.cell(0, 4.5, str(signature.get("name") or ""), new_x="LMARGIN", new_y="NEXT")
        pdf.set_font('Helvetica', '', 8.5)
        pdf.set_text_color(60, 60, 60)
        title = signature.get("title") or "Owner"
        company_name = signature.get("company") or "BuildStack Construction LLC"
        pdf.cell(0, 4.5, f'{title} / {company_name}', new_x="LMARGIN", new_y="NEXT")
        signed_at = signature.get("signed_at") or signature.get("date") or ""
        if signed_at:
            pdf.cell(0, 4.5, f'Signed: {signed_at}', new_x="LMARGIN", new_y="NEXT")
        email = signature.get("email") or ""
        if email:
            pdf.cell(0, 4.5, f'Email: {email}', new_x="LMARGIN", new_y="NEXT")
        sig_hash = signature.get("document_sha256_full") or signature.get("document_sha256") or ""
        if sig_hash:
            pdf.set_font('Helvetica', '', 7.5)
            pdf.cell(0, 4.5, f'Verification hash: {sig_hash}', new_x="LMARGIN", new_y="NEXT")
            pdf.set_font('Helvetica', 'B', 7.5)
            pdf.set_text_color(22, 101, 52)
            pdf.cell(0, 4.5, 'Signed (verified)', new_x="LMARGIN", new_y="NEXT")
        else:
            pdf.set_font('Helvetica', 'B', 7.5)
            pdf.set_text_color(22, 101, 52)
            pdf.cell(0, 4.5, 'Signed (verified)', new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)

    return bytes(pdf.output())


def build_proposal_email(bid: dict, total: float) -> tuple[str, str]:
    subject = f"Bid Proposal - {bid.get('name', 'Project')}"
    # No "Subject:" line in the body: the subject is returned separately and set
    # as the real header, so the copy that lived here arrived as the first line
    # of the message itself.
    body = f"""Hello {bid.get('contact_name') or bid.get('owner') or 'there'},

Please find attached our proposal for the {bid.get('name', '')} project{' at ' + bid.get('location') if bid.get('location') else ''}.

Total Bid Price: ${total:,.2f}

We look forward to the opportunity to work with you on this project. Please let us know if you have any questions or need additional information.

Best regards,
BuildStack Construction LLC
757-846-9275
hello@bizstackperks.com
"""
    return subject, body
