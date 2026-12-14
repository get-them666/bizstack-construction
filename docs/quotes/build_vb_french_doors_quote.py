"""Build the Virginia Beach French-door + partition-wall estimate.

One source of truth (the BLOCKS list below) renders both the editable Markdown
and the customer-facing PDF, so the two can never drift.

Run:  python docs/quotes/build_vb_french_doors_quote.py
"""

from __future__ import annotations

import os
import sys
import textwrap
from pathlib import Path

from fpdf import FPDF

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
import labor_estimating  # noqa: E402  (repo root is added above)

STEM = "2026-12-14-virginia-beach-french-doors-and-wall"

COMPANY = "BuildStack Construction LLC"
TAGLINE = "Licensed, bonded & insured  |  (757) 846-9275  |  hello@bizstackperks.com"
WEB = "construction.bizstackperks.com  |  701 Dana Dr, Chesapeake, VA 23321"

# --- Pricing derived from the active-hour benchmark -------------------------
# Quote B was originally priced from 4-5 calendar days x 8 h. Calendar days
# include overnight dry for mud, sanding, primer and paint, so they are not
# billable. labor_estimating.py now supplies the active hands-on hours.
_B_HOURS = labor_estimating.small_partition_wall(stair_railing=True)["active_hours"]
B_MID_HOURS = (_B_HOURS[0] + _B_HOURS[1]) / 2  # 25.0
B_LABOR = round(B_MID_HOURS * labor_estimating.DEFAULT_RATE, 2)  # $2,750
# Materials incl. 10% waste and 25% O&P, held at the allowance already approved
# in the original estimate (6,350 - 36 h x 110 = 2,390).
B_MATERIALS = 2390.0
A_AMOUNT = 1650.0
B_AMOUNT = round(B_LABOR + B_MATERIALS)  # 5,140
COMBINED_DISCOUNT = 50.0
COMBINED_AMOUNT = round(A_AMOUNT + B_AMOUNT - COMBINED_DISCOUNT)  # 6,740

TITLE = "Estimate & Scope of Work"
SUBTITLE = "Two items: French doors in an existing opening, and a new partition wall with doorway"

# Customer identifiers are supplied at run time, never written into the repo.
META = [
    ("Prepared for", os.getenv("QUOTE_CLIENT_NAME", "Homeowner")),
    ("Property", os.getenv("QUOTE_PROPERTY_ADDRESS", "Property address")),
    ("Estimate no.", "BS-VB-261214-01"),
    ("Date", "December 14, 2026"),
    ("Valid through", "January 13, 2027"),
    ("Permit no.", f"{os.getenv('QUOTE_PERMIT_NO', 'Permit number')} (permit lead)"),
    ("Doors", "Supplied by homeowner (both items)"),
]

QUOTE_A = {
    "ref": "Quote A",
    "title": "FRENCH DOORS IN EXISTING OPENING",
    "sub": "52 in x 80 in opening, existing load-bearing wall - trim and door only, no structural change",
    "price": f"{A_AMOUNT:,.0f}",
    "scope": [
        "Protect floors, walls and adjacent finishes; set up dust control and a work zone.",
        "Remove the existing casing/molding on both faces of the 52 in x 80 in opening; pull and set nails, sand the jamb faces, and haul the removed trim away.",
        "Field-verify the opening: plumb, level and square, and confirm the existing header and rough opening accept the door unit without modification. The wall is load bearing, but the opening already exists, so no header or framing work is required.",
        "Set the homeowner-supplied French door unit: shim, plumb, level and square the frame, anchor through the jamb into the framing, and adjust until the reveals are even and both panels swing and latch smoothly.",
        "Install new casing on both faces - 3-1/2 in primed MDF, profile to match existing or per homeowner selection - mitered corners, pinned and plugged.",
        "Fit and adjust the door hardware (handleset/lockset) if it is supplied before installation day.",
        "Caulk trim to wall and jamb, fill nail holes, sand, and apply one coat of trim enamel to the new primed trim, color matched to the existing trim.",
        "Final adjustment, clean the work area, and remove debris.",
    ],
    "materials_title": "Materials included in Quote A",
    "materials": [
        "3-1/2 in primed MDF casing, approx. 40 linear feet (both faces)",
        "Shims, finish nails, screws, construction adhesive, painter's caulk",
        "Wood filler, sandpaper, masking materials and floor protection",
        "One quart trim enamel plus primer for trim touch-up",
    ],
    "owner_title": "Supplied by homeowner / not in Quote A",
    "owner": [
        "The French door unit itself (both panels), including its factory finish and glass.",
        "Door hardware (handleset/lockset) unless provided before install day. If we supply it: add $150 per door, installed.",
        "Any framing, header or rough-opening modification; any structural work in the load-bearing wall.",
        "Drywall repair beyond minor jamb patching, wall paint, flooring, threshold or saddles.",
        "Staining or painting the door panels, screens, blinds or glass film.",
    ],
    "notes_title": "Assumptions before we order or schedule",
    "notes": [
        "The 52 in dimension is treated as the rough opening. A 48 in (two 24 in panels) prehung unit fits a 52 in rough opening; a true 52 in clear opening needs a narrower or custom pair. We field-measure before the door is ordered and confirm the size in writing.",
        "Standard interior unit, 80 in height, 4-9/16 in jamb. Wall thickness is assumed standard 2x4.",
        "If the opening is out of square or the existing header is undersized, work stops and the required framing is quoted as a change order before proceeding.",
        "Existing trim is assumed sound and repaintable; rotten or damaged trim is replaced at material cost plus labor.",
    ],
    "duration": "Estimated duration: 1 working day, one crew.",
}

