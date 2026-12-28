# Tiger One — web build (v0.1)

This is the hosted-app replatform of the original Tiger One desktop tool.
Same business rules (recipes, stock reservation, quote/order lifecycle),
now as a FastAPI service on Postgres, plus a first working slice of the
field-facing pieces: driver delivery link, GPS tracking, digital POD.

## What's in here

- `app/models.py` — the data model (Postgres-ready via SQLAlchemy;
  runs on SQLite with zero setup for local dev). Same tables as the
  desktop app's `database.py`, plus new `deliveries` / `location_pings`
  tables for tracking and POD.
- `app/crud.py` — the business logic: recipe-driven stock reservation on
  quote acceptance / order confirmation, the same rounding rules, plus
  the new delivery/POD/tracking functions.
- `app/security.py` — bcrypt password hashing (the desktop build used
  unsalted SHA-256 — this replaces it now that the app is internet-facing).
- `app/main.py` — the API: login, customers, materials, quotes, orders,
  and the driver-facing routes.
- `app/templates/delivery.html` — the driver's page: no login needed,
  just the link. Shows the order, pings GPS in the background while
  open, and captures a signature + optional photo for sign-off.
- `tests/test_business_rules.py` — the original desktop self-test suite,
  ported to pytest, plus new tests for the delivery/POD/tracking flow.
  All passing.

## Allocate stock (the manual failsafe)

Every quote and order now has an `allocate_stock` flag (defaults to `True`).
An Accepted quote or Confirmed order only reserves materials if this is
`True` — so a quote accepted for a job next week can be left un-reserved
for now, keeping stock free for what's happening in the next day or two,
then switched on when it's actually needed:

```
POST /api/quotes/{quote_id}/allocate-stock?allocate=false
POST /api/orders/{order_id}/allocate-stock?allocate=true
```

Flipping it doesn't touch the status or the lines — it just adds or
removes the reservation.

## What's NOT in here yet

- A hard stop preventing `available` stock from going negative when
  something IS allocated — the allocate_stock flag above is a manual
  failsafe for holding reservations back, not a check on whether enough
  stock actually exists. Worth deciding on before this goes live.
- A proper migrations tool (Alembic). Right now `database.py` has a small
  stopgap that adds new columns to the live Postgres database automatically
  on startup — fine for the changes made so far (all nullable, additive),
  but worth replacing before schema changes get more involved.

## Timezone display fix (September 2026)

Found and fixed a systemic bug: every stored timestamp is UTC, but
seven different places across the app (Vehicles, clock points,
timesheets, the driver dashboard, the printable timesheet PDF) were
displaying it as-is with `.strftime()`, with no conversion to UK local
time. During British Summer Time (UTC+1, in effect right now), that
showed everything exactly an hour behind reality — this is what caused
"Last seen" on the fleet map to look stale.

Fixed with one shared module, `app/tz.py`, rather than patching each
spot differently:

- **`uk_time_str(dt)`** — for anywhere a time gets displayed to a
  person (Jinja filter `| uk_time`, or called directly in the PDF
  generator). Uses `zoneinfo` to handle the GMT/BST transition
  automatically — correct in both summer and winter, not a hardcoded
  +1 hour that would then be wrong for half the year.
- **`utc_iso(dt)`** — for anywhere a timestamp gets sent to the browser
  as JSON (the fleet map's position feed, the office notification
  toast). A naive stored datetime now always carries an explicit UTC
  marker when serialized, so JavaScript's own `Date` parsing can't
  silently misinterpret it as already being local time — the fleet
  map's "time ago" calculation had the same underlying bug for the
  same reason.

