import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

from .pricing import calculate_request_price


# Chapify serves the Baltic states (all use the euro).
COUNTRY_LITHUANIA = "LT"
COUNTRY_LATVIA = "LV"
COUNTRY_ESTONIA = "EE"
COUNTRY_CHOICES = [
    (COUNTRY_LITHUANIA, "Lithuania"),
    (COUNTRY_LATVIA, "Latvia"),
    (COUNTRY_ESTONIA, "Estonia"),
]


class Organization(models.Model):
    """A university, company or other organisation with its own printers.

    Users become members by confirming an email address at one of the
    organisation's domains (see OrganizationDomain). Members can use the
    organisation's printers in addition to all public printers.
    """

    KIND_UNIVERSITY = "UNIVERSITY"
    KIND_COMPANY = "COMPANY"
    KIND_OTHER = "OTHER"

    KIND_CHOICES = [
        (KIND_UNIVERSITY, "University or school"),
        (KIND_COMPANY, "Company"),
        (KIND_OTHER, "Other organisation"),
    ]

    name = models.CharField(max_length=150, unique=True)
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default=KIND_UNIVERSITY)
    country = models.CharField(max_length=2, choices=COUNTRY_CHOICES, default=COUNTRY_LITHUANIA)
    city = models.CharField(max_length=100, blank=True, default="")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["name"]

    @property
    def domain_list(self):
        return [item.domain for item in self.domains.all()]

    def __str__(self):
        return self.name


class OrganizationDomain(models.Model):
    """An email domain whose owners may join the organisation, e.g. stud.vu.lt.

    Subdomains match too: a rule for vu.lt also covers mif.vu.lt.
    """

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="domains")
    domain = models.CharField(max_length=253, unique=True)

    class Meta:
        ordering = ["domain"]

    def __str__(self):
        return self.domain


class Profile(models.Model):
    ROLE_USER = "USER"
    ROLE_ADMIN = "ADMIN"

    ROLE_CHOICES = [
        (ROLE_USER, "User"),
        (ROLE_ADMIN, "Administrator"),
    ]

    STATUS_ACTIVE = "ACTIVE"
    STATUS_BLOCKED = "BLOCKED"
    STATUS_DELETED = "DELETED"

    STATUS_CHOICES = [
        (STATUS_ACTIVE, "Active"),
        (STATUS_BLOCKED, "Blocked"),
        (STATUS_DELETED, "Deleted"),
    ]

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default=ROLE_USER)
    account_status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_ACTIVE)
    # Set only after the user confirmed an email address at one of the
    # organisation's domains; without it the user is a regular customer.
    organization = models.ForeignKey(
        Organization, on_delete=models.SET_NULL, null=True, blank=True, related_name="members"
    )
    organization_joined_at = models.DateTimeField(null=True, blank=True)
    # Set when the user first entered a login code sent to their email, which
    # proves that the address is theirs. Reset when the address changes.
    # Digital copies are emailed only to a verified address.
    email_verified_at = models.DateTimeField(null=True, blank=True)
    email_verified_address = models.EmailField(blank=True, default="")

    def email_is_verified(self):
        email = (self.user.email or "").strip().lower()
        return bool(email) and self.email_verified_at is not None and self.email_verified_address.lower() == email

    @property
    def is_admin(self):
        return self.role == self.ROLE_ADMIN
    
    def __str__(self):
        return f"{self.user.username} ({self.role})"


