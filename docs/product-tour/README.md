# BuildStack Construction + Broom Service — Product Tour

A role-by-role walkthrough of both products, built so a prospect, investor or new
team member can see the full surface without touching a live customer record.

Every screen in this guide was captured from a **seeded demo database** — names,
addresses, emails and amounts are placeholders (`Test Customer`,
`owner@example.com`, `123 Main St`). No production customer data appears here.

---

## Contents

1. [What the two products are](#1-what-the-two-products-are)
2. [The demo environment](#2-the-demo-environment)
3. [BuildStack Construction](#3-buildstack-construction)
   - [3.1 Public visitor](#31-public-visitor)
   - [3.2 Owner / admin](#32-owner--admin)
   - [3.3 Client portal](#33-client-portal)
   - [3.4 Crew app](#34-crew-app)
4. [Broom Service](#4-broom-service)
   - [4.1 Public visitor](#41-public-visitor)
   - [4.2 Admin / owner](#42-admin--owner)
   - [4.3 Host portal](#43-host-portal)
   - [4.4 Guest / customer](#44-guest--customer)
5. [How the two connect](#5-how-the-two-connect)
6. [Role and feature matrix](#6-role-and-feature-matrix)

---

## 1. What the two products are

**BuildStack Construction LLC** (`construction.bizstackperks.com`) is the
licensed general contractor: whole-home renovations, additions, repairs, and
rental make-readies across Hampton Roads, VA and northeastern NC. Its site is
both a customer-facing business and the owner's operating system — leads,
bids, takeoff, pricing, documents, projects, payroll and books.

**Broom Service** (`bizstackperks.com`) is the short-term-rental operations arm:
turnover cleans, mid-stay cleans, inspections and host management. Its site is a
public booking funnel plus the operations hub for hosts, cleaners and the office.

The two share a customer story but run as separate apps with separate databases.
A renovation customer can become a Broom host, and a Broom host can become a
renovation client — the cross-link is navigation only, never shared data.

---

## 2. The demo environment

The screenshots come from two throwaway databases, not production:

| Product | Demo database | Local port |
|---|---|---|
| BuildStack Construction | `bz_demo_tour` | `127.0.0.1:8010` |
| Broom Service | `bz_demo_tour_hosts` | `127.0.0.1:8011` |

Construction demo data is reproducible with:

```bash
DATABASE_URL=postgresql://.../bz_demo_tour DEMO_TOUR_SEED=1 \
  ./venv/bin/python scripts/seed_demo_tour.py
```

The seeder refuses to run unless `DEMO_TOUR_SEED=1` and the database name
contains `demo`.

**Demo accounts** (local demo only — never valid in production):

| Role | Credential |
|---|---|
| Construction owner | `admin@example.com` / `TourDemo123!` |
| Construction client | `client@example.com` / `TourDemo123!` |
| Construction crew | phone `+15555550101`, PIN `2468` |
| Broom owner | `admin@example.com` / `TourDemo123!` |
| Broom host | `host@example.com` / `TourDemo123!` |

The demo was run with OTP disabled, outbound automation off and no vendor keys,
so nothing was emailed, texted, called or charged while capturing.

---

## 3. BuildStack Construction

### 3.1 Public visitor

The public site does the selling before anyone logs in.

![Construction home](images/construction-public-home.jpg)

- **Services** — the trades and project types the company takes on.
- **Portfolio** — real before/after project photography.
- **Instant quote** — a homeowner gets a ballpark in under a minute.
- **Investors** — the rental make-ready offer for landlords and STR owners.
- **Get started / Contact** — the lead form, which lands directly on the owner's
  lead board with a first-reply draft.

![Services](images/construction-public-services.jpg)

![Portfolio](images/construction-public-portfolio.jpg)

![Instant quote](images/construction-public-instant-quote.jpg)

![Investors / rental make-ready](images/construction-public-investors.jpg)

The footer carries the construction phone (`+1 (757) 846-9275`), the licence
statement and the link to the Broom site — the two brands never share a phone
number or sender identity.

---

### 3.2 Owner / admin

The owner signs in at `/login`.

![Owner sign-in](images/construction-owner-login.jpg)

#### Today / Pipeline

![Pipeline](images/construction-admin-pipeline.jpg)

One screen for the day: new leads, deposits, follow-ups and the tools that need
attention. This is the default landing page after login.

#### Bids — the solicitation board

![Bid board](images/construction-admin-bids.jpg)

The board is the heart of the sales pipeline:

- **Pull sources** — BuildingConnected, permits, RSS/JSON feeds, or a pasted
  export. Pulls update existing rows and never overwrite a status.
- **Status pipeline** — `new → drafting → sent → shortlist → won / lost /
  withdrawn`, with filter chips and an **Archived** view.
- **Due-state** — only unbid work (`new`/`drafting`) can show **overdue**. A
  sent or shortlisted bid shows **`Submitted · due <date>`**, because the wait
  belongs to the GC. Won/lost/withdrawn never show red.
- **Quick actions** — takeoff, plans and documents, send bid, SOW / quote /
  contract PDFs, pull documents from the solicitation email, set status, update
  the amount, **Won** / **Lost**, and delete.
- **Aging submitted bids** — after seven days past the due date the card offers
  an editable **Request status update** check-in addressed to the GC on file.
- **Auto-archive** — unbid rows past the grace window leave the active board
  automatically and remain available under **Archived**.

#### Bid detail

![Bid detail](images/construction-admin-bid-detail.jpg)

The full working file for one job: GC and owner of record, location, due date,
takeoff and cost lines, document cabinet (SOW, itemized pricing, contract,
plans), generated PDFs, click-and-sign link, PNC send, solicitation notes and
the send-to-contractor panel.

#### Projects

![Projects](images/construction-admin-projects.jpg)

Won bids become projects. The project view carries the job address, schedule,
assigned crew, documents, invoices and links back to the bid.

#### Payroll

![Payroll](images/construction-admin-payroll.jpg)

Crew hours flow from timesheets into a payroll run: regular and overtime,
hourly vs salaried, per-worker pay, and the direct-deposit/check records.

#### Books

![Books](images/construction-admin-books.jpg)

Invoices, expenses, job cost and margin, and the ledger. A job's P&L is built
from cost lines, timesheets and payments rather than retyped totals.

#### Leads

![Leads](images/construction-admin-leads.jpg)

Inbound website leads with source, budget, timeline and status. A lead can be
linked to a bid, converted to a project, or worked from the call list.

#### Monitor

![Monitor](images/construction-admin-monitor.jpg)

Runtime health for the owner: transports, background jobs, schema and the
status of the integrations the app depends on.

#### Settings

![Settings](images/construction-admin-settings.jpg)

Integrations, security, company details and the switches that control
automation. Credentials live in the environment file, never in this page.

---

### 3.3 Client portal

The homeowner or property owner signs in separately at `/portal/login`.

![Client sign-in](images/construction-client-login.jpg)

![Client portal](images/construction-client-portal.jpg)

The client sees only their project:

- progress and the payment schedule,
- **Pay** links for the next invoice,
- project documents and photos,
- a message thread with the office,
- their account and password.

They never see bids, margins, payroll, other customers or the admin navigation.

---

### 3.4 Crew app

Crew sign in with phone and PIN at `/crew`, or install the phone app.

![Crew sign-in](images/construction-crew-login.jpg)

![Crew dashboard](images/construction-crew-dashboard.jpg)

![Crew hours](images/construction-crew-hours.jpg)

![Crew pay](images/construction-crew-pay.jpg)

![Crew training](images/construction-crew-training.jpg)

![Phone app](images/construction-crew-app.jpg)

The crew surface is deliberately narrow:

- clock in/out and see today's job,
- submit hours and see approved/pending time,
- see pay and paycheck history,
- complete the assigned safety/training deck,
- install the PWA to the home screen.

No customer contact details, pricing or office data are exposed.

---

## 4. Broom Service

### 4.1 Public visitor

![Broom home](images/broom-public-home.jpg)

The public site sells STR operations: guest-funded turnovers, host management,
and a booking flow that does not require the host to pay out of pocket.

![Broom portfolio](images/broom-public-portfolio.jpg)

---

### 4.2 Admin / owner

Broom's owner signs in at `/login`.

![Broom owner sign-in](images/broom-admin-login.jpg)

#### Operations dashboard

![Broom dashboard](images/broom-admin-dashboard.jpg)

Active hosts, scheduled turnovers, tracked customers and recent leads at a
glance, plus the next operations and the admin override to schedule a turnover
for a host's property.

#### Turnover calendar

![Broom calendar](images/broom-admin-calendar.jpg)

Every scheduled clean and inspection, with the property, guest and payment
status. The calendar is the operational source of truth for the week.

#### Hosts

![Broom hosts](images/broom-admin-hosts.jpg)

Host accounts, their properties, portal provisioning and the link between a
host and their bookings. A host can be created from a lead or invited directly.

#### Leads

![Broom leads](images/broom-admin-leads.jpg)

The growth pipeline for host acquisition and rental analysis requests.

#### Accounting

![Broom accounting](images/broom-admin-accounting.jpg)

Payments collected, cleaner pay and the money side of each turnover.

#### Messages

![Broom messages](images/broom-admin-messages.jpg)

Office announcements and threads with hosts and crew.

#### Access

![Broom access](images/broom-admin-access.jpg)

Role and permission controls for the team.

---

### 4.3 Host portal

Hosts sign in at `/host-login`.

![Host sign-in](images/broom-host-login.jpg)

![Host portal](images/broom-host-portal.jpg)

The host sees their own world:

- next turnover and the full upcoming schedule,
- their properties and addresses,
- each booking's guest, service, channel (Airbnb / VRBO / direct) and payment
  status,
- completed jobs and cleanings logged,
- the welcome deck and logout.

They do not see other hosts, office accounting or the crew roster.

---

### 4.4 Guest / customer

Guests book at `/book` without an account.

![Book a clean](images/broom-public-book.jpg)

- choose a service (turnover, deep clean, mid-stay),
- pick a date and time,
- add the property address for dispatch,
- **Book & Get Payment Link** — the guest funds the turnover, the host pays
  nothing out of pocket,
- or upload a room photo for an instant ballpark before booking.

The booking becomes a calendar event with a payment status the office and host
can both see. There is no guest login; the payment link and booking reference
are the guest's access.

---

## 5. How the two connect

```
Homeowner / investor
        │
        ├── BuildStack Construction ── renovation, make-ready, repairs
        │        │
        │        └── client portal: progress, invoices, documents, messages
        │
        └── Broom Service ─────────── STR operations after the renovation
                 │
                 ├── host portal: properties, turnovers, payments
                 └── guest booking: clean, pay, review
```

A rental make-ready renovation on the construction side can hand the property to
Broom for staging, listing and turnover management. The sites link to each other
in navigation, but customer records, phone numbers and sender identities stay
with the brand that owns them.

---

## 6. Role and feature matrix

| Capability | Construction public | Construction owner | Construction client | Construction crew | Broom public | Broom admin | Broom host | Broom guest |
|---|---|---|---|---|---|---|---|---|
| Browse services / portfolio | ✓ | ✓ | — | — | ✓ | ✓ | ✓ | ✓ |
| Instant quote / lead form | ✓ | — | — | — | ✓ | — | — | ✓ |
| Book a clean | — | — | — | — | ✓ | ✓ | — | ✓ |
| See bid pipeline | — | ✓ | — | — | — | — | — | — |
| Takeoff, pricing, documents | — | ✓ | — | — | — | — | — | — |
| Send bid / contract | — | ✓ | — | — | — | — | — | — |
| See project progress | — | ✓ | ✓ | — | — | — | ✓ | — |
| Pay an invoice | — | ✓ | ✓ | — | — | — | — | ✓ |
| Message the office | — | ✓ | ✓ | — | — | ✓ | ✓ | — |
| Clock in / submit hours | — | ✓ | — | ✓ | — | ✓ | — | — |
| See payroll / books | — | ✓ | — | — | — | ✓ | — | — |
| Manage hosts / properties | — | — | — | — | — | ✓ | — | — |
| See own property schedule | — | — | — | — | — | ✓ | ✓ | — |
| Manage team permissions | — | ✓ | — | — | — | ✓ | — | — |

---

## Notes

- The screenshots are from `127.0.0.1` demo instances. Public pages were also
  captured from the live construction site so the visitor section reflects the
  deployed design.
- Payment checkout, SMS/voice, email sending and the paid enrichment providers
  were intentionally **not** exercised while capturing. Their configuration and
  entry points are visible in the admin screens; no live message or charge was
  made.
- Demo credentials only exist in the throwaway demo databases. Production uses
  its own environment file and is never seeded with this data.