Tested directly against the actual bug: a vehicle position stored as
13:00 UTC now correctly shows as 14:00 on `/vehicles` — confirmed live,
not just via the unit tests (which also check the opposite case, GMT in
winter, matches UTC exactly — proving this isn't a hardcoded offset).

## Quote and order PDFs now work on Render

They didn't used to — `pdf_engine.py` (still in the repo, now unused)
worked by shelling out to a locally-installed Edge or Chrome browser,
which exists on the office PC but not on Render's servers, so clicking
the PDF button on a live order gave a "Chrome could not be found" error.
`quote_pdf.py` replaces it with the same `reportlab`-based approach as
the POD and sales-report PDFs — tested with a 30-line quote to confirm
the item table paginates correctly across pages, header row repeating on
each page, before this was called done.

## Driver tracking (Traccar, via the driver's tablet) and live ETAs

Live and confirmed working against a real Traccar server (self-hosted on
Hetzner), not just the simulated one used in tests.

- **Drivers are tracked, not vehicles.** The **/drivers** page has a *Tracking
  device ID* per driver — the Device identifier typed into the Traccar Client
  app on that driver's tablet. The **Vehicles** list stays purely for choosing
  which vehicle a driver has on each job.
- A background task polls Traccar's REST API every 30 seconds and updates
  each linked driver's last known position — only runs at all if
  `TRACCAR_URL`, `TRACCAR_USERNAME` and `TRACCAR_PASSWORD` are set as
  environment variables.
- **/drivers/map** (the old /vehicles/map redirects there) shows every driver
  with a known position as a live pin, labelled with their name, the vehicle and
  the job they're on (Leaflet + OpenStreetMap, no API key needed), auto-refreshing.
- A Traccar outage (or it simply not being configured) never breaks
  anything else — same principle as the Xero integration.

**ETA on the dashboard's job cards** — once a delivery is En Route and
its driver's tablet has a recent position, the job card shows "ETA n min" next
to the status pill. Calculated using free OpenStreetMap-ecosystem
services deliberately, not Google — **Nominatim** to turn the site
address into coordinates (geocoded once per order, then cached, not
re-looked-up on every calculation) and **OSRM** for the actual driving
time. Both are the public demo servers, not self-hosted — fine for
testing at low volume, but worth moving to a self-hosted or paid
instance before relying on this at real commercial scale, since the
public ones are rate-limited with no uptime guarantee.

Both calls are wired into the *same* 30-second background cycle that
already syncs Traccar positions — not triggered by a dashboard page
load — specifically so refreshing the dashboard (or several people
having it open at once) never hammers those free public services.
A driver whose tablet hasn't reported a position in the last 10 minutes is
skipped rather than shown a stale, misleading ETA.

I could not test the live OSRM/Nominatim calls myself — this sandbox
can't reach those public servers either, same limitation hit with the
POD map image earlier. What's tested and proven: the caching, the
10-minute staleness cutoff, the En-Route-only gating, and that a
routing failure never breaks the dashboard (all with a simulated
routing service, mirroring the Traccar/Xero test pattern). The actual
"does a real address resolve to a real ETA" question is the one thing
that needs a real check once this is live.

## Xero

One-way only — Tiger One is the source of truth for the business; Xero is
kept updated automatically purely for reconciliation on the accounts side.
Nothing flows back the other way.

- Office staff connect it at **/xero** — a "Connect to Xero" button starts
  the standard OAuth flow, then shows which organisation is connected.
- **New customers** get pushed to Xero as Contacts automatically the
  moment they're saved (matched by name first, so connecting to a Xero
  org that already has these customers doesn't create duplicates).
- **Completed orders** (i.e. actually delivered) get pushed as an
  Authorised invoice automatically the moment their status becomes
  `Completed` — idempotent, so re-saving Completed never creates a
  second invoice.
- A Xero outage or misconfiguration never blocks office work — saving a
  customer or completing an order always succeeds even if the Xero push
  fails. If a push does fail, a "Retry sync" button appears next to that
  order on the Orders page so the office can see it and retry manually.

Three environment variables needed on Render for this to work:
`XERO_CLIENT_ID`, `XERO_CLIENT_SECRET` (from the app you create at
developer.xero.com), and `XERO_REDIRECT_URI` (must be exactly
`https://<your-render-url>/xero/callback`, entered letter-for-letter in
the Xero app's settings too).

## Timetable (15-minute day view)

**Job Board → 📅 Timetable view** (or `/timetable`) shows each driver's day from
08:00 to 20:00 in 15-minute blocks, alongside the existing kanban board
(which stays as it was). Drag a job from the "To schedule" panel into a
driver's slot (new jobs default to 2 hours), drag it to move it to another
time or driver, or drag its bottom edge to shorten/stretch it in 15-minute
steps. A driver can't be double-booked: an overlapping drop shows red and
snaps back. Dropping a job back on the left panel unassigns it. The driver's
own job list follows the timetable order and shows each job's time window.
Click (or tap) any empty slot to add a non-delivery task — yard work,
maintenance, vehicle servicing, training, other — with a length, notes and
driver; it sits in the timetable like a job (move, stretch, click to edit or
delete, and it blocks double-booking) and shows on that driver's app under
"Other tasks". Works with touch as well as a mouse. Needs two new `deliveries` columns
(`start_minutes`, `duration_minutes`), added automatically on deploy.

## Push notifications (driver job alerts)

A driver can tap "🔔 Enable job alerts" on their jobs page (`/driver`) to
get a real phone/tablet notification — the kind that shows up even when
the Tiger One app isn't open — whenever a job is scheduled or
reassigned to them. This is on top of the existing in-app "your job
list has been updated" banner, which only ever catches an update while
the driver happens to have the page open.

It uses the standard Web Push protocol (the same mechanism behind push
notifications on any installed web app), which needs a VAPID keypair —
a public/private key pair that identifies this server to the browser
vendors' push services (Google's for Chrome, Mozilla's for Firefox,
etc.), so they'll agree to deliver a notification on this server's
behalf. Three environment variables need setting on Render:

- `VAPID_PUBLIC_KEY=BPVVz2LuTnJ-rKXf7XY2230g9Ee61NKAS59gSsivFIFNxmb8GGE3JRHPeeQaSJocfeo4HSpcySbfOX5TKsnG5og`
- `VAPID_PRIVATE_KEY=AfE9E4WATVtI7ENx0vesMJt8F1k230V9sOMslm8MKec`
- `VAPID_CLAIM_EMAIL=dan-anderson@sky.com`

These are a real, generated keypair — treat `VAPID_PRIVATE_KEY` like a
password (don't share it, don't commit it anywhere); `VAPID_CLAIM_EMAIL`
is just a contact address the push services may use to reach you if
something's wrong with how the server is sending pushes, it's not shown
to drivers. If you'd rather generate your own pair instead of using the
one above, run `vapid --gen` (installed as part of `pywebpush`) and set
the three variables from its output.

Until all three variables are set, this feature is a complete no-op —
the "Enable job alerts" button simply doesn't appear, and nothing else
about scheduling or reassigning a job changes. Same "never breaks core
work" principle as Traccar/Xero: a push failing to send (expired
subscription, browser offline, misconfigured keys) never blocks
scheduling a delivery; an expired subscription is just quietly cleaned
up.