class Document(models.Model):
    STATUS_PENDING = "PENDING"
    STATUS_VALID = "VALID"
    STATUS_INVALID = "INVALID"

    VALIDATION_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_VALID, "Valid"),
        (STATUS_INVALID, "Invalid"),
    ]

    SOURCE_UPLOAD = "UPLOAD"
    SOURCE_SCAN = "SCAN"

    SOURCE_CHOICES = [
        (SOURCE_UPLOAD, "Uploaded PDF"),
        (SOURCE_SCAN, "Scanned paper document"),
    ]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    file = models.FileField(upload_to="documents/")
    # Uploaded by the user, or scanned at a printer (see ScanRequest).
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES, default=SOURCE_UPLOAD)
    file_name = models.CharField(max_length=255)
    file_type = models.CharField(max_length=20)
    file_size = models.PositiveIntegerField()
    # Counted from the PDF at upload time; empty for documents uploaded before
    # page counting existed (those cannot be used for new requests).
    page_count = models.PositiveIntegerField(null=True, blank=True)
    upload_time = models.DateTimeField(default=timezone.now)
    validation_status = models.CharField(
        max_length=10,
        choices=VALIDATION_CHOICES,
        default=STATUS_PENDING
    )
    temporary_storage_path = models.CharField(max_length=500, blank=True)

    @property
    def is_scan(self):
        return self.source == self.SOURCE_SCAN

    def has_file(self):
        return bool(self.file) and self.file.storage.exists(self.file.name)

    def delete_file_from_storage(self):
        if self.file and self.file.storage.exists(self.file.name):
            self.file.delete(save=False)
            self.temporary_storage_path = ""
            self.save(update_fields=["temporary_storage_path"])
            return True

        return False

    def __str__(self):
        return self.file_name


class PrintSettings(models.Model):
    COLOR_BW = "BW"
    COLOR_COLOR = "COLOR"

    COLOR_CHOICES = [
        (COLOR_BW, "Black and white"),
        (COLOR_COLOR, "Color"),
    ]

    PAPER_A4 = "A4"
    PAPER_A3 = "A3"

    PAPER_CHOICES = [
        (PAPER_A4, "A4"),
        (PAPER_A3, "A3"),
    ]

    DUPLEX_ONE_SIDED = "ONE_SIDED"
    DUPLEX_DOUBLE_SIDED = "DOUBLE_SIDED"

    DUPLEX_CHOICES = [
        (DUPLEX_ONE_SIDED, "One-sided"),
        (DUPLEX_DOUBLE_SIDED, "Double-sided"),
    ]

    copies = models.PositiveIntegerField(default=1)
    color_mode = models.CharField(max_length=10, choices=COLOR_CHOICES, default=COLOR_BW)
    paper_format = models.CharField(max_length=5, choices=PAPER_CHOICES, default=PAPER_A4)
    duplex_mode = models.CharField(max_length=20, choices=DUPLEX_CHOICES, default=DUPLEX_ONE_SIDED)
    # Pages to print, normalised by printing.page_ranges ("1-3,5"); empty = all pages.
    page_range = models.CharField(max_length=200, blank=True, default="")

    def __str__(self):
        pages = f", pages {self.page_range}" if self.page_range else ""
        return f"{self.copies} copies, {self.color_mode}, {self.paper_format}, {self.duplex_mode}{pages}"


