# Chapify administrator guide

For staff who supervise the printing service. Installation and start-up are described in the
README (developer guide); this guide covers daily administration.

## 1. Becoming an administrator

- The account created with `python manage.py createsuperuser` is an administrator.
- An administrator can make other accounts administrators on the **Users** page.
- After logging in, an administrator lands on **Overview** instead of the student home page. The
  side menu has **Operations** (Overview, Requests, Printers) and **Administration** (Users,
  Payments, Audit log, Reports). Staff accounts also see **Database admin** (`/admin/`), the
  low-level Django tool. Student pages such as *Print a document* are not shown to
  administrators.
- Hiding links is only convenience: every administrator page and `/api/admin/*` endpoint checks
  the role on the server and returns *403* to students.

## 2. Overview

| Section | Use |
|---|---|
| Counters | Waiting to print, printed today, failed jobs, paid today, open requests, scans waiting at printers |
| Print queue | Jobs that are queued or printing, and which printer they use |
| Failed jobs | Failure reason and a **Print again** button |
| Printers | Current status of each printer |
| Recent activity | The latest security and workflow events (full list: **Audit log**) |

**Requests** lists every request from every user (search by request number, username or file
name; filter by status). Scanned documents are marked *Scan* with their output (printed copies,
digital copy or both), and a page selection is shown under the page count (for example *p. 1-3, 5*). **Reports** summarises requests, payments and jobs by status, printed
pages and the total confirmed amount.

### Processing the queue

Every printer prints through its **print station** (section 5): the station takes the jobs by
itself, prints them and reports the result. There is nothing to press in Chapify except switching
printers on. A printer that is off, or whose station is not running, is *Offline*, and jobs for it
wait in the queue.

### Details of one request

Click a request number (on **Requests**, or in the queue and failed jobs on **Overview**). The page
starts with **what is happening and why**, for example:

- *Waiting for the customer to pay*: whether a payment was started, declined or abandoned, and when
  the unpaid request will be cancelled by the clean-up;
- *Paid, waiting in the queue for …*: the chosen printer is switched off, its station is not
  connected, it reports a problem, or other jobs are ahead;
- *Printing failed*: the reason reported by the print station, and whether **Print again** is still
  possible (the file may already be deleted);
- *Cancelled*: by the customer or expired.

Below are the customer (and customer type), document and settings, price, the print job with its
times, the scan, every payment attempt and the full list of recorded events for the request.

### Printing a failed job again

Payments are authorisation holds: when a job fails, the customer is charged only for the pages the
print station reported as printed and the rest is released. The customer prints the remaining
pages themselves (**Print the remaining pages** on their request page), so **Print again** is not
offered for such a job. It is still available for a failed job that was charged in full (payments
made before holds existed): the job goes back to the queue and the request to *Payment confirmed*.
This is refused when the file has already been deleted. The request details page shows how many
pages were printed and how much was charged and released.

## 3. Users

- Search by username or email; filter by account status.
- **Block**: the user can no longer log in, any open session ends immediately and all their API
  tokens (signed-in apps) are revoked. Their existing requests stay in the system.
- **Unblock**: access is restored.
- **Make administrator / Make customer**: changes the role.
- **Customer type** shows *Regular customer* or *Member of …*; filter by organisation.
  **Remove from organisation** ends a membership (the user can join again only by confirming
  the email address again).
- You cannot block or change the role of your own account (prevents locking yourself out).
- Every change is written to the audit log.

## 4. Payments

All payment attempts: date, user, request, amount, status (Initiated, Confirmed, Rejected,
Cancelled), Chapify's payment reference and the gateway's transaction id. Filter by status and
search by username, request number, payment reference or gateway transaction id. The total of
confirmed payments in the current selection is shown at the top. No card data exists in Chapify.

The payment provider has its own **merchant dashboard** (Chapify Pay, http://127.0.0.1:8001/dashboard/,
a separate login created with `python manage.py createsuperuser` in the `gateway_service` folder).
It lists checkout sessions, payments (card brand and last four digits only) and webhook deliveries;
a webhook that Chapify did not accept (for example because Chapify was stopped) is retried
automatically, or can be sent again with the action *Send the selected webhooks again*.

## 4a. Organisations

**Organisations** lists universities, companies and other organisations with their email
domains, number of members and printers.

- **Add an organisation**: name, type, country, city and email domains separated by commas
  (`vu.lt, stud.vu.lt`). Subdomains are included: `vu.lt` also covers `mif.vu.lt`. A domain can
  belong to one organisation only.
- Users join by themselves: when they register (or later on their Account page) with an address
  at one of the domains, Chapify emails them a confirmation link. Only after opening it are they
  members. Typing someone else's university address is therefore not enough.
- **Save** next to the domains changes them; existing members stay members.
- **Deactivate**: members can no longer use the organisation's printers and nobody can join;
  **Activate** restores it.
- Reserve printers for the organisation on the **Printers** page.

## 5. Printers and print stations

- **Turn on / Turn off**: only printers that are on are offered to customers and receive jobs and
  scans. Every printer is off at first. **Switch all on / off** applies to the printers in the
  current filter (country, owner). Switching off lets a job that is printing finish; scans waiting
  at the printer are cancelled. A printer that is on but whose station is not connected stays
  *Offline* (start the printer hub).