I generated and round-trip-verified the keypair above, and confirmed
`pywebpush` sends correctly-shaped requests, but I could not verify an
actual notification arriving on a real phone — this sandbox has no
route to Google's/Mozilla's push services, the same limitation as the
OSRM/Nominatim routing calls above. Worth a real test with one driver's
tablet once this is live, the same way the live ETA calculation was.

## Sales reports

**/reports** — pick any date range (defaults to the last 7 days) and see
completed (delivered) orders in that window: order count, subtotal, tax,
and total, plus the full list. "Download PDF" is the main option — a
proper branded report (KPI summary + itemised table + total), generated
with `reportlab` so it works identically on Render as on the office PC,
no Excel or any spreadsheet software needed to read it. A CSV export is
still there as a small secondary link for anyone who does want the raw
data, but PDF is the one built for actually handing someone a report.
Built as a flexible date range rather than a fixed "weekly" report so it
covers weekly, monthly, or any custom period
without needing separate buttons for each.

## Job board (kanban)

**/kanban** — a drag-and-drop view of a chosen day: an "Unassigned"
column for Confirmed orders due that day with no driver yet, and one
column per driver showing what's scheduled for them. Two drag actions:

- **Unassigned → a driver's column**: schedules that order to them for
  the selected date (no vehicle picked here, to keep the drag quick —
  add one on the Orders page afterwards if needed).
- **One driver's column → another's**: reassigns the job, reusing the
  same `reassign_delivery` logic already in place — so it's blocked once
  a job's already been signed off, same as before.

**The driver's own app picks up the change automatically.** Their
dashboard polls a small endpoint every 15 seconds comparing their current
job list against what was there when the page loaded; if it's changed
(reassigned away, or a new job scheduled to them), a banner appears —
"🔄 Your job list has been updated — tap to refresh." Verified live with
two real driver accounts: reassigning a job from one driver to another
correctly empties it from the first driver's list and adds it to the
second's, not just on the office's board.

**Scheduling no longer requires knowing the driver upfront.** A job can
be confirmed for a date with just a date (and optionally a vehicle) and
no driver at all — it sits in the Unassigned column, exactly like an
order that hasn't been scheduled at all, until it's dragged onto a
driver. A job can also be dragged *back* to Unassigned if a driver falls
through — this fixed a real bug along the way: driverless deliveries
used to silently vanish from the board entirely rather than showing up
anywhere, since nothing was grouping them. The Orders page has the same
capability too (an "Unassign driver" button next to Reassign), for
anyone who'd rather not use the drag board for this.