class PrintRequest(models.Model):
    STATUS_CREATED = "CREATED"
    STATUS_DOCUMENT_UPLOADED = "DOCUMENT_UPLOADED"
    STATUS_DOCUMENT_VALIDATED = "DOCUMENT_VALIDATED"
    STATUS_PRICE_CALCULATED = "PRICE_CALCULATED"
    STATUS_AWAITING_PAYMENT = "AWAITING_PAYMENT"
    STATUS_PAYMENT_CONFIRMED = "PAYMENT_CONFIRMED"
    STATUS_PAYMENT_REJECTED = "PAYMENT_REJECTED"
    STATUS_CANCELLED = "CANCELLED"
    STATUS_COMPLETED = "COMPLETED"
    STATUS_FAILED = "FAILED"

    STATUS_CHOICES = [
        (STATUS_CREATED, "Created"),
        (STATUS_DOCUMENT_UPLOADED, "Document uploaded"),
        (STATUS_DOCUMENT_VALIDATED, "Document validated"),
        (STATUS_PRICE_CALCULATED, "Price calculated"),
        (STATUS_AWAITING_PAYMENT, "Awaiting payment"),
        (STATUS_PAYMENT_CONFIRMED, "Payment confirmed"),
        (STATUS_PAYMENT_REJECTED, "Payment rejected"),
        (STATUS_CANCELLED, "Cancelled"),
        (STATUS_COMPLETED, "Completed"),
        (STATUS_FAILED, "Failed"),
    ]

    # What the user gets. A digital copy is only offered for scanned documents
    # (an uploaded PDF already is one).
    OUTPUT_PRINT = "PRINT"
    OUTPUT_DIGITAL = "DIGITAL"
    OUTPUT_PRINT_AND_DIGITAL = "PRINT_AND_DIGITAL"

    OUTPUT_CHOICES = [
        (OUTPUT_PRINT, "Printed copies"),
        (OUTPUT_DIGITAL, "Digital copy (PDF)"),
        (OUTPUT_PRINT_AND_DIGITAL, "Printed copies and a digital copy"),
    ]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    document = models.ForeignKey(Document, on_delete=models.CASCADE)
    settings = models.ForeignKey(PrintSettings, on_delete=models.CASCADE)
    # The printer the user chose for printed copies. Empty (requests made
    # before printer choice existed, or API requests without one): any
    # printer the user may use.
    printer = models.ForeignKey(
        "Printer", on_delete=models.SET_NULL, null=True, blank=True, related_name="print_requests"
    )
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default=STATUS_CREATED)
    output = models.CharField(max_length=20, choices=OUTPUT_CHOICES, default=OUTPUT_PRINT)
    # Number of SELECTED pages (settings.page_range), counted by the server.
    # The whole document has document.page_count pages.
    document_pages = models.PositiveIntegerField(default=1)
    # Part of total_price paid for scanning (0 for uploaded documents).
    scan_fee = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    total_price = models.DecimalField(max_digits=8, decimal_places=2, default=0.00)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    # Set on a request that prints the pages a failed (e.g. jammed) request
    # did not print.
    remainder_of = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="remainders"
    )

    # Requests in these states can still be edited, paid or cancelled.
    OPEN_STATUSES = (STATUS_AWAITING_PAYMENT, STATUS_PAYMENT_REJECTED)
    # Final states: the uploaded file is deleted when one of them is reached.
    TERMINAL_STATUSES = (STATUS_CANCELLED, STATUS_COMPLETED, STATUS_FAILED)

    # Paid requests whose digital copy may be downloaded (while the file is kept).
    DIGITAL_COPY_STATUSES = (STATUS_PAYMENT_CONFIRMED, STATUS_COMPLETED, STATUS_FAILED)

    @property
    def is_open(self):
        return self.status in self.OPEN_STATUSES

    @property
    def prints_copies(self):
        return self.output in (self.OUTPUT_PRINT, self.OUTPUT_PRINT_AND_DIGITAL)

    @property
    def has_digital_copy(self):
        return self.output in (self.OUTPUT_DIGITAL, self.OUTPUT_PRINT_AND_DIGITAL)

    @property
    def print_fee(self):
        return self.total_price - self.scan_fee

    @property
    def digital_copy_available(self):
        return (
            self.has_digital_copy
            and self.status in self.DIGITAL_COPY_STATUSES
            and self.document.has_file()
        )

    def calculate_price(self):
        """Set scan_fee and total_price from the settings and the document."""
        scanned_pages = self.document.page_count if self.document.is_scan else 0
        self.scan_fee, _, self.total_price = calculate_request_price(
            selected_pages=self.document_pages,
            copies=self.settings.copies,
            color_mode=self.settings.color_mode,
            paper_format=self.settings.paper_format,
            duplex_mode=self.settings.duplex_mode,
            scanned_pages=scanned_pages or 0,
            print_copies=self.prints_copies,
        )
        return self.total_price

    def latest_payment(self):
        return self.payments.order_by("-payment_date", "-id").first()

    def __str__(self):
        return f"Request #{self.id} - {self.user.username} - {self.status}"