QUOTE_B = {
    "ref": "Quote B",
    "title": "NEW 7'-0\" x 9'-0\" PARTITION WALL, DOORWAY, STAIR TRIM-BACK & RAILING",
    "sub": "Includes a portion of the new wall crossing the existing stair and railing - 4 ft interference section",
    "price": f"{B_AMOUNT:,.0f}",
    "scope": [
        "Lay out the new wall 7 ft long x 9 ft high (108 in), square to the existing walls and ceiling; mark the 4 ft section where the staircase and railing interfere.",
        "Protect the stair, handrail, flooring and adjacent finishes; dust control and work zone.",
        "Remove the existing railing, balusters and brackets over the interference section. Salvage and label the reusable pieces and store them on site.",
        "Trim approximately 2 in off the edge of the 4 treads that span the 4 ft interference section, so the new wall face sits flush against the staircase; cap and sand the cut edges and keep the tread depth uniform from step to step.",
        "Frame the wall: 2x4 studs at 16 in on center cut from 10 ft stock to full height, single bottom plate, double top plate, anchored to the floor and to the ceiling framing. Frame a 32 in x 80 in doorway with king studs, jack studs and a built-up header - two 2x6 pieces with a 1/2 in plywood spacer between them, so the header finishes at the same 3-1/2 in thickness as the 2x4 wall - plus cripple studs above the header. Add solid blocking for the railing, casing and baseboard.",
        "Hang 1/2 in drywall - three 4 ft x 8 ft sheets, both faces, cut around the doorway and hung to suit the 9 ft height (one horizontal seam per face); tape, three coats of joint compound, corner bead, and sand to a paint-ready finish.",
        "Apply one coat of drywall primer (1 gal) and two finish coats of wall paint (1 gal) to both faces.",
        "Hang the homeowner-supplied door in the new doorway: prehung unit, shimmed, plumb, level and square, even reveals, hardware fitted if supplied.",
        "Install baseboard and crown/ceiling trim on both faces, top and bottom - approx. 40 linear feet total - mitered and coped corners, pinned and plugged.",
        "Reinstall or relocate the railing on the new wall at code height (34 in to 38 in to the top of the rail) with a returned end and secure blocking into the new framing; new balusters and brackets supplied if the existing ones cannot be reused (allowance included).",
        "Caulk all trim and wall joints, fill and sand nail holes, and apply one coat of trim enamel (1 qt) to the new trim.",
        "Final clean, and removal of drywall, trim and packaging debris.",
    ],
    "materials_title": "Materials included in Quote B",
    "materials": [
        "2x4 x 10 ft boards: 8 - full-height 9 ft wall studs and king studs",
        "2x4 x 8 ft boards: 4 - top and bottom plates, jack studs and cripple studs",
        "2x6 x 8 ft board: 1 - cut in half for the double 2x6 doorway header",
        "1/2 in plywood: 1 strip approx. 5.5 in x 41 in - spacer between the two 2x6 header pieces, so the header matches the 3-1/2 in 2x4 wall thickness",
        "Three sheets 1/2 in drywall, 4 ft x 8 ft",
        "Joint compound, tape, screws, corner bead",
        "One gallon drywall primer and one gallon wall paint",
        "Baseboard and crown/ceiling trim, approx. 40 linear feet total, primed MDF",
        "One quart trim enamel",
        "Construction adhesive, shims, fasteners, caulk, wood filler, sandpaper, protection",
        "Railing hardware allowance (balusters, brackets, handrail return) for reuse gaps",
    ],
    "owner_title": "Supplied by homeowner / not in Quote B",
    "owner": [
        "The door unit for the new doorway (32 in x 80 in slab or prehung).",
        "Door hardware (handleset/lockset) unless provided before install day. If we supply it: add $150, installed.",
        "All electrical work: any switch, receptacle, wiring, or device in the new wall, and moving existing devices. Licensed electrician by others.",
        "Structural work at the stair opening. If the wall must be carried by a new beam or header over the stairwell, that framing and any engineering are a change order.",
        "Replacing stair treads or risers beyond trimming and capping; new stair finish or stain to match existing.",
        "Flooring removal, patching or transitions where the new wall meets the floor.",
        "Ceiling patching beyond the wall line; painting of existing walls or ceilings outside the new wall.",
        "Permits and inspections (see pricing summary for the stair-alteration allowance).",
        "Moving furniture, pianos, safes or stored items out of the work area.",
    ],
    "notes_title": "Stair trim-back - 2 in is the limit",
    "notes": [
        "The trim-back is 2 in off the edge of 4 treads - 4 treads over a 4 ft run is about 12 in per tread, and code requires a minimum 10 in tread depth, so 2 in lands exactly on the minimum. No more comes off without making the stair non-compliant.",
        "The same 2 in comes off the stair width. That stays legal as long as the stair is 38 in clear or wider today; if it is narrower, we stop and quote the offset-wall or half-wall alternative before any cutting.",
        "Virginia residential code requires a minimum 36 in clear stair width and a handrail 34 in to 38 in above the tread nosing; the relocated rail is set to that height.",
        "Confirm with Virginia Beach Code Enforcement whether a permit or inspection is required for the stair alteration. If it is, add the permit allowance shown in the pricing summary.",
        "At layout we check that the wall face and the stair-side drywall clear the trimmed tread edge with no lip. If the trim needs to be deeper than 2 in to land flush, we stop and come back to you rather than cut further.",
        "Existing stair construction is assumed sound framing under the treads; hidden damage or rot is a change order.",
        "Wall height is 9 ft to suit the ceiling at the stair, which is why the studs are cut from 10 ft stock. If the ceiling there is actually 8 ft, the studs come out of 8 ft boards and the drywall needs no horizontal seam - tell us before materials are ordered.",
        "Quote B is priced from 25 active hands-on hours - an 18-24 hour base for the partition wall plus a 3-5 hour stair/railing modifier - at the Hampton Roads skilled-carpentry rate of $110/hour, plus the materials allowance with 10% waste and 25% O&P. The 3-5 calendar day span includes overnight drying and is not billed as 8 hours per day.",
    ],
    "duration": ("Estimated duration: 3 to 5 calendar days, one crew - "
                 f"{_B_HOURS[0]:.0f} to {_B_HOURS[1]:.0f} active hands-on hours; "
                 "calendar days include overnight dry between mud coats, sanding, primer and paint."),
    "pricing": [
        ("Item", "Description", "Price"),
        ("A", "French door installation, existing opening (doors by owner)",
         f"${A_AMOUNT:,.0f}"),
        ("B", "New 7'-0\" x 9'-0\" wall with doorway, stair trim-back and railing",
         f"${B_AMOUNT:,.0f}"),
        ("A + B", "Both items accepted together, one mobilization",
         f"${COMBINED_AMOUNT:,.0f}"),
        ("Option", "Permit handling and inspection coordination for the stair alteration, if required", "+$450"),
        ("Option", "Supply and install door hardware, per door", "+$150"),
    ],
}