**Vehicle picker directly on each card.** Fixes a second real bug: the
original quick-schedule drag action didn't capture a vehicle at all, so
jobs scheduled from the board came out with no truck assigned. Rather
than complicating the drag gesture itself, each card now has its own
vehicle dropdown — pick one any time, no need to leave the board or
touch the Orders page.

**Cards can be dragged up and down within a driver's column** to set
priority order for the day — and the driver's own dashboard genuinely
follows that order, not just the office's view of it. Verified live: a
driver's job list started in creation order (Job 1, 2, 3), the office
reordered to (3, 1, 2) on the board, and the driver's actual dashboard —
not the kanban data, the real page they'd see — updated to match.
Newly scheduled or reassigned jobs land at the end of a driver's queue
by default, not at an arbitrary position or overwriting what's there.

## Fleet, reassignment, and completion notifications

- **Vehicles** (`/vehicles`) — the fleet, added once. Scheduling and
  reassigning a delivery now picks from a dropdown instead of a driver
  typing a plate in by hand.
- **Removing a driver** (`/drivers`) is a soft-delete — it blocks their
  login and drops them off the active list, but keeps their delivery and
  vehicle-check history intact rather than deleting it.
- **Reassigning a job** — any delivery that isn't yet Delivered has a
  "Reassign" control on the Orders page to change driver and/or vehicle
  (wrong driver assigned, a truck's broken down, etc). Blocked once a
  delivery's already signed off, since that history shouldn't change
  retroactively.
- **Completion notifications** — a dismissible toast (bottom-right) on
  every office page, polling every 20 seconds for newly-signed PODs.
  Auto-clears after 15s if not dismissed. Worth knowing: it only catches
  drops signed off while an office page is already open — it doesn't
  currently remember what happened while nobody had a page open, so
  there's no catch-up notification after being away. Fine for a first
  version; a "since I was last here" version is a natural next step if
  that matters in practice.

## Daily vehicle checks

- **/driver/vehicle-check** — the driver's daily walkaround check, built
  from the official DVSA HGV walkaround checklist (the same standard
  Predrive and similar apps are built around) — grouped into Inside the
  cab / Outside the vehicle / Concrete equipment (mixer drum, water tank,
  load security), each item a Pass/Defect toggle, defect notes, and a
  signature. One per driver, per vehicle, per day.
- The driver dashboard shows a prominent reminder banner until today's
  check is done — it's a visible nudge, not a hard block on viewing jobs,
  since trapping a driver from seeing their work over a paperwork step
  felt like the wrong trade-off for a first version.
- Office sees everything submitted at **/vehicle-checks**, with any
  check that has a defect clearly flagged alongside the driver's notes.

## Driver hours

Simplified after talking it through with the client — the tachograph
already covers driving-hours detail properly, so there's no need for this
app to shadow that with its own separate driving activity-tracking. What's
here now is deliberately basic:

- **One QR code in the office** (`/clock-points` → add a location, print
  its QR — a real, scannable PNG, decoded and verified during testing).
  Drivers scan it to **start work** in the morning and **finish work** at
  the end of the day. No PIN, no login for this specific action — just
  tap your own name from a list and tap Clock In/Clock Out. This is a
  deliberate trust-based choice for a small team (confirmed with the
  client) — anyone could tap someone else's name, and that's accepted as
  a fine trade-off for now. Everything else in the driver app (viewing
  jobs, signing PODs, GPS tracking, vehicle checks) still requires the
  PIN login as before — only the clock action itself is relaxed.
- **Finishing work requires entering today's driving hours first** — read
  off the tachograph after the last drop-off of the day. This is a real,
  server-enforced requirement, not just a UI nudge: confirmed working
  even with the login removed — a request that skips the driving-hours
  field is rejected regardless of who's making it.
- **/timesheets** then shows both figures automatically, per driver, per
  date range: total hours worked (straight from clock-in to clock-out)
  and driving hours (from what the driver entered). Office can still add
  or correct a day's driving-hours entry here too — e.g. after actually
  checking the chart or card — using the same record the driver's own
  entry writes to.
- Deliberately **not built**: any compliance limit checking or alerts
  (e.g. "approaching the 9-hour driving limit"). Which specific
  thresholds legally apply depends on vehicle type and exemptions that
  are genuinely worth confirming with a transport compliance advisor
  before they're hard-coded into software — this gives accurate raw
  numbers to check against whatever the real rules turn out to be.
- **Rolled back**: the earlier version of this had a separate QR per
  vehicle for "start driving" with automatic handover between drivers.
  Removed on the client's steer, since it duplicated what the tachograph
  already tracks. If it's ever wanted again, the git history has a
  complete, tested implementation to revive rather than rebuild from
  scratch.
- **Printable weekly timesheet** — **/timesheets**, "Download PDF": one
  row per calendar day (worked, rest, or holiday), with total hours
  worked and total driving hours as the last row, right after the last
  day — same shape as the office's own weekly example (7:30am–5pm =
  9.5 hrs). Rendered with `reportlab`, so it works the same on Render
  as on the office PC.