class PaymentTransaction(models.Model):
    STATUS_INITIATED = "INITIATED"
    STATUS_CONFIRMED = "CONFIRMED"
    STATUS_REJECTED = "REJECTED"
    STATUS_CANCELLED = "CANCELLED"

    STATUS_CHOICES = [
        (STATUS_INITIATED, "Initiated"),
        (STATUS_CONFIRMED, "Confirmed"),
        (STATUS_REJECTED, "Rejected"),
        (STATUS_CANCELLED, "Cancelled"),
    ]

    # A request may have several payment attempts (e.g. a declined card followed
    # by a successful retry), but at most one CONFIRMED payment (constraint below).
    print_request = models.ForeignKey(
        PrintRequest,
        on_delete=models.CASCADE,
        related_name="payments",
    )
    # Chapify's own identifier of this attempt, sent to the gateway.
    reference = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    amount = models.DecimalField(max_digits=8, decimal_places=2)
    currency = models.CharField(max_length=3, default="EUR")
    payment_status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_INITIATED)
    payment_date = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    # Transaction identifier returned by the gateway (never card data).
    gateway_reference = models.CharField(max_length=100, blank=True)
    # Checkout session at the gateway (see printing/payment_gateways.py).
    gateway = models.CharField(max_length=20, blank=True, default="")
    gateway_session_id = models.CharField(max_length=255, blank=True, default="", db_index=True)
    checkout_url = models.URLField(max_length=1000, blank=True, default="")
    session_expires_at = models.DateTimeField(null=True, blank=True)

    # What happened to the money after the payment was confirmed
    # (printing/settlement.py). With a hold, the gateway only reserves the
    # amount; Chapify takes the cost of what was actually delivered when the
    # job ends and releases the rest.
    SETTLEMENT_NONE = ""
    SETTLEMENT_HELD = "HELD"
    SETTLEMENT_CAPTURED = "CAPTURED"
    SETTLEMENT_RELEASED = "RELEASED"

    SETTLEMENT_CHOICES = [
        (SETTLEMENT_NONE, "Not confirmed"),
        (SETTLEMENT_HELD, "Amount reserved (hold)"),
        (SETTLEMENT_CAPTURED, "Charged"),
        (SETTLEMENT_RELEASED, "Released, nothing charged"),
    ]

    settlement = models.CharField(max_length=10, choices=SETTLEMENT_CHOICES, blank=True, default=SETTLEMENT_NONE)
    # Amount Chapify decided to take from the hold; set once, when the job ends.
    amount_to_capture = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    captured_amount = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    settled_at = models.DateTimeField(null=True, blank=True)

    @property
    def released_amount(self):
        if self.settlement == self.SETTLEMENT_RELEASED:
            return self.amount
        if self.settlement == self.SETTLEMENT_CAPTURED and self.captured_amount is not None:
            return self.amount - self.captured_amount
        return None

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["print_request"],
                condition=models.Q(payment_status="CONFIRMED"),
                name="unique_confirmed_payment_per_request",
            ),
        ]

    def __str__(self):
        return f"Payment for request #{self.print_request.id}: {self.payment_status}"