- **Printer hub**: `start_demo.bat` starts it. It simulates the devices next to all printers,
  pairs them automatically (the *Print station* column shows *Chapify Printer Hub*) and scans
  waiting documents after a few seconds. *Use a separate print station* gives a printer a key for a
  station on another computer; the hub then leaves it alone.
- **Add printer**: name, venue and address, country, city, and **Who can use it**: everyone
  (a public printer, e.g. in a shopping centre or shop) or one organisation's members. A new printer
  is off; the hub pairs it within a few seconds.
- **Used by** column: change whether a printer is public or reserved for an organisation.
- Filter the list by country and by owner.
- Each request goes to the printer the customer chose, and waits there if that printer is busy or
  offline (the customer is going there to collect it). Requests made through the API without a
  printer go to any available printer the customer may use.
- **Used by**: choose *Everyone (public)* or an organisation; the change applies as soon as you
  choose (there is no Save button) and is written to the audit log.
- **Connect a print station**: generates the printer's **station key** and shows it once, with the
  command to start the station. The printer stays *Offline* until the station connects. The key
  works only for the printer API and only for this printer's jobs; Chapify stores only its
  fingerprint (hash). **New station key** replaces it (the old one stops working); **Disconnect**
  removes it and the printer stays offline until a station connects again.
- The **Print station** column shows *Connected, last seen …*, the reported paper and toner, the
  key's first characters and the station version, or *Not responding since …*.
- The status is never set by hand: the station reports it (switched off → *Offline*; jam, no
  paper or no toner → *Error*). A new printer, or one whose station is not running, is *Offline*.
- If a station stops sending heartbeats for 60 seconds, Chapify marks the printer *Offline* and
  fails the job it was printing (reason *Print station stopped responding*); use **Print again**.
- **Scanning**: only printers with a print station can scan (the station runs the scanner). The
  **Print station** column shows *Scanner ready* or how many scans are waiting there. Students
  choose the printer in Chapify; the scan is started at the station (its **Scanner** panel).
  Printed copies of a scan are sent to the printer that scanned it when it is available.
- Only *Available* printers receive jobs; jobs wait in the queue while no printer is available.
  *Busy* is set automatically while a printer is printing.

Command-line alternative: `python manage.py printer_station_key "Library Printer 1"`.
Starting and operating a station: [print_station/README.md](../print_station/README.md).

## 6. Audit log

Recorded events include: registration, login, failed login (username and IP address, never the
password), refused logins after too many attempts, logout, document upload and validation,
request creation, update and cancellation, payment initiation, confirmation and rejection,
refused (forged, expired or mismatching) payment notifications, print job creation and status
changes, scan requests, scanned documents (printer, pages, size), cancelled or expired scans,
digital copy downloads, file deletion, account changes and printer changes.

The latest events are on **Overview**; the full log, filterable by event type and searchable,
is on **Audit log** (and in **Database admin → Audit logs**).

## 7. Routine maintenance

Run the retention policy regularly (for example daily):

```bat
python manage.py cleanup_documents
python manage.py cleanup_documents --dry-run
```

It cancels requests not paid within 24 hours, expires scans that were not done within 30 minutes,
deletes uploads (and scans) that never became a request, deletes files of failed jobs and digital
copies older than 24 hours, and removes API tokens that expired or were revoked more than 30 days
ago. The periods are set by `CHAPIFY_DOCUMENT_RETENTION_HOURS` and `CHAPIFY_SCAN_WAIT_MINUTES` in `.env`.

## 8. Demonstration data

To fill an empty database before a demonstration:

```bat
python manage.py seed_demo --password <choose-a-password>
```

It creates 7 organisations (six Baltic universities and a fictional company), 16 simulated
printers in Lithuania, Latvia and Estonia (public and organisation printers),
`demo_admin`, `demo_student` (member of Vilnius University), `demo_student2` (regular customer),
`demo_worker` (employee of the demo company) and requests in every state (completed, failed,
queued, payment declined, awaiting payment, cancelled).

## 9. Security settings (for a hosted deployment)

In `.env`:

| Setting | Purpose |
|---|---|
| `CHAPIFY_SECRET_KEY`, `CHAPIFY_PAY_API_KEY`, `CHAPIFY_PAY_WEBHOOK_SECRET` | Long random values; with `CHAPIFY_DEBUG=False` Chapify refuses to start with the development defaults |
| `CHAPIFY_API_TOKEN_TTL_HOURS` | Lifetime of API tokens (default 168 = 7 days) |
| `CHAPIFY_PRINT_STATION_TIMEOUT_SECONDS` | Silence after which a print station counts as stopped (default 60) |
| `CHAPIFY_PAYMENT_GATEWAY=stripe` + `CHAPIFY_STRIPE_SECRET_KEY`, `CHAPIFY_STRIPE_WEBHOOK_SECRET` | Use Stripe in test mode instead of Chapify Pay (only `sk_test_` keys are accepted) |
| `CHAPIFY_DEBUG=False` | Never show debug pages on a shared server |
| `CHAPIFY_ALLOWED_HOSTS` | The server's host name |
| `CHAPIFY_HTTPS=True` | HTTPS-only cookies, redirect to HTTPS, HSTS (only behind a working TLS certificate) |
| `CHAPIFY_LOGIN_FAILURE_LIMIT`, `CHAPIFY_LOGIN_LOCKOUT_SECONDS` | Login lockout (default 5 attempts, 15 minutes) |

Check a configuration with `python manage.py check --deploy`.