- **Holiday days** — added by the office at **/timesheets** (a driver
  isn't expected to clock in on a day marked this way). Shows as HOLIDAY
  on the timesheet at zero hours, rather than the previous practice of
  logging a fake 8-hour shift to process holiday pay, which quietly
  skewed Working Time Directive totals. Tested specifically: marking a
  day as holiday zeroes it out on the timesheet even if a real shift or
  driving-hours entry already exists for that date — holiday always
  wins, and the weekly totals correctly exclude it either way.
- **Forgotten clock in/out** — same idea, same place: "Add or correct a
  shift" lets office enter the actual clock-in and clock-out time for a
  day directly. If there's already something there for that day (a
  partial forgotten scan, or an earlier correction), it's replaced
  cleanly rather than left alongside the new entry — tested specifically
  to confirm this never silently doubles someone's hours. Shows a small
  "(corrected)" tag on the timesheet so it's visibly distinct from a
  normal QR-scanned day, with a Remove option if it needs undoing.

## Office staff logins and the Admin role

Office staff no longer share one login — each person gets their own
username and password.

- **/staff** (Admin role only) — add a named office login: full name,
  username, password, and a role (Sales, Commercial Manager, Office, or
  Admin). Quotes and orders they create are attributed to their actual
  name (`created_by`), not always "admin".
- **Admin** is the one role with extra powers: managing staff accounts,
  and permanently deleting quotes and orders (everyone else can only
  change status — Draft, Accepted, Cancelled, etc). This exists
  specifically for cleaning up test/demo data during a soft rollout
  without it skewing real sales figures.
- The original seeded `admin` / `tigerone` account is now the Admin
  account — on upgrade, if that account already exists with its old role,
  it's promoted to Admin automatically the next time the app starts, not
  just on fresh installs.
- Deleting a quote or order is a genuine hard delete, not a status change
  — its line items and stock reservations are released automatically, and
  for orders, any scheduled/completed deliveries (and their GPS pings) are
  removed too, so nothing gets left orphaned in the database. If an order
  had already been pushed to Xero as an invoice, deleting it here does
  **not** touch or void that invoice in Xero — only the Tiger One record.
- Permission checks happen on the server, not just by hiding buttons in
  the UI — confirmed by testing that a non-Admin user's direct POST to a
  delete endpoint is silently ignored, not just hidden from their screen.
- **Admin can also delete customers** (/customers) — since a customer
  can't be removed while quotes/orders still point at it (that link is
  required, not optional), deleting a customer cascades: every quote and
  order for that customer goes too, cleanly, with the same reservation
  cleanup as deleting them individually. The confirm dialog tells you
  how many quotes/orders will go with it before you commit — built for
  wiping out fake test customers created during the soft rollout without
  having to delete each of their quotes/orders by hand first.

## Clocking in/out (QR code / base-tablet kiosk)

Clocking is ONLY possible by scanning a clock point's QR code (or using the kiosk tablet at the same address): tap your name, enter your PIN. The driver app itself has no clock in/out.

**Set up**
1. Office: *Clock Points* -> create a clock point (e.g. "Base Tablet").
2. On the tablet open `https://tigerone.app/driver/clock/<token>` (each clock point shows its kiosk address with Open and Copy buttons on the Clock Points page), add it to the home screen, and turn off screen lock/sleep.
3. Drivers use their normal driver PIN.

**What drivers can do:** clock in and clock out. Nothing else - driving hours now come from the tachograph, which the office enters on the Timesheets page.