class Printer(models.Model):
    STATUS_AVAILABLE = "AVAILABLE"
    STATUS_BUSY = "BUSY"
    STATUS_OFFLINE = "OFFLINE"
    STATUS_ERROR = "ERROR"

    STATUS_CHOICES = [
        (STATUS_AVAILABLE, "Available"),
        (STATUS_BUSY, "Busy"),
        (STATUS_OFFLINE, "Offline"),
        (STATUS_ERROR, "Error"),
    ]

    printer_name = models.CharField(max_length=100)
    location = models.CharField(max_length=150)  # venue and address, e.g. "Library, 2nd floor, Muitinės g. 8"
    country = models.CharField(max_length=2, choices=COUNTRY_CHOICES, default=COUNTRY_LITHUANIA)
    city = models.CharField(max_length=100, blank=True, default="")
    # Empty: a public printer (shopping centre, shop) that every customer can use.
    # Set: only members of that organisation can use it.
    organization = models.ForeignKey(
        Organization, on_delete=models.PROTECT, null=True, blank=True, related_name="printers"
    )
    # Switched on and off by an administrator in Chapify. A printer that is off
    # receives no jobs and no scans, whatever its print station reports.
    is_on = models.BooleanField(default=False)
    # The status Chapify uses: what the station reports while the printer is on,
    # OFFLINE while it is off or no station is connected, BUSY while printing.
    printer_status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_OFFLINE)
    # The last status the station itself reported (used when the printer is switched on).
    reported_status = models.CharField(max_length=20, choices=STATUS_CHOICES, blank=True, default="")
    # The station's explanation of its last status, e.g. "Paper jam: remove the jammed paper".
    status_message = models.CharField(max_length=200, blank=True, default="")

    # Print station (separate application, see print_station/). Every printer
    # prints through its station, which receives jobs through the printer API.
    # Only the SHA-256 hash of the key is stored.
    station_key_hash = models.CharField(max_length=64, blank=True, default="", db_index=True)
    station_key_prefix = models.CharField(max_length=12, blank=True, default="")
    station_last_seen_at = models.DateTimeField(null=True, blank=True)
    station_info = models.CharField(max_length=150, blank=True, default="")
    # Consumables as last reported by the print station.
    paper_sheets = models.PositiveIntegerField(null=True, blank=True)
    toner_percent = models.PositiveSmallIntegerField(null=True, blank=True)

    @property
    def has_station(self):
        return bool(self.station_key_hash)

    @property
    def is_public(self):
        return self.organization_id is None

    @property
    def place(self):
        """City and country, e.g. "Kaunas, Lithuania"."""
        country = self.get_country_display()
        return f"{self.city}, {country}" if self.city else country

    def __str__(self):
        return f"{self.printer_name} ({self.location})"


class PrintJob(models.Model):
    STATUS_CREATED = "CREATED"
    STATUS_QUEUED = "QUEUED"
    STATUS_IN_PROGRESS = "IN_PROGRESS"
    STATUS_COMPLETED = "COMPLETED"
    STATUS_FAILED = "FAILED"

    STATUS_CHOICES = [
        (STATUS_CREATED, "Created"),
        (STATUS_QUEUED, "Queued"),
        (STATUS_IN_PROGRESS, "In progress"),
        (STATUS_COMPLETED, "Completed"),
        (STATUS_FAILED, "Failed"),
    ]

    print_request = models.OneToOneField(PrintRequest, on_delete=models.CASCADE)
    printer = models.ForeignKey(Printer, on_delete=models.SET_NULL, null=True, blank=True)
    job_status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_CREATED)
    created_at = models.DateTimeField(default=timezone.now)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.CharField(max_length=255, blank=True, default="")
    # Pages (printed sides) that came out of the printer, as reported by the
    # print station. Equal to the total when the job completes; after a jam
    # only these pages are charged.
    pages_printed = models.PositiveIntegerField(default=0)

    @property
    def total_pages(self):
        return self.print_request.document_pages * self.print_request.settings.copies

    def __str__(self):
        return f"Print job for request #{self.print_request.id}: {self.job_status}"


class ScanRequest(models.Model):
    """A student wants to scan a paper document at a printer.

    The student chooses the printer and puts the paper on its scanner; the
    print station of that printer scans it and uploads the result, which
    becomes a Document (source SCAN). From there the normal workflow
    continues: settings (digital copy and/or printed copies), price, payment.
    """

    STATUS_WAITING = "WAITING"
    STATUS_SCANNED = "SCANNED"
    STATUS_CANCELLED = "CANCELLED"
    STATUS_EXPIRED = "EXPIRED"

    STATUS_CHOICES = [
        (STATUS_WAITING, "Waiting for the scan"),
        (STATUS_SCANNED, "Scanned"),
        (STATUS_CANCELLED, "Cancelled"),
        (STATUS_EXPIRED, "Expired"),
    ]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="scan_requests")
    printer = models.ForeignKey(Printer, on_delete=models.SET_NULL, null=True, related_name="scan_requests")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_WAITING, db_index=True)
    document = models.OneToOneField(
        Document, on_delete=models.SET_NULL, null=True, blank=True, related_name="scan_request"
    )
    created_at = models.DateTimeField(default=timezone.now)
    scanned_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def is_waiting(self):
        return self.status == self.STATUS_WAITING

    def __str__(self):
        return f"Scan #{self.pk} for {self.user.username} at {self.printer}: {self.status}"