PAYMENT = [
    f"Deposit: 30% at signing - ${A_AMOUNT * .3:,.0f} on Quote A, "
    f"${B_AMOUNT * .3:,.0f} on Quote B (${COMBINED_AMOUNT * .3:,.0f} if both are accepted) "
    "- to schedule the work and order materials.",
    "Balance due at substantial completion, after walkthrough and punch list.",
    "Payment by check, ACH or card. Prices include Virginia sales tax on materials and are firm for 30 days from the date above.",
    "Any work added after signing is priced in writing as a change order and approved before it proceeds.",
]

EXCLUSIONS = (
    "Both quotes exclude: concealed conditions; water, mold, lead or asbestos abatement; structural "
    "engineering or design; permits other than the stair allowance above; finishes not listed; "
    "defects in owner-supplied doors or hardware; material price changes beyond 30 days; moving "
    "furniture; and post-construction cleaning. A post-construction clean is available through our "
    "Broom Service division and is quoted separately."
)

NEEDS = [
    "The French door pair: make, model and size for the 52 in opening - and whether 52 in is the rough opening or the clear opening.",
    "The door for the new 32 in doorway: slab or prehung, and the style.",
    "Whether handlesets/locksets come with the doors.",
    "Trim selections: casing, baseboard and crown profile, or \"match existing\"; plus wall and trim paint colors.",
    "The property address and permit number from the permit record, so both can be printed on the final estimate.",
    "The existing clear stair width - it needs to be 38 in or more for the 2 in trim-back to stay code-legal. A measurement or a time to take one is enough.",
    "Ceiling height at the stair (9 ft is assumed for the 10 ft studs), and a photo of the stair/railing from above helps confirm the tread layout.",
]