**Security:** the PIN is re-checked on every action; 5 wrong PINs locks that driver for 60 seconds (counter is in memory, so it resets on app restart). Office users cannot use the kiosk. Reprint any old QR codes from the onrender address so they point at tigerone.app.

## Calendar on the Home screen

**Simple way (recommended):** *Settings -> Home calendar*. Open calendar.google.com/calendar/embedhelper signed in to the office Google account, tick the calendars to show (each keeps its Google colour), click *Copy code*, paste it into that Settings box and save. Home shows Google's own calendar view. No keys, no Render settings. People see private calendars when their browser is signed in to the Google account that can view them.

**Adding events:** the calendar is view-only inside Tiger One; the **+ Add event** button opens Google Calendar's new-event screen in a new tab. Google Calendar is a stop-gap while testing - the plan is to move scheduling into Tiger One's own timetable.

**Optional "Connect with Google" mode** (themed calendar with Month/Week/Agenda and a legend): only used when no embed code is saved and `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` are set in Render (Google Cloud project with the Calendar API, OAuth consent screen "In production", redirect `https://tigerone.app/google/callback`). Each office user then presses *Connect Google Calendar* on Home.

## Invoices (made in Tiger One, Xero keyed by hand for now)

*Orders -> Invoice* raises an invoice from the order: its lines as delivered plus any extras the customer accepted at sign-off (priced from the price list). It starts as a **Draft** you can edit (lines, prices, dates, notes) - an extra with no price has to be priced before it can be sent. If an order already has an invoice, pressing **Invoice extras** raises a small separate invoice for extras not yet billed.

**Send:** *Send via WhatsApp* opens WhatsApp (the customer's mobile, a ready-written message) with a private link; *Email* does the same by email; *Copy link* for anything else. Sending locks the invoice. The customer's link (`/i/<token>`) is a phone-friendly page with the lines, a PDF download and your bank details; drafts can't be opened. Mark it **Paid** when the money arrives.

**Changes after sending:** *Revise* issues a credit note for the whole invoice and opens a new draft copy to correct and re-send. The original is kept (marked Credited).

**Xero:** every sent invoice and credit note shows "Not in Xero" until someone keys it into Xero (use the same number) and ticks *Entered in Xero*. *Invoices -> Not in Xero yet* is that to-do list. While an order has a Tiger One invoice, the old automatic "push to Xero on Complete" is skipped so you don't get a duplicate.

**Settings -> Invoicing details** holds the company name/address, VAT and company numbers, bank details, number prefixes and next numbers, payment days and the footer text. The values in [square brackets] are placeholders until you edit them. Have your accountant check the layout and wording.

## Extras (customer acknowledges before signing)

On the driver's job page, **Extras** shows big tap tiles from *Products & Services* (plus "Other" for free text). Tap one, set the amount with the large +/- buttons, tap Add. No prices are shown on the tablet: catalogue items are priced automatically from the office price list (quantity x default price); "Other" is priced by the office.

At sign-off the customer must tick to acknowledge ALL extras - the extra work added here AND any extra concrete the driver reported delivering (drop quantity above the order) - with the terms wording (Terms and Conditions + immediate payment). The server refuses a sign-off with unacknowledged extras. Accepted extras show on the signed POD PDF (no prices), notify the office and appear on *Drop Updates* with their price until someone ticks Done. The wording is `EXTRA_WORK_TERMS` in `app/crud.py` - replace it with your real T&Cs text; the wording shown is stored with each extra.

## Driver app: Tomorrow, and timetable Week/Month

The driver home has a **Tomorrow** section (read-only prep: time, customer, site, materials and quantities, notes - no prices). The Timetable has a **Day / Week / Month** switch: week = each driver across Mon-Sun plus a "Needs a driver" row; month = calendar grid; click a day to open it in the day view to schedule.

## Job details and drop updates (driver reports the actual quantity)

**Driver side:** each job on the driver page shows the mix, quantity and any order notes; the job page has a "What you're delivering" card. If the real drop differs (e.g. 7 m3 ordered, 9 m3 poured) the driver enters the actual quantity under "Different amount delivered?" before signing off. Drivers never see prices or the extra cost - they just get confirmation the office has been told, and can add notes. The signed POD prints the delivered quantity.

**What happens automatically:** the order line, totals and stock reservation update; the office gets a pop-up and a red badge on **Drop Updates** in the sidebar; if the order already has a Xero invoice it is amended in Xero. If there is no invoice yet (invoices are raised when an order is marked Completed) it simply uses the new quantity then.

**Office:** the Drop Updates page shows what changed, the money difference (take extra / credit), and whether the Xero invoice was updated. If Xero could not be updated (already paid, Xero down) it says so with a Retry button - amend by hand in Xero if paid. Tick **Done** once the payment/invoice is dealt with.

Limits: drivers can only change quantities until the delivery is signed off (after that the office edits the order); quantities up to 500; if one order has several deliveries the change applies to the order lines.

## Messages (office <-> driver chat)

One conversation per driver, kept permanently in the database. **Office:** *Messages* in the sidebar (red badge + pop-up when a driver writes). **Drivers:** *Messages* tab in the driver app (badge for unread), plus a "Message the office about this job" button on each job, which tags the message "Re: <order number>". Open chats refresh every few seconds; if a driver has turned on job alerts they also get a phone notification when the office writes.

**Message everyone:** the office's *Message everyone* button sends one message to all active drivers (a copy in each driver's chat, tagged "To everyone", so each has their own read receipt and can reply privately). **Ticks:** under your own messages, "Sent" means delivered to the system and "Read" (with the time) means the other side opened it. **Reactions and emoji:** tap any message to react (thumbs up, heart, laugh, wow, thanks, tick); tap the same one again to remove it. The smiley button next to the message box inserts emoji.