class AuditLog(models.Model):
    EVENT_LOGIN_SUCCESS = "LOGIN_SUCCESS"
    EVENT_LOGIN_FAILED = "LOGIN_FAILED"
    EVENT_LOGOUT = "LOGOUT"
    EVENT_ACCOUNT_REGISTERED = "ACCOUNT_REGISTERED"
    EVENT_REGISTRATION_REFUSED = "REGISTRATION_REFUSED"
    EVENT_DOCUMENT_UPLOADED = "DOCUMENT_UPLOADED"
    EVENT_DOCUMENT_VALIDATED = "DOCUMENT_VALIDATED"
    EVENT_DOCUMENT_DELETED = "DOCUMENT_DELETED"
    EVENT_PRINT_REQUEST_CREATED = "PRINT_REQUEST_CREATED"
    EVENT_PRINT_REQUEST_UPDATED = "PRINT_REQUEST_UPDATED"
    EVENT_PRINT_REQUEST_CANCELLED = "PRINT_REQUEST_CANCELLED"
    EVENT_PAYMENT_INITIATED = "PAYMENT_INITIATED"
    EVENT_PAYMENT_CONFIRMED = "PAYMENT_CONFIRMED"
    EVENT_PAYMENT_REJECTED = "PAYMENT_REJECTED"
    EVENT_PAYMENT_NOTIFICATION_REFUSED = "PAYMENT_NOTIFICATION_REFUSED"
    EVENT_PRINT_JOB_CREATED = "PRINT_JOB_CREATED"
    EVENT_PRINT_JOB_STATUS_CHANGED = "PRINT_JOB_STATUS_CHANGED"
    EVENT_USER_MANAGED = "USER_MANAGED"
    EVENT_ADMIN_ACTION = "ADMIN_ACTION"
    EVENT_API_TOKEN_CREATED = "API_TOKEN_CREATED"
    EVENT_API_TOKEN_REVOKED = "API_TOKEN_REVOKED"
    EVENT_PRINT_STATION = "PRINT_STATION"
    EVENT_SCAN_REQUESTED = "SCAN_REQUESTED"
    EVENT_DOCUMENT_SCANNED = "DOCUMENT_SCANNED"
    EVENT_SCAN_CANCELLED = "SCAN_CANCELLED"
    EVENT_DIGITAL_COPY_DOWNLOADED = "DIGITAL_COPY_DOWNLOADED"
    EVENT_ORGANIZATION = "ORGANIZATION"
    EVENT_LOGIN_CODE_SENT = "LOGIN_CODE_SENT"
    EVENT_PAYMENT_SETTLED = "PAYMENT_SETTLED"
    EVENT_DIGITAL_COPY_EMAILED = "DIGITAL_COPY_EMAILED"

    EVENT_CHOICES = [
        (EVENT_LOGIN_SUCCESS, "Login success"),
        (EVENT_LOGIN_FAILED, "Login failed"),
        (EVENT_LOGOUT, "Logout"),
        (EVENT_ACCOUNT_REGISTERED, "Account registered"),
        (EVENT_REGISTRATION_REFUSED, "Registration refused (bot protection)"),
        (EVENT_DOCUMENT_UPLOADED, "Document uploaded"),
        (EVENT_DOCUMENT_VALIDATED, "Document validated"),
        (EVENT_DOCUMENT_DELETED, "Document deleted from storage"),
        (EVENT_PRINT_REQUEST_CREATED, "Print request created"),
        (EVENT_PRINT_REQUEST_UPDATED, "Print request updated"),
        (EVENT_PRINT_REQUEST_CANCELLED, "Print request cancelled"),
        (EVENT_PAYMENT_INITIATED, "Payment initiated"),
        (EVENT_PAYMENT_CONFIRMED, "Payment confirmed"),
        (EVENT_PAYMENT_REJECTED, "Payment rejected"),
        (EVENT_PAYMENT_NOTIFICATION_REFUSED, "Payment notification refused"),
        (EVENT_PRINT_JOB_CREATED, "Print job created"),
        (EVENT_PRINT_JOB_STATUS_CHANGED, "Print job status changed"),
        (EVENT_USER_MANAGED, "User managed"),
        (EVENT_ADMIN_ACTION, "Admin action"),
        (EVENT_API_TOKEN_CREATED, "API token created"),
        (EVENT_API_TOKEN_REVOKED, "API token revoked"),
        (EVENT_PRINT_STATION, "Print station event"),
        (EVENT_SCAN_REQUESTED, "Scan requested"),
        (EVENT_DOCUMENT_SCANNED, "Document scanned"),
        (EVENT_SCAN_CANCELLED, "Scan cancelled or expired"),
        (EVENT_DIGITAL_COPY_DOWNLOADED, "Digital copy downloaded"),
        (EVENT_ORGANIZATION, "Organisation membership or management"),
        (EVENT_LOGIN_CODE_SENT, "Login code sent (two-factor)"),
        (EVENT_PAYMENT_SETTLED, "Payment charged or released"),
        (EVENT_DIGITAL_COPY_EMAILED, "Digital copy emailed"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )
    print_request = models.ForeignKey(
        PrintRequest,
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )
    event_type = models.CharField(max_length=40, choices=EVENT_CHOICES)
    event_timestamp = models.DateTimeField(default=timezone.now)
    description = models.TextField()

    def __str__(self):
        return f"{self.event_type} at {self.event_timestamp}"

class ApiToken(models.Model):
    """A credential for an API client such as the mobile app.

    Unlike Django REST Framework's built-in token, an ApiToken
    - expires (settings.API_TOKEN_TTL_HOURS),
    - can be revoked by the user (log out a device) or by the system
      (password change, blocked account),
    - is never stored in readable form: only its SHA-256 hash is kept, so a
      copy of the database does not reveal usable tokens.
    """

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="api_tokens")
    # Client-chosen label, e.g. "Chapify mobile" or "curl".
    name = models.CharField(max_length=100)
    # First characters of the token, shown so the user can recognise it.
    key_prefix = models.CharField(max_length=12)
    key_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def is_active(self):
        return self.revoked_at is None and self.expires_at > timezone.now()

    def __str__(self):
        return f"{self.name} ({self.key_prefix}...) for {self.user}"