ACCEPTANCE = (
    "By signing below the homeowner accepts the scope and price of the item(s) selected. This estimate, "
    "the scope of work above and any approved change orders together form the agreement. Work is "
    "scheduled on receipt of the deposit."
)


# --------------------------------------------------------------------------- #
# Markdown
# --------------------------------------------------------------------------- #

def _money(value: str) -> str:
    return f"${value}"


def build_markdown() -> str:
    out: list[str] = []
    w = out.append
    w(f"# {TITLE} - {COMPANY}")
    w("")
    w(f"**{SUBTITLE}**")
    w("")
    w(f"*{TAGLINE}*  ")
    w(f"*{WEB}*")
    w("")
    w("| | |")
    w("|---|---|")
    for label, value in META:
        w(f"| **{label}** | {value} |")
    w("")
    for q in (QUOTE_A, QUOTE_B):
        w(f"## {q['ref']} - {q['title']}")
        w("")
        w(f"*{q['sub']}*")
        w("")
        w(f"### {_money(q['price'])}")
        w("")
        w("### Scope of work (included)")
        w("")
        for i, item in enumerate(q["scope"], 1):
            w(f"{i}. {item}")
        w("")
        w(f"### {q['materials_title']}")
        w("")
        for item in q["materials"]:
            w(f"- {item}")
        w("")
        w(f"### {q['owner_title']}")
        w("")
        for item in q["owner"]:
            w(f"- {item}")
        w("")
        w(f"### {q['notes_title']}")
        w("")
        for item in q["notes"]:
            w(f"- {item}")
        w("")
        w(f"**{q['duration']}**")
        w("")
        if q is QUOTE_B:
            w("## Pricing summary")
            w("")
            rows = q["pricing"]
            w("| " + " | ".join(rows[0]) + " |")
            w("|" + "|".join(["---"] * len(rows[0])) + "|")
            for row in rows[1:]:
                w("| " + " | ".join(row) + " |")
            w("")
    w("## Payment and validity")
    w("")
    for item in PAYMENT:
        w(f"- {item}")
    w("")
    w("## Excluded from both quotes")
    w("")
    w(EXCLUSIONS)
    w("")
    w("## What we need from you")
    w("")
    for i, item in enumerate(NEEDS, 1):
        w(f"{i}. {item}")
    w("")
    w("## Change orders and acceptance")
    w("")
    w(ACCEPTANCE)
    w("")
    w("Homeowner signature: ____________________________   Date: ______________")
    w("")
    w(f"{COMPANY}: ____________________________   Date: ______________")
    w("")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# PDF
# --------------------------------------------------------------------------- #

INK = (15, 23, 42)
MUTED = (100, 116, 139)
ACCENT = (79, 70, 229)
RULE = (226, 232, 240)


def _ascii(text: str) -> str:
    """Core fonts are latin-1 only; keep the document printable without TTF files."""
    repl = {
        "\u2013": "-", "\u2014": "-", "\u2018": "'", "\u2019": "'",
        "\u201c": '"', "\u201d": '"', "\u2022": "-", "\u00d7": "x",
        "\u2026": "...", "\u00a0": " ",
    }
    for k, v in repl.items():
        text = text.replace(k, v)
    return text.encode("latin-1", "replace").decode("latin-1")