Notes: otherwise chats are one-to-one; text only (no photos); any office user can see and reply to every driver's chat; reactions don't trigger phone notifications.

## Desktop notifications for the office

Each office user (on each PC) clicks **Turn on desktop notifications** at the top of the sidebar once and allows the browser prompt. After that Tiger One sends real Windows/Mac pop-ups (bottom-right of the screen), even with the app minimised or closed, when: a driver sends a message, a driver changes a delivered quantity (Drop Updates), or a delivery is signed off. Clicking a pop-up brings the app to the right page. A **Send a test notification** link appears once it's on.

**Inside the app too:** the sidebar shows unread counts on Messages and Drop Updates; the window title shows the total, e.g. "(3) Orders — Tiger One", and the installed app's taskbar icon gets the number badge. A pop-up also appears in the app (click it to open that chat or page; message pop-ups stay until dismissed) with a soft chime - switch the sound off with *Alert sound* at the top of the sidebar. On the Messages page, other drivers' unread counts update live.

Needs the same VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY / VAPID_CLAIM_EMAIL variables as the driver job alerts (see Push notifications above). The in-app pop-ups and badges still work as before. If pop-ups never appear: check Windows Focus assist / Do not disturb, and that Chrome or Edge notifications are allowed for tigerone.app.

## Installable driver app (PWA)

All driver-facing pages now link a proper web app manifest and a
minimal service worker — confirmed live (manifest parses, icons serve,
service worker registers with the right scope to cover `/driver/*`).
On Android, "Add to Home Screen" now produces a real standalone app
with its own icon and no browser address bar, not just a bookmark.

- Icon generated from the existing "ONE" brand mark (`app/static/icon-192.png`
  / `icon-512.png`) — no new artwork needed.
- The service worker deliberately does **not** cache or serve driver
  pages offline — job status, delivery state, and clock-in status must
  always be fresh. Its only job is satisfying the browser's
  installability requirement.
- It's served from the site root (`/sw.js`, not `/static/sw.js`) —
  a service worker can only control pages under the path it's served
  from, and driver pages live under `/driver/...`.

For an actual `.apk` file rather than "Add to Home Screen": see the
separate `tiger-one-driver-android` project (a WebView wrapper, with
native GPS/camera permission handling) — or try pwabuilder.com against
this same manifest for a no-code path to an APK.

## Driver logins, tracking and signed PODs

Drivers get their own account, separate from office logins:

- Office staff add drivers at **/drivers** — a name, a username, and a
  short PIN (4–6 digits). No password to remember.
- Drivers sign in at **/driver/login** — tap their name from a list, then
  enter their PIN on a big on-screen keypad. No typing a username.
