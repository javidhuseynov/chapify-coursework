# Chapify

![Tests](https://github.com/javidhuseynov/chapify-coursework/actions/workflows/tests.yml/badge.svg)

Self-service printing information system with integrated micro-payment functionality
(bachelor's thesis project, Vilnius University Kaunas Faculty).

A user uploads a PDF (and can look through it before uploading) or scans a paper document at a
printer, chooses which pages to print and the print settings, or a digital copy of the scan, sees
the calculated price, pays through a payment gateway and follows the print job until it is
printed. Administrators monitor the print queue, scans, payments, printers and the audit log.

Chapify serves many sites in the Baltic states (Lithuania, Latvia, Estonia). **Public printers**
(shopping centres, shops, stations) can be used by every customer. **Organisations** (universities,
companies) have their own printers, used only by their members; a user becomes a member by
confirming an email address at one of the organisation's domains (for example `@stud.vu.lt`).
The user chooses the printer where the copies come out.

The system consists of **three separate applications** that talk to each other only over HTTP:

```
                      ┌───────────────────────────── browser ─────────────────────────────┐
                      │  students and administrators                payers (card form)     │
                      └──────────────┬──────────────────────────────────────┬─────────────┘
                                     │                                      │
   ┌─────────────────────────────────▼──────────┐   checkout API    ┌───────▼────────────────────┐
   │ Chapify  (this folder, port 8000)          │ ────────────────► │ Chapify Pay (port 8001)    │
   │ web app + REST API + OpenAPI docs          │ ◄──────────────── │ gateway_service/           │
   │ requests, prices, payments, queue, audit   │  signed webhooks  │ test payment gateway       │
   └─────────────────────────────────▲──────────┘                   └────────────────────────────┘
                                     │ printer API (station key)
   ┌─────────────────────────────────┴──────────┐
   │ Print station  (print_station/)            │   one per printer; window or headless
   │ takes jobs, downloads PDF, "prints", reports│
   │ scans paper for waiting students, uploads it│
   └────────────────────────────────────────────┘
```

- **Chapify** (`chapify/`, `printing/`): Python 3.12+, Django 6.1, Django REST Framework, SQLite
  (PostgreSQL optional, see below);
  own CSS/JS (no CDN); OpenAPI 3 schema with Swagger UI at `/api/docs/`.
- **Chapify Pay** (`gateway_service/`): separate Django project with its own database, playing an
  external payment provider: checkout sessions, hosted card page (test cards only), signed
  webhooks with retries, merchant dashboard. A **Stripe test-mode** adapter can be used instead.
  See [gateway_service/README.md](gateway_service/README.md).
- **Print station** (`print_station/`): standard-library program with a window, one per printer,
  authenticated with a printer key. It prints and runs the printer's (simulated) scanner. See
  [print_station/README.md](print_station/README.md). Every printer prints through its station:
  Chapify manages printers, the station prints, scans and reports the printer's status. A printer
  whose station is not running is offline.

**Documentation:** [User guide](docs/USER_GUIDE.md) · [Administrator guide](docs/ADMIN_GUIDE.md) ·
[Requirement-to-test traceability](docs/TRACEABILITY.md) · [Security checklist](docs/SECURITY_CHECKLIST.md). This README is the developer guide.

The course-work version of June 2026 is tagged `coursework-baseline`; everything after that tag
is bachelor's-thesis work (`git log coursework-baseline..HEAD`).

---

## 1. Local setup (Windows, Command Prompt)

Requirements: Git and **Python 3.12 or newer** (`python --version`).
Type each command on its own line.

### First time only

```bat
git clone https://github.com/javidhuseynov/chapify-coursework.git
cd chapify-coursework
python -m venv venv
venv\Scripts\activate.bat
pip install -r requirements.txt
copy .env.example .env
notepad .env
python manage.py migrate
python manage.py createsuperuser
```

In `.env`, replace each `<placeholder>` with a random value from
`python -c "import secrets; print(secrets.token_urlsafe(50))"` (keep the `sk_test_` and `whsec_`
prefixes). `.env` is never committed. The gateway reads the same file, so both sides agree on the
API key and webhook secret. The account created with `createsuperuser` becomes a Chapify administrator.

### Every session: start everything

```bat
cd chapify-coursework
start_demo.bat
```

`start_demo.bat` applies migrations for both applications and opens a window for each server:
Chapify on http://127.0.0.1:8000/ and Chapify Pay on http://127.0.0.1:8001/, and a third window
for the **printer hub** (`python manage.py run_printer_hub`). The hub simulates the devices next to
all printers: it pairs every printer automatically (no keys to copy) and runs a print station for
each. **Every printer is off until an administrator switches it on** on the Printers page (*Turn
on*, or *Switch all on*). A waiting scan is scanned by the hub after a few seconds, as if the
customer had put the paper on the glass.

A separate print station (for example a printer on another computer) is still possible: on
**Printers** press *Use a separate print station* (or *Connect a print station*) to get a key, then
in a new Command Prompt window:

```bat
cd chapify-coursework
venv\Scripts\activate.bat
python -m print_station --key <the key shown in Chapify>
```

The hub leaves that printer to its station; *Disconnect (back to the hub)* returns it.

The same by hand, one window each (activate the venv in every window):

```bat
python manage.py runserver
cd gateway_service && python manage.py runserver 127.0.0.1:8001
python -m print_station --server http://127.0.0.1:8000
```


(PowerShell users: activate with `.\venv\Scripts\Activate.ps1` and copy with `Copy-Item`.)

### After pulling new changes

```bat
git status
git pull --ff-only
pip install -r requirements.txt
python manage.py migrate
python manage.py test
```

`git status` must show no local changes before pulling. Do **not** run `makemigrations` during
normal setup: migrations are part of the repository.

### Optional: PostgreSQL instead of SQLite

SQLite needs no installation and is the default. To use PostgreSQL (for example on a server):
install PostgreSQL, create a database and a user, then

```bat
pip install -r requirements-postgres.txt
notepad .env
python manage.py migrate
```

and in `.env` set `CHAPIFY_DATABASE_URL=postgresql://chapify:<your-db-password>@localhost:5432/chapify`.
Remove the line (or leave it empty) to return to SQLite. CI runs the whole test suite on both.

### Organisation confirmation emails

Joining an organisation needs a link sent by email. Without SMTP settings the email is printed
in the Chapify server window: copy the link from there into the browser. For real emails set
`CHAPIFY_EMAIL_HOST` and the other `CHAPIFY_EMAIL_*` values in `.env`.

---

## 2. Demonstration walkthrough

Optional: fill the database first with `python manage.py seed_demo --password <choose-a-password>`
(7 organisations, 16 printers in Lithuania, Latvia and Estonia, demo accounts `demo_admin`,
`demo_student` (Vilnius University member), `demo_student2` (regular customer), `demo_worker`
(company employee) and requests in every state).

1. Start everything with `start_demo.bat`. Log in as `demo_admin`, open **Printers** and press
   *Turn on* next to *Library Printer 1* (or *Switch all on*). It becomes *Available*.
2. Log in as `demo_student` (a Vilnius University member, so Library Printer 1 is in the list) and
   choose **Print a document**. Choose *Library Printer 1* in the settings.
3. Choose a PDF (max 5 MB, not password-protected). The browser shows it before anything is
   uploaded. After uploading, the page count is read from the file; choose all pages or a selection
   such as `1-3, 5` (the document is shown next to the settings), copies, color, paper size and
   sides; the price estimate updates as you choose.
4. On the payment page press **Pay**. The browser goes to the Chapify Pay checkout (port 8001).
5. Pay with test card `4242 4242 4242 4242` (any name, future date, 3 digits), or with
   `4000 0000 0000 9995` to see a declined payment and the retry path.
6. Back in Chapify, the request is *Payment confirmed* and the print job *Queued*.
7. The print station takes the job within a few seconds: its window shows the progress, paper and
   toner. Tick *Jam the next job* to demonstrate a failure, then *Clear jam* and **Print again**.
8. The user's request becomes *Completed* (or *Failed*); the uploaded file has been deleted.
9. **Audit log** in Chapify shows every step; the gateway's dashboard
   (http://127.0.0.1:8001/dashboard/) shows the payment and the webhook delivery.

Scanning a paper document (the printer needs a connected print station):

1. As the user, choose **Scan a paper document** and the printer, then **Start scanning**. The page
   waits for the scan.
2. In the print station window, the scan appears under **Scanner**. Select it, press **Scan
   document…** and choose any PDF: it stands for the paper on the scanner glass.
3. The user's page moves on to the scan settings: **Digital copy (PDF)**, **Printed copies**, or
   both, and which pages. The price is 0.05 EUR per scanned page plus normal printing.
4. Pay as above. The Chapify Pay page lists the scan fee and the print fee separately.
5. A digital copy can be downloaded at once (only the selected pages) for 24 hours; printed copies
   come out of the printer that scanned the document.

## 3. Request lifecycle

| From | To | Trigger |
|---|---|---|
| AWAITING_PAYMENT | PAYMENT_CONFIRMED | gateway reports the payment as paid |
| AWAITING_PAYMENT | PAYMENT_REJECTED | gateway reports the card as declined |
| PAYMENT_REJECTED | AWAITING_PAYMENT | user pays again |
| AWAITING_PAYMENT / PAYMENT_REJECTED | CANCELLED | user cancels, or not paid within the retention period |
| PAYMENT_CONFIRMED | COMPLETED | print job completed |
| PAYMENT_CONFIRMED | FAILED | print job failed |
| FAILED | PAYMENT_CONFIRMED | administrator retries the job |

Any other change is refused (`printing/services.py`, `ALLOWED_TRANSITIONS`).

A request for a **digital copy only** (scans) has no print job: `PAYMENT_CONFIRMED -> COMPLETED` happens
as soon as the payment is confirmed.

Print jobs: `QUEUED -> IN_PROGRESS -> COMPLETED | FAILED` (an administrator can re-queue a failed job).
The uploaded file is deleted when the request is `COMPLETED` or `CANCELLED`; a `FAILED` request, and a
request with a digital copy, keep it for the retention period (retry, download).

Scan requests: `WAITING -> SCANNED` (the print station uploaded the pages), or `CANCELLED` by the user, or
`EXPIRED` after `CHAPIFY_SCAN_WAIT_MINUTES` (default 30). A scanned document then follows the normal
request lifecycle above.

Price (thesis §4.5): `selected pages x copies x 0.10 EUR x color (1.0/2.0) x paper (A4 1.0 / A3 1.8) x duplex (1.0/0.9)`,
plus, for scans, `scanned pages x 0.05 EUR`; calculated with exact decimals and rounded half-up to
cents (`printing/pricing.py`). The page count always comes from the PDF; the user only chooses which
of its pages to print (`printing/page_ranges.py`).

## 4. Payment security design

Details and a sequence diagram: [gateway_service/README.md](gateway_service/README.md).

1. **Pay** creates a `PaymentTransaction` (`INITIATED`, unique UUID `reference`). Chapify then
   creates a **checkout session** at the gateway, server to server, authenticated with its secret
   API key, with the amount and currency taken from the database. The browser never carries the
   amount, so it cannot change it.
2. The payer enters a card on the **gateway's** page. Chapify never sees card data.
3. The gateway reports the result in a **signed webhook** to `/payments/webhook/`:
   header `Chapify-Pay-Signature: t=<time>,v1=<HMAC-SHA256(webhook secret, "<time>.<body>")>`.
   Chapify accepts it only if the signature is valid and at most 5 minutes old (replay protection).
4. When the payer returns, Chapify **asks the gateway's API** for the session result, so the
   payment is recorded even if the webhook is late. The return URL itself proves nothing.
5. A result is applied only if the reference exists and is still `INITIATED` and amount and
   currency match. Status changes are atomic conditional updates; a repeated webhook is a
   duplicate; a database constraint allows at most one confirmed payment per request.
6. Refused notifications are written to the audit log (`PAYMENT_NOTIFICATION_REFUSED`).

No endpoint lets a user confirm a payment. With `CHAPIFY_PAYMENT_GATEWAY=stripe` the same flow
uses Stripe Checkout in **test mode**: `CHAPIFY_STRIPE_SECRET_KEY` must be a `sk_test_` key (live
keys are refused at start-up and live-mode events are rejected) and `CHAPIFY_STRIPE_WEBHOOK_SECRET`
is the signing secret, for example from `stripe listen --forward-to 127.0.0.1:8000/payments/webhook/`.
The Stripe adapter is covered by tests with Stripe's documented formats; it has not yet been run
against a live Stripe test account.

Other protections: login lockout after 5 failed attempts per username + IP for 15 minutes (web
and API), sessions expire after 8 hours or at browser close, Chapify refuses to start with
`DEBUG` off and the development secrets, and `CHAPIFY_HTTPS=True` enables HTTPS-only cookies,
redirect and HSTS. CI checks that configuration with `check --deploy`. Every response carries a
strict Content-Security-Policy and Permissions-Policy; registration has bot protection (honeypot,
minimum fill time, per-IP limit); requests over 6 MB are refused before being read; CI scans
dependencies with `pip-audit` and Dependabot proposes updates weekly. Details and the matching
tests: [docs/TRACEABILITY.md](docs/TRACEABILITY.md).

## 5. Roles and administration

- **Regular customer**: own requests only (other users' requests return HTTP 404); uses public
  printers.
- **Organisational customer**: as above, and also the printers of their organisation. Membership
  requires opening a signed link emailed to an address at one of the organisation's domains
  (valid 72 hours, only for the same account and address); a user can leave, an administrator
  can remove a member, and deactivating the organisation stops access to its printers.
- **Administrator**: `Profile.role = ADMIN`. Accounts created with `createsuperuser` get this role
  automatically; others are promoted on the **Users** page. Used for the admin pages and the
  `/api/admin/*` endpoints. (The Django admin site itself also needs Django's *staff status*.)

After login the role decides the start page and menu: students land on **Home**, administrators
on **Overview**. Hiding links is convenience only; every admin view checks the role on the server.

Administrator pages (side menu):

| Page | Purpose |
|---|---|
| Overview | Counters, print queue, *Print again* for failed jobs, printers, recent activity |
| Request details | Click a request number: where the request stands and why (e.g. waiting for a printer that is off, failure reason, declined payment), payments, print job, scan and every recorded event; *Print again* |
| Requests | All requests from all users, searchable and filterable |
| Printers | Add printers with country, city and owner (public or an organisation), filter by country and owner; connect a print station (key shown once), see its connection, paper and toner; set Available / Offline / Error for printers without a station |
| Users | Search accounts, filter by organisation, block/unblock, make administrator/customer, remove from organisation (not your own account) |
| Organisations | Add universities and companies with their email domains, edit domains, activate/deactivate; members and printers per organisation |
| Payments | All payment attempts with status, payment reference and gateway transaction |
| Audit log | Every recorded event, filterable by type |
| Reports | Totals by status, printed pages and confirmed revenue |

A **blocked** account cannot log in, its open sessions end and its API tokens are revoked.
A **failed** print job keeps its file so it can be retried; after the retention period the file
is removed by `cleanup_documents`.

Audit log events include logins, failed logins (username and IP address, never the password),
logouts, registrations, account and printer changes, payments and every print job status change.

## 6. REST API

Interactive documentation (Swagger UI): **http://127.0.0.1:8000/api/docs/** (log in first; also linked
as *API documentation* in the administrator menu). The machine-readable OpenAPI 3 description is at
`/api/schema/` (`?format=json` for JSON). CI checks that the schema is valid and that every endpoint is
described.

Authentication: session (browser), or an API token: `Authorization: Token <token>` (`Bearer` also
accepted). Tokens **expire** after `CHAPIFY_API_TOKEN_TTL_HOURS` (default 7 days), are stored only as a
SHA-256 hash, and are revoked when the user logs the app out, changes their password, or is blocked.
Users see and revoke their signed-in apps on the **Account** page.

| Method | Endpoint | Purpose |
|---|---|---|
| POST | `/api/auth/token/` | Log in: `username`, `password`, optional `name` (e.g. `Chapify mobile`). Returns the token once, with `expires_at` |
| POST | `/api/auth/token/revoke/` | Log out: revoke the token used for this request |
| GET | `/api/auth/tokens/` | List own active tokens |
| DELETE | `/api/auth/tokens/<id>/` | Revoke one own token |
| GET | `/api/my/requests/` | Own print requests (`?status=`, `?q=`) |
| GET | `/api/my/requests/<id>/` | One own request |
| GET | `/api/my/payments/` | Own payment attempts |
| GET | `/api/my/print-jobs/` | Own print jobs |
| POST | `/api/requests/create/` | Create a request (multipart: `file` (PDF) or `document` (id of an own scanned document), `copies`, `color_mode` BW/COLOR, `paper_format` A4/A3, `duplex_mode` ONE_SIDED/DOUBLE_SIDED, optional `page_range` such as `1-3,5`, optional `output` PRINT/DIGITAL/PRINT_AND_DIGITAL (the last two for scans only)). Pages are counted from the PDF. |
| POST | `/api/requests/<id>/payment/` | Start a payment; returns `checkout_url` for the payer |
| POST | `/api/requests/<id>/cancel/` | Cancel an unpaid request |
| GET | `/api/requests/<id>/digital-copy/` | Download the paid digital copy (PDF of the selected pages) |
| GET | `/api/scanners/` | Printers that can scan |
| POST | `/api/scans/create/` | Ask to scan at a printer: `printer` (id) |
| GET | `/api/my/scans/` | Own scan requests; a `SCANNED` one carries its `document` |
| POST | `/api/scans/<id>/cancel/` | Cancel a waiting scan |
| POST | `/payments/webhook/` | Gateway webhook (no login; verified by the `Chapify-Pay-Signature` or `Stripe-Signature` header) |
| GET | `/api/admin/summary/`, `requests/`, `transactions/`, `print-jobs/`, `printers/`, `audit-logs/` | Administrator only |
| POST/GET | `/api/printer/heartbeat/`, `jobs/next/`, `jobs/<id>/document/`, `jobs/<id>/complete/`, `jobs/<id>/fail/`, `scans/`, `scans/<id>/upload/` | Print stations only (`Authorization: Printer <key>`), see [print_station/README.md](print_station/README.md) |

Command Prompt examples (`curl` is built into Windows; placeholders in `<...>`):

```bat
curl -X POST http://127.0.0.1:8000/api/auth/token/ -d "username=<user>" -d "password=<password>"
curl -H "Authorization: Token <token>" -F "file=@report.pdf" -F "copies=2" -F "color_mode=BW" -F "paper_format=A4" -F "duplex_mode=ONE_SIDED" http://127.0.0.1:8000/api/requests/create/
curl -H "Authorization: Token <token>" -X POST http://127.0.0.1:8000/api/requests/<id>/payment/
```

Open the returned `checkout_url` in a browser and pay with a test card (for example `4242 4242 4242 4242`). A mobile app would open the same page in the system browser.

## 7. Management commands

| Command | Purpose |
|---|---|
| `python manage.py run_printer_hub [--seconds-per-page 0.5] [--scan-after 5]` | Printer hub: simulates the devices of all printers that have no separate print station (started by `start_demo.bat`) |
| `python manage.py printer_station_key "<printer name>" [--key-only]` | Generate a print station key (same as *Connect a print station* on the Printers page); `--key-only` prints just the key |
| `python manage.py cleanup_documents [--hours 24] [--dry-run]` | Retention policy: expire unpaid requests and scans nobody did, delete abandoned uploads, old files of failed jobs and old digital copies |
| `python manage.py seed_demo [--password <pw>]` | Demonstration data: demo accounts, printers, requests in every state |

## 8. Tests

```bat
python manage.py test
```

The gateway has its own tests: `cd gateway_service` then `python manage.py test`.

Load testing (many simultaneous users across all three applications, with Locust): see
[docs/LOAD_TESTING.md](docs/LOAD_TESTING.md).

GitHub Actions runs on every push to `main` and every pull request, on Windows and Linux with
Python 3.12 and 3.13 (`.github/workflows/tests.yml`): `check`, `makemigrations --check`, the
Chapify and print station tests, OpenAPI schema validation, the gateway's tests, `pip-audit` and
`check --deploy`. A second workflow (`screenshots.yml`) starts all three applications, pays with
test cards in a real browser, connects a print station through the admin pages, runs its window
on a virtual display, fails on any Content-Security-Policy violation, and publishes screenshots to
the `ci-screenshots` branch.

Test modules: `printing/tests/` (pricing and webhook signatures, workflow rules, payments through
a fake gateway, Stripe adapter, API tokens and OpenAPI, print queue and retention, print stations
including the real station program against a live test server, page selection, document preview,
scanning and digital copies, access control, security headers), `print_station/tests/` (simulated
printer and scanner), `gateway_service/checkout/tests/` (gateway API, line items, card page,
webhook signing and retries).

## 9. Project structure

```
chapify/              settings (env-driven), root URLs, .env loader
printing/             Chapify application
  models.py           data model
  pricing.py          price formula (Decimal), scan fee
  page_ranges.py      page selection ("1-3,5"): parse, check, normalise
  sample_pdf.py       PDFs with visible page numbers (demo data, tests)
  services.py         workflow rules: status transitions, payments, print jobs, scans, digital copies, retention
  payment_gateways.py gateway clients (Chapify Pay, Stripe test mode), webhook signature check
  payments.py         payment flow: checkout, return, webhook
  stations.py         print stations: keys, heartbeats, job hand-out, watchdog
  printer_api.py      printer API for print stations
  api_tokens.py       expiring, revocable API tokens; api_auth.py: token endpoints
  api_docs.py         OpenAPI schema and Swagger UI
  permissions.py      administrator rule (RBAC)
  views.py            web pages and REST API
  management/         cleanup_documents, seed_demo, printer_station_key, run_printer_hub
  printer_hub.py      the printer hub (pairs printers, runs a print station per printer)
  request_details.py  explanation of a request's state for the administrator
  tests/              automated tests
gateway_service/      Chapify Pay: separate Django project (test payment gateway, port 8001)
print_station/        print station program (one per printer)
start_demo.bat        starts Chapify and the gateway (and a print station if a key is set)
private_media/        uploaded documents (git-ignored, never served over HTTP)
```