class LoginChallenge(models.Model):
    """A one-time login code sent by email (two-factor authentication).

    After the password is checked, the user must enter the 6-digit code from
    their email. Only an HMAC of the code is stored. A challenge is valid for
    settings.LOGIN_CODE_TTL_MINUTES, allows settings.LOGIN_CODE_MAX_ATTEMPTS
    wrong codes, and can be used once. See printing/two_factor.py.
    """

    PURPOSE_WEB = "WEB"
    PURPOSE_API = "API"
    PURPOSE_CHOICES = [(PURPOSE_WEB, "Web login"), (PURPOSE_API, "API token")]

    # Public identifier of the challenge (sent to API clients; random, unguessable).
    public_id = models.CharField(max_length=64, unique=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="login_challenges")
    purpose = models.CharField(max_length=3, choices=PURPOSE_CHOICES)
    code_hash = models.CharField(max_length=64)
    # The address the code was sent to: entering the code verifies it.
    email = models.EmailField()
    ip_address = models.CharField(max_length=64, blank=True, default="")
    # API token name requested by the client (PURPOSE_API only).
    token_name = models.CharField(max_length=100, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    failed_attempts = models.PositiveSmallIntegerField(default=0)
    used_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.get_purpose_display()} code for {self.user} ({self.created_at:%Y-%m-%d %H:%M})"