- Once in, **/driver** shows just their own jobs as cards: project,
  customer, status, a "📍 Navigate" button that opens the site address
  directly in Google Maps, and an "Open job" button for the same POD page
  as before (signature pad, photo capture, GPS ping while it's open).
- Once a POD is signed, both the driver and the office can download it as
  a PDF (`/d/{token}/pod.pdf` for the driver/customer copy, or the "POD
  PDF" link next to the delivery on the Orders page for the office). This
  PDF is generated with `reportlab` — pure Python, so it works the same
  on Render as it does on your PC (same approach as the quote/order PDFs
  below).
- The signed-off location shows as a small static map with a pin (via
  `staticmap`, using OpenStreetMap tiles — no API key needed), not raw
  coordinates. If the map image can't be generated for any reason (no
  internet reachable, tile server down), it falls back to plain text
  coordinates instead of breaking the PDF — tested and confirmed working,
  though the map image itself (the "happy path") still needs a real test
  once deployed, since this sandbox's network can't reach the tile
  servers to prove that part end-to-end.
- Scheduling a delivery from the Orders page now picks a driver from a
  dropdown (instead of typing a name) and a date, so it shows up
  correctly on that driver's dashboard.

## Deploying to Render (GitHub)

1. Push this folder to a GitHub repo.
2. On Render, create a **Postgres** database first (free tier is fine for a demo) — note its name.
3. Create a **Web Service** from that GitHub repo:
   - Build command: `pip install -r requirements-render.txt`
   - Start command: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
   - Environment variables: `DATABASE_URL` (the Postgres "Internal Database URL" from step 2) and `SECRET_KEY` (any random string — this signs login sessions).
4. Render builds and gives you a public URL like `https://tiger-one-web.onrender.com` — reachable from any phone, tablet or PC, not just your office network.

`requirements-render.txt` pulls in `psycopg2-binary` on top of the normal
requirements — that's kept separate from `requirements.txt` because it
sometimes fails to install on Windows without extra build tools, but
installs cleanly on Render's Linux servers.

There's also a `render.yaml` in this folder — if you use Render's
"Blueprint" option instead of setting the service up by hand, it creates
the web service and the database together in one step, with `SECRET_KEY`
generated automatically.

**One thing to know for now:** uploaded photos and signatures (from the
driver POD page) are stored on the web service's own disk, which Render
wipes on every redeploy on the free tier. Fine for demoing the flow;
before drivers rely on it for real, that needs to move to a proper file
store (e.g. Render's paid persistent disk, or S3-compatible storage) —
happy to do that when you're ready to go beyond demo.

## Running it locally

**Windows — easiest way:** just double-click `RUN_TIGER_ONE_WEB.bat`. First
run it sets up its own Python environment and installs everything; every
run after that just starts the server. Leave the window open while you're
using it, and press `Ctrl+C` in that window to stop it.

**Manual way (any OS):**

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Defaults to a local SQLite file (`tiger_one.db`) with zero setup — the
first admin login is `admin` / `tigerone`, same as before.

For Postgres, first install the driver (`pip install psycopg2-binary`), then
set `DATABASE_URL` before starting, e.g.:

```bash
export DATABASE_URL="postgresql+psycopg2://user:password@host:5432/tiger_one"
```

## Running the tests

```bash
pytest tests/ -v
```

## Trying the driver page

1. Create a customer, material, product+recipe, and an order via the
   API (see `tests/test_business_rules.py` for the shapes, or hit
   `/docs` for the interactive API explorer once the server's running).
2. Confirm the order (`POST /api/orders/{id}/status?status=Confirmed`).
3. Schedule a delivery (`POST /api/orders/{id}/deliveries?driver_name=...&vehicle=...`)
   — this returns a `driver_link` like `/d/<token>`.
4. Open that link on a phone (or in a browser with location permission
   allowed) to see the driver's view, GPS pinging, and the sign-off form.


## Backups (off Render)

`app/backup.py` builds one zip containing **every table and the uploads folder**
(POD signatures and delivery photos, which live outside the database).

- **Settings -> Backups -> Download a backup now** (admin) for an on-demand copy.
- **Automatic:** set `BACKUP_TOKEN` (20+ random characters) in Render. The home Synology
  runs `tools/synology_backup.sh` from Task Scheduler (e.g. 06:00 and 18:00). It sends the
  token as `Authorization: Bearer ...`, checks the zip is readable and keeps 30 days.
  Without the token the endpoint answers 404.
- **Restore:** into a fresh, empty database -
  `DATABASE_URL=... UPLOAD_DIR=... python tools/restore_backup.py <backup.zip>`.
  It refuses to run against a database that already has data.
- Treat backups as sensitive: they hold customer data and password hashes.