class Quote(FPDF):
    def __init__(self) -> None:
        super().__init__(format="Letter")
        self.set_auto_page_break(auto=True, margin=20)
        self.set_margins(18, 18, 18)
        self._first = True

    def header(self) -> None:
        self.set_fill_color(*INK)
        self.rect(0, 0, 216, 16, style="F")
        self.set_font("Helvetica", "B", 11)
        self.set_text_color(255, 255, 255)
        self.set_xy(18, 4.5)
        self.cell(0, 6, _ascii(COMPANY), align="L")
        self.set_font("Helvetica", "", 8)
        self.set_text_color(203, 213, 225)
        self.set_xy(18, 9.5)
        self.cell(0, 5, _ascii("Licensed, bonded & insured  |  (757) 846-9275  |  hello@bizstackperks.com"), align="L")
        self.set_y(22)

    def footer(self) -> None:
        self.set_y(-14)
        self.set_draw_color(*RULE)
        self.set_line_width(0.3)
        self.line(18, self.get_y(), 198, self.get_y())
        self.set_y(-11)
        self.set_font("Helvetica", "", 7.5)
        self.set_text_color(*MUTED)
        self.cell(0, 4, _ascii(f"{TITLE}  |  Estimate BS-VB-261214-01  |  {WEB}"), align="L")
        self.set_y(-7)
        self.cell(0, 4, _ascii(f"Page {self.page_no()} of {{nb}}"), align="R")

    # blocks ----------------------------------------------------------------
    def h1(self, text: str, sub: str = "", price: str = "") -> None:
        self.ln(2)
        self.set_font("Helvetica", "B", 12.5)
        self.set_text_color(*ACCENT)
        self.multi_cell(0, 5.6, _ascii(text))
        if sub:
            self.set_font("Helvetica", "", 9)
            self.set_text_color(*MUTED)
            self.set_x(18)
            self.multi_cell(0, 4.6, _ascii(sub))
        if price:
            self.ln(1)
            self.set_fill_color(238, 242, 255)
            self.set_text_color(*INK)
            y = self.get_y()
            self.rect(18, y, 62, 11, style="F")
            self.set_font("Helvetica", "B", 16)
            self.set_xy(21, y + 2.2)
            self.cell(56, 6, _ascii(f"${price}"))
            self.set_xy(84, y + 2.6)
            self.set_font("Helvetica", "", 8.5)
            self.set_text_color(*MUTED)
            self.cell(0, 6, _ascii("All labor and materials listed below"))
            self.set_y(y + 15)
            self.set_text_color(*INK)

    def h2(self, text: str) -> None:
        self.ln(2.5)
        self.set_font("Helvetica", "B", 9.5)
        self.set_text_color(*INK)
        self.set_x(18)
        self.multi_cell(0, 4.8, _ascii(text.upper()))
        self.set_draw_color(*RULE)
        self.set_line_width(0.4)
        self.line(18, self.get_y() + 0.6, 198, self.get_y() + 0.6)
        self.ln(2.4)

    def p(self, text: str, size: float = 9, color=INK, indent: float = 0) -> None:
        self.set_font("Helvetica", "", size)
        self.set_text_color(*color)
        self.set_x(18 + indent)
        self.multi_cell(180 - indent, 4.4, _ascii(text))
        self.ln(0.8)

    def num(self, items: list[str]) -> None:
        for i, item in enumerate(items, 1):
            self.set_font("Helvetica", "B", 9)
            self.set_text_color(*ACCENT)
            self.set_x(18)
            self.cell(6, 4.4, f"{i}.")
            self.set_font("Helvetica", "", 9)
            self.set_text_color(*INK)
            self.multi_cell(174, 4.4, _ascii(item))
            self.ln(0.7)
        self.ln(1)

    def bullets(self, items: list[str], size: float = 8.8) -> None:
        for item in items:
            self.set_font("Helvetica", "", size)
            self.set_text_color(*MUTED)
            self.set_x(18)
            self.cell(4, 4.2, "-")
            self.set_text_color(*INK)
            self.multi_cell(174, 4.2, _ascii(item))
            self.ln(0.6)
        self.ln(0.8)

    def note(self, text: str) -> None:
        self.ln(1)
        y = self.get_y()
        self.set_fill_color(255, 251, 235)
        self.set_draw_color(253, 230, 138)
        self.set_line_width(0.4)
        start = y
        self.set_font("Helvetica", "", 8.8)
        self.set_text_color(120, 53, 15)
        self.set_xy(22, y + 2.5)
        self.multi_cell(168, 4.3, _ascii(text))
        end = self.get_y() + 2.5
        self.rect(18, start, 180, end - start, style="DF")
        self.set_y(end + 2)
        self.set_text_color(*INK)

    def table(self, rows: list[tuple[str, str, str]]) -> None:
        widths = (17, 122, 41)
        self.set_draw_color(*RULE)
        self.set_line_width(0.3)
        for idx, row in enumerate(rows):
            header = idx == 0
            self.set_font("Helvetica", "B" if header else "", 8.6)
            if header:
                self.set_fill_color(*INK)
                self.set_text_color(255, 255, 255)
            else:
                self.set_fill_color(248, 250, 252)
                self.set_text_color(*INK)
            x = 18
            y = self.get_y()
            line_h = 4.3
            lines = [textwrap.wrap(_ascii(cell), width=int(w / 1.75)) or [""] for cell, w in zip(row, widths)]
            height = max(len(l) for l in lines) * line_h + 2.6
            if y + height > 265:
                self.add_page()
                y = self.get_y()
            for cell_lines, w in zip(lines, widths):
                self.rect(x, y, w, height, style="DF")
                self.set_xy(x + 1.6, y + 1.4)
                self.multi_cell(w - 3.2, line_h, "\n".join(cell_lines))
                x += w
            self.set_y(y + height)
        self.ln(3)

    def sig(self) -> None:
        self.ln(3)
        for who in ("Homeowner", COMPANY):
            self.set_draw_color(*MUTED)
            self.set_line_width(0.3)
            y = self.get_y() + 9
            self.line(18, y, 110, y)
            self.line(130, y, 196, y)
            self.set_font("Helvetica", "", 7.5)
            self.set_text_color(*MUTED)
            self.set_xy(18, y + 1)
            self.cell(92, 4, _ascii(f"{who} signature"))
            self.cell(48, 4, "Date")
            self.set_y(y + 7)


def build_pdf(path: Path) -> None:
    pdf = Quote()
    pdf.add_page()

    pdf.set_font("Helvetica", "B", 19)
    pdf.set_text_color(*INK)
    pdf.set_x(18)
    pdf.multi_cell(0, 9, _ascii(TITLE))
    pdf.set_font("Helvetica", "", 9.6)
    pdf.set_text_color(*MUTED)
    pdf.set_x(18)
    pdf.multi_cell(170, 4.9, _ascii(SUBTITLE))
    pdf.ln(3)

    pdf.set_draw_color(*RULE)
    pdf.set_line_width(0.3)
    for label, value in META:
        pdf.set_font("Helvetica", "B", 8.4)
        pdf.set_text_color(*MUTED)
        pdf.set_x(18)
        pdf.cell(30, 4.6, _ascii(label))
        pdf.set_font("Helvetica", "", 8.6)
        pdf.set_text_color(*INK)
        pdf.multi_cell(150, 4.6, _ascii(value))
    pdf.ln(2)

    for q in (QUOTE_A, QUOTE_B):
        pdf.h1(q["title"], q["sub"], q["price"])
        pdf.h2("Scope of work - included")
        pdf.num(q["scope"])
        pdf.h2(q["materials_title"])
        pdf.bullets(q["materials"])
        pdf.h2(q["owner_title"])
        pdf.bullets(q["owner"])
        pdf.h2(q["notes_title"])
        pdf.bullets(q["notes"])
        pdf.set_font("Helvetica", "B", 9)
        pdf.set_text_color(*INK)
        pdf.set_x(18)
        pdf.multi_cell(0, 4.6, _ascii(q["duration"]))
        pdf.ln(1)

    pdf.h1("PRICING SUMMARY")
    pdf.table(QUOTE_B["pricing"])
    pdf.h2("Payment and validity")
    pdf.bullets(PAYMENT)
    pdf.h2("Excluded from both quotes")
    pdf.p(EXCLUSIONS, size=8.8)
    pdf.h2("What we need from you")
    pdf.num(NEEDS)
    pdf.h2("Change orders and acceptance")
    pdf.p(ACCEPTANCE, size=8.8)
    pdf.sig()

    pdf.output(str(path))


def main() -> None:
    md = HERE / f"{STEM}.md"
    pdf_path = HERE / f"{STEM}.pdf"
    md.write_text(build_markdown(), encoding="utf-8")
    build_pdf(pdf_path)
    print(f"wrote {md}")
    print(f"wrote {pdf_path}")


if __name__ == "__main__":
    main()
