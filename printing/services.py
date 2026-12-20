"""Business logic of the Chapify print-and-pay workflow.

Web views, REST API views and management commands all call these functions,
so every rule (allowed status changes, payment checks, file retention, audit
logging) is implemented exactly once.

Concurrency: every status change is a conditional UPDATE ("change the status
only if it is still X"). If two actions race (double click, confirm and
cancel at the same time, a replayed gateway notification), only one of them
can win; the other gets a WorkflowError instead of creating duplicates.
Each function runs inside a database transaction, so a failure part-way
leaves no half-finished state behind.
"""

import os
import uuid
from dataclasses import dataclass
from typing import NoReturn
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .models import (
    AuditLog,
    Document,
    Profile,
    PaymentTransaction,
    Printer,
    PrintJob,
    PrintRequest,
    PrintSettings,
    ScanRequest,
)
from .organizations import can_use_printer, printers_for, usable_printers_q, user_organization
from .page_ranges import PageRangeError, describe_page_range, normalise_page_range
# A remainder PDF (pages left after a jam) is a normal document with the upload page limit.
from .validators import MAX_DOCUMENT_PAGES as MAX_REMAINDER_PAGES


class WorkflowError(Exception):
    """An action is not allowed in the current state. The message is user-facing."""


# Allowed print request status changes (thesis section 4.4, with payment retry).
ALLOWED_TRANSITIONS = {
    PrintRequest.STATUS_AWAITING_PAYMENT: {
        PrintRequest.STATUS_PAYMENT_CONFIRMED,
        PrintRequest.STATUS_PAYMENT_REJECTED,
        PrintRequest.STATUS_CANCELLED,
    },
    PrintRequest.STATUS_PAYMENT_REJECTED: {
        PrintRequest.STATUS_AWAITING_PAYMENT,  # user retries the payment
        PrintRequest.STATUS_CANCELLED,
    },
    PrintRequest.STATUS_PAYMENT_CONFIRMED: {
        PrintRequest.STATUS_COMPLETED,
        PrintRequest.STATUS_FAILED,
    },
    PrintRequest.STATUS_FAILED: {
        PrintRequest.STATUS_PAYMENT_CONFIRMED,  # administrator retries the print job
    },
}


def audit(event_type, description, user=None, print_request=None):
    return AuditLog.objects.create(
        user=user,
        print_request=print_request,
        event_type=event_type,
        description=description,
    )


def transition(print_request, new_status):
    """Atomically move a request to ``new_status`` if the move is allowed."""
    allowed_from = [
        status for status, targets in ALLOWED_TRANSITIONS.items() if new_status in targets
    ]

    updated = PrintRequest.objects.filter(
        pk=print_request.pk,
        status__in=allowed_from,
    ).update(status=new_status, updated_at=timezone.now())

    if not updated:
        print_request.refresh_from_db(fields=["status"])
        raise WorkflowError(
            f"Request #{print_request.pk} cannot change from "
            f"{print_request.get_status_display()} to "
            f"{dict(PrintRequest.STATUS_CHOICES)[new_status]}."
        )

    previous_status = print_request.status
    print_request.refresh_from_db(fields=["status", "updated_at"])
    return previous_status


def _delete_document_file(print_request, user, reason):
    document = print_request.document

    if document.delete_file_from_storage():
        audit(
            AuditLog.EVENT_DOCUMENT_DELETED,
            f"Uploaded document file for request #{print_request.pk} was deleted from storage ({reason}).",
            user=user,
            print_request=print_request,
        )
        return True

    return False


def _cancel_open_payment_attempts(print_request):
    return PaymentTransaction.objects.filter(
        print_request=print_request,
        payment_status=PaymentTransaction.STATUS_INITIATED,
    ).update(payment_status=PaymentTransaction.STATUS_CANCELLED, updated_at=timezone.now())


# ---------------------------------------------------------------------------
# Documents and print requests
# ---------------------------------------------------------------------------

def store_uploaded_document(user, uploaded_file, page_count, channel="web", source=Document.SOURCE_UPLOAD):
    """Save an already validated upload (with its counted pages) and audit it."""
    extension = os.path.splitext(uploaded_file.name)[1].lower().lstrip(".")
    original_name = os.path.basename(uploaded_file.name)

    with transaction.atomic():
        document = Document.objects.create(
            user=user,
            file=uploaded_file,
            file_name=original_name,
            file_type=extension,
            file_size=uploaded_file.size,
            page_count=page_count,
            source=source,
            validation_status=Document.STATUS_VALID,
        )
        # Record the name the storage actually used (it may add a suffix).
        document.temporary_storage_path = document.file.name
        document.save(update_fields=["temporary_storage_path"])

        if source == Document.SOURCE_SCAN:
            label = "Scanned document"
        else:
            label = "API document" if channel == "api" else "Document"
            audit(
                AuditLog.EVENT_DOCUMENT_UPLOADED,
                f"{label} uploaded: {document.file_name} ({document.file_size} bytes).",
                user=user,
            )
        audit(
            AuditLog.EVENT_DOCUMENT_VALIDATED,
            f"{label} passed validation: {document.file_name} is a readable PDF with {page_count} page(s).",
            user=user,
        )

    return document


def ensure_document_can_be_used(document):
    if PrintRequest.objects.filter(document=document).exists():
        raise WorkflowError(
            "This document already belongs to a print request. Upload the file again to create a new request."
        )

    if not document.has_file():
        raise WorkflowError(
            "The uploaded file is no longer available. Please upload the document again."
        )

    if not document.page_count:
        raise WorkflowError(
            "The number of pages of this document is unknown. Please upload the document again."
        )


@dataclass
class PrintOptions:
    """Settings chosen by the user. The page count is NOT one of them: it comes
    from the PDF (Document.page_count); the user only chooses which of those
    pages to print (page_range, empty = all)."""

    copies: int
    color_mode: str
    paper_format: str
    duplex_mode: str
    page_range: str = ""
    output: str = PrintRequest.OUTPUT_PRINT
    # Where the printed copies come out. None: any printer the user may use
    # (for a scan: the printer that scanned it).
    printer: Printer | None = None

    @classmethod
    def from_cleaned_data(cls, data):
        return cls(
            copies=data["copies"],
            color_mode=data["color_mode"],
            paper_format=data["paper_format"],
            duplex_mode=data["duplex_mode"],
            page_range=data.get("page_range") or "",
            output=data.get("output") or PrintRequest.OUTPUT_PRINT,
            printer=data.get("printer"),
        )


def check_options(document, options):
    """Validate the options against the document.

    Returns (normalised page range, number of selected pages).
    """
    if options.output not in dict(PrintRequest.OUTPUT_CHOICES):
        raise WorkflowError("Unknown output. Choose printed copies, a digital copy, or both.")

    if options.output != PrintRequest.OUTPUT_PRINT and not document.is_scan:
        raise WorkflowError(
            "A digital copy is offered only for scanned paper documents; your uploaded PDF already is one."
        )

    try:
        return normalise_page_range(options.page_range, document.page_count)
    except PageRangeError as error:
        raise WorkflowError(str(error)) from None


def sheets_needed(selected_pages, copies, duplex_mode):
    """Sheets of paper a job needs (the print station counts the same way)."""
    if duplex_mode == "DOUBLE_SIDED":
        return -(-selected_pages // 2) * copies
    return selected_pages * copies


def printer_problem(printer, sheets=None):
    """Why ``printer`` cannot print a job right now (user-facing), or None if it can.

    Uses what its print station last reported: a problem such as a paper jam
    (ERROR), no connection (OFFLINE), too little paper for this job, or no
    toner. A printer that is busy with another job is fine: the job waits.
    """
    name = printer.printer_name
    if not printer.is_on:
        return f"{name} is switched off at the moment."
    if printer.printer_status == Printer.STATUS_ERROR or printer.reported_status == Printer.STATUS_ERROR:
        detail = printer.status_message.rstrip(".") if printer.status_message else "a problem"
        return f"{name} reports {detail[:1].lower() + detail[1:]}."
    if printer.printer_status == Printer.STATUS_OFFLINE:
        return f"{name} is offline at the moment."
    if sheets is not None and printer.paper_sheets is not None and printer.paper_sheets < sheets:
        return f"{name} has {printer.paper_sheets} sheet(s) of paper left; this job needs {sheets}."
    if printer.toner_percent is not None and printer.toner_percent <= 0:
        return f"{name} is out of toner."
    return None


def request_printer_problem(print_request):
    """printer_problem() for the printer a request will print on (None if nothing to check)."""
    if not print_request.prints_copies or not print_request.printer_id:
        return None
    printer = Printer.objects.get(pk=print_request.printer_id)
    return printer_problem(
        printer,
        sheets_needed(print_request.document_pages, print_request.settings.copies, print_request.settings.duplex_mode),
    )


def check_printer(user, document, options, selected_pages=None, require_ready=True):
    """The printer for the printed copies, after checking that the user may use it.

    With ``require_ready`` the printer must also be able to print the job now
    (no jam, connected, enough paper and toner).
    """
    if options.output == PrintRequest.OUTPUT_DIGITAL:
        return None  # nothing is printed

    printer = options.printer

    if printer is None and document.is_scan:
        scan = getattr(document, "scan_request", None)
        printer = scan.printer if scan is not None else None

    if printer is not None and not can_use_printer(user, printer):
        raise WorkflowError(
            f"You cannot use {printer.printer_name}: it belongs to an organisation you are not a member of."
        )

    if printer is not None and not printer.is_on:
        raise WorkflowError(f"{printer.printer_name} is switched off at the moment. Choose another printer.")

    if printer is not None and require_ready:
        printer = Printer.objects.get(pk=printer.pk)  # the station's latest report
        sheets = (
            sheets_needed(selected_pages, options.copies, options.duplex_mode) if selected_pages else None
        )
        problem = printer_problem(printer, sheets)
        if problem:
            raise WorkflowError(f"{problem} Choose another printer or try again later.")

    return printer


def describe_request(print_request):
    """One line for audit entries: output, pages, copies and price."""
    settings_ = print_request.settings
    selection = describe_page_range(settings_.page_range, print_request.document.page_count)
    output = dict(PrintRequest.OUTPUT_CHOICES)[print_request.output].lower()
    copies = f", copies: {settings_.copies}" if print_request.prints_copies else ""
    scan = f", scan fee: {print_request.scan_fee} EUR" if print_request.scan_fee else ""
    printer = f" Printer: {print_request.printer.printer_name}." if print_request.printer_id else ""
    return f"Output: {output}. Pages: {selection}{copies}{scan}, total price: {print_request.total_price} EUR.{printer}"


def create_print_request(user, document, options, channel="web", require_ready=True):
    """``require_ready=False``: create the request even if the printer cannot print now
    (it cannot be paid until it can, or until the user chooses another printer)."""
    if document.user_id != user.pk:
        raise WorkflowError("Document not found.")

    with transaction.atomic():
        ensure_document_can_be_used(document)
        page_range, selected_pages = check_options(document, options)
        printer = check_printer(user, document, options, selected_pages, require_ready=require_ready)

        print_settings = PrintSettings.objects.create(
            copies=options.copies,
            color_mode=options.color_mode,
            paper_format=options.paper_format,
            duplex_mode=options.duplex_mode,
            page_range=page_range,
        )
        print_request = PrintRequest(
            user=user,
            document=document,
            settings=print_settings,
            output=options.output,
            document_pages=selected_pages,
            printer=printer,
            status=PrintRequest.STATUS_AWAITING_PAYMENT,
        )
        print_request.calculate_price()
        print_request.save()

        prefix = "API print request" if channel == "api" else "Print request"
        audit(
            AuditLog.EVENT_PRINT_REQUEST_CREATED,
            f"{prefix} #{print_request.pk} created. {describe_request(print_request)}",
            user=user,
            print_request=print_request,
        )

    return print_request


def update_print_request(print_request, options, user):
    with transaction.atomic():
        print_request = PrintRequest.objects.select_related("settings", "document").get(pk=print_request.pk)

        if not print_request.is_open:
            raise WorkflowError("Only requests that have not been paid can be edited.")

        page_range, selected_pages = check_options(print_request.document, options)
        printer = check_printer(user, print_request.document, options, selected_pages)

        print_settings = print_request.settings
        print_settings.copies = options.copies
        print_settings.color_mode = options.color_mode
        print_settings.paper_format = options.paper_format
        print_settings.duplex_mode = options.duplex_mode
        print_settings.page_range = page_range
        print_request.output = options.output
        print_request.document_pages = selected_pages
        print_request.printer = printer

        new_total = print_request.calculate_price()

        # Conditional update: refuse if a payment confirmed the request meanwhile.
        updated = PrintRequest.objects.filter(
            pk=print_request.pk,
            status__in=PrintRequest.OPEN_STATUSES,
        ).update(
            output=print_request.output,
            document_pages=selected_pages,
            printer=printer,
            scan_fee=print_request.scan_fee,
            total_price=new_total,
            updated_at=timezone.now(),
        )

        if not updated:
            raise WorkflowError("Only requests that have not been paid can be edited.")

        print_settings.save()
        # A checkout opened for the old price must not be completed any more.
        _cancel_open_payment_attempts(print_request)

        audit(
            AuditLog.EVENT_PRINT_REQUEST_UPDATED,
            f"User updated print request #{print_request.pk}. {describe_request(print_request)}",
            user=user,
            print_request=print_request,
        )

    print_request.refresh_from_db()
    return print_request


def cancel_print_request(print_request, user, reason="cancelled by the user"):
    with transaction.atomic():
        transition(print_request, PrintRequest.STATUS_CANCELLED)
        _cancel_open_payment_attempts(print_request)

        audit(
            AuditLog.EVENT_PRINT_REQUEST_CANCELLED,
            f"Print request #{print_request.pk} was {reason}.",
            user=user,
            print_request=print_request,
        )
        _delete_document_file(print_request, user, "request cancelled")

    return print_request


# ---------------------------------------------------------------------------
# Payments
# ---------------------------------------------------------------------------

def initiate_payment(print_request, user, require_ready=True):
    """Create (or reuse) the payment attempt that the gateway checkout will use.

    With ``require_ready`` (always, except for seed_demo's history) the chosen
    printer must be able to print the job now: no money is taken for a job
    that would wait at a jammed, offline or empty printer.
    """
    with transaction.atomic():
        print_request = PrintRequest.objects.select_related("document").get(pk=print_request.pk)

        if not print_request.is_open:
            raise WorkflowError("This request is not waiting for payment.")

        if not print_request.document.has_file():
            raise WorkflowError(
                "The uploaded file is no longer available, so this request cannot be paid. "
                "Please cancel it and upload the document again."
            )

        # Do not take money for a job the chosen printer cannot print now.
        problem = request_printer_problem(print_request) if require_ready else None
        if problem:
            raise WorkflowError(
                f"{problem} You can pay when it is ready again, or change the settings to choose another printer."
            )

        if print_request.status == PrintRequest.STATUS_PAYMENT_REJECTED:
            transition(print_request, PrintRequest.STATUS_AWAITING_PAYMENT)

        # Reuse an open attempt for the same amount (e.g. user pressed "Pay" twice),
        # unless its checkout session at the gateway has expired or is about to.
        existing = (
            PaymentTransaction.objects
            .filter(
                print_request=print_request,
                payment_status=PaymentTransaction.STATUS_INITIATED,
                amount=print_request.total_price,
            )
            .filter(
                Q(session_expires_at__isnull=True)
                | Q(session_expires_at__gt=timezone.now() + timedelta(minutes=2))
            )
            .order_by("-payment_date")
            .first()
        )

        if existing:
            return existing

        _cancel_open_payment_attempts(print_request)

        payment = PaymentTransaction.objects.create(
            print_request=print_request,
            amount=print_request.total_price,
            currency=settings.PAYMENT_CURRENCY,
            payment_status=PaymentTransaction.STATUS_INITIATED,
        )

        audit(
            AuditLog.EVENT_PAYMENT_INITIATED,
            (
                f"Payment {payment.reference} initiated for request #{print_request.pk}: "
                f"{payment.amount} {payment.currency}."
            ),
            user=user,
            print_request=print_request,
        )

    return payment


@dataclass
class PaymentOutcome:
    payment: PaymentTransaction
    result: str  # "confirmed", "rejected" or "duplicate"


GATEWAY_STATUS_APPROVED = "APPROVED"
GATEWAY_STATUS_DECLINED = "DECLINED"


def refuse_notification(reason, print_request=None) -> NoReturn:
    audit(
        AuditLog.EVENT_PAYMENT_NOTIFICATION_REFUSED,
        f"Payment notification refused: {reason}",
        print_request=print_request,
    )
    raise WorkflowError(f"Payment notification refused: {reason}")


def apply_payment_notification(data):
    """Apply a payment result whose signature has ALREADY been verified.

    ``data`` comes from the gateway and contains: reference, status
    (APPROVED/DECLINED), amount, currency and gateway_transaction_id.
    Processing is idempotent: the same notification delivered twice has an
    effect only once.
    """
    reference = str(data.get("reference", ""))
    gateway_status = data.get("status")
    gateway_transaction_id = str(data.get("gateway_transaction_id", ""))[:100]

    try:
        amount = Decimal(str(data.get("amount")))
    except (InvalidOperation, TypeError):
        refuse_notification("invalid amount.")

    payment = (
        PaymentTransaction.objects
        .select_related("print_request")
        .filter(reference=reference)
        .first()
        if is_uuid(reference)
        else None
    )

    if payment is None:
        refuse_notification(f"unknown payment reference '{reference[:40]}'.")

    print_request = payment.print_request

    if gateway_status not in (GATEWAY_STATUS_APPROVED, GATEWAY_STATUS_DECLINED):
        refuse_notification(f"unknown payment status for {payment.reference}.", print_request)

    # Repeated delivery of a notification that was already applied.
    final_status = (
        PaymentTransaction.STATUS_CONFIRMED
        if gateway_status == GATEWAY_STATUS_APPROVED
        else PaymentTransaction.STATUS_REJECTED
    )

    if payment.payment_status == final_status and payment.gateway_reference == gateway_transaction_id:
        return PaymentOutcome(payment, "duplicate")

    if payment.payment_status != PaymentTransaction.STATUS_INITIATED:
        refuse_notification(
            f"payment {payment.reference} is no longer active (status {payment.payment_status}).",
            print_request,
        )

    if amount != payment.amount or data.get("currency") != payment.currency:
        refuse_notification(
            f"amount/currency mismatch for payment {payment.reference}: "
            f"expected {payment.amount} {payment.currency}, got {amount} {data.get('currency')}.",
            print_request,
        )

    now = timezone.now()
    if final_status != PaymentTransaction.STATUS_CONFIRMED:
        money = {}
    elif data.get("held"):
        # Authorisation hold: the amount is reserved; printing/settlement.py
        # charges what was delivered when the request is finished.
        money = {"settlement": PaymentTransaction.SETTLEMENT_HELD}
    else:
        money = {
            "settlement": PaymentTransaction.SETTLEMENT_CAPTURED,
            "amount_to_capture": payment.amount,
            "captured_amount": payment.amount,
            "settled_at": now,
        }

    try:
        with transaction.atomic():
            claimed = PaymentTransaction.objects.filter(
                pk=payment.pk,
                payment_status=PaymentTransaction.STATUS_INITIATED,
            ).update(
                payment_status=final_status,
                gateway_reference=gateway_transaction_id,
                payment_date=now,
                updated_at=now,
                **money,
            )

            if not claimed:
                # Another delivery of this notification won the race.
                payment.refresh_from_db()
                if payment.payment_status == final_status:
                    return PaymentOutcome(payment, "duplicate")
                raise WorkflowError("This payment was already processed.")

            if final_status == PaymentTransaction.STATUS_CONFIRMED:
                transition(print_request, PrintRequest.STATUS_PAYMENT_CONFIRMED)
                audit(
                    AuditLog.EVENT_PAYMENT_CONFIRMED,
                    (
                        f"Payment {payment.reference} confirmed by the gateway "
                        f"(gateway transaction {gateway_transaction_id}, {payment.amount} {payment.currency}"
                        + (", reserved on the card until the request is finished)." if data.get("held") else ").")
                    ),
                    user=print_request.user,
                    print_request=print_request,
                )
                if print_request.prints_copies:
                    _queue_print_job(print_request)
                else:
                    # Digital copy only: nothing to print, the copy is ready now.
                    transition(print_request, PrintRequest.STATUS_COMPLETED)
                    audit(
                        AuditLog.EVENT_PRINT_REQUEST_UPDATED,
                        f"Digital copy of request #{print_request.pk} is ready for download (no printing).",
                        user=print_request.user,
                        print_request=print_request,
                    )
                    from . import settlement  # noqa: PLC0415  (settlement imports this module's models only)

                    settlement.decide(payment, payment.amount, "digital copy delivered", user=print_request.user)
                if print_request.has_digital_copy:
                    request_id = print_request.pk
                    transaction.on_commit(lambda: email_digital_copy(PrintRequest.objects.get(pk=request_id)))
                result = "confirmed"
            else:
                transition(print_request, PrintRequest.STATUS_PAYMENT_REJECTED)
                audit(
                    AuditLog.EVENT_PAYMENT_REJECTED,
                    (
                        f"Payment {payment.reference} declined by the gateway "
                        f"(gateway transaction {gateway_transaction_id}). The user may retry."
                    ),
                    user=print_request.user,
                    print_request=print_request,
                )
                result = "rejected"
    except IntegrityError:
        # Database safety net: a second CONFIRMED payment or second print job.
        raise WorkflowError("This request has already been paid.")

    payment.refresh_from_db()
    return PaymentOutcome(payment, result)


def attach_checkout_session(payment, gateway_name, session):
    """Remember the gateway checkout session of a payment attempt."""
    PaymentTransaction.objects.filter(
        pk=payment.pk,
        payment_status=PaymentTransaction.STATUS_INITIATED,
    ).update(
        gateway=gateway_name,
        gateway_session_id=session.id[:255],
        checkout_url=session.url[:1000],
        session_expires_at=datetime.fromtimestamp(session.expires_at, tz=dt_timezone.utc),
    )
    payment.refresh_from_db()
    return payment


def is_uuid(value):
    try:
        uuid.UUID(value)
    except (ValueError, TypeError, AttributeError):
        return False
    return True


# ---------------------------------------------------------------------------
# Print jobs (simulated print server)
# ---------------------------------------------------------------------------

def _queue_print_job(print_request):
    # The printer the user chose: the job waits for it even if it is busy or
    # offline right now (the user is going there to collect the copies).
    if print_request.printer_id:
        printer = print_request.printer
    else:
        available = Printer.objects.filter(printer_status=Printer.STATUS_AVAILABLE).filter(
            usable_printers_q(user_organization(print_request.user))
        )
        printer = None

        # Copies of a scanned document come out of the printer that scanned it,
        # where the student is waiting (if that printer can print right now).
        scan = getattr(print_request.document, "scan_request", None) if print_request.document.is_scan else None
        if scan is not None and scan.printer_id:
            printer = available.filter(pk=scan.printer_id).first()

        if printer is None:
            printer = available.order_by("id").first()

    job = PrintJob.objects.create(
        print_request=print_request,
        printer=printer,
        job_status=PrintJob.STATUS_QUEUED,
    )
    audit(
        AuditLog.EVENT_PRINT_JOB_CREATED,
        f"Print job #{job.pk} queued for request #{print_request.pk}"
        + (f" on {printer.printer_name}." if printer else " (waiting for an available printer)."),
        user=print_request.user,
        print_request=print_request,
    )
    return job


def _claimable_jobs(printer):
    """Queued jobs the print station of ``printer`` may take, oldest first.

    A job whose request names a printer (the user's choice) is taken only by
    that printer. Other jobs may be taken by any printer their owner may use:
    unassigned jobs, jobs assigned to this printer, or jobs assigned to a
    printer that is not available.
    """
    # Only jobs of paid requests are ever printed.
    queued = PrintJob.objects.filter(
        job_status=PrintJob.STATUS_QUEUED,
        print_request__status=PrintRequest.STATUS_PAYMENT_CONFIRMED,
    )
    not_available = Q(printer__isnull=False) & ~Q(printer__printer_status=Printer.STATUS_AVAILABLE)
    unchosen = Q(print_request__printer__isnull=True)
    free = unchosen & (Q(printer__isnull=True) | Q(printer=printer) | not_available)

    if printer.organization_id is not None:
        # An organisation's printer prints only for its members.
        free &= Q(
            print_request__user__profile__organization_id=printer.organization_id,
            print_request__user__profile__organization__is_active=True,
        )

    scope = Q(print_request__printer=printer) | free
    return queued.filter(scope).select_related("printer", "print_request").order_by("created_at", "id")


def start_next_print_job(printer):
    """Take the oldest job the printer's print station may print and mark it IN_PROGRESS.

    Printing is always done by a print station (the separate print_station
    application). Returns the job, or None when nothing can be started.
    """
    with transaction.atomic():
        printer = Printer.objects.get(pk=printer.pk)
        if printer.printer_status != Printer.STATUS_AVAILABLE:
            return None

        job = _claimable_jobs(printer).first()

        if job is None:
            return None

        claimed_printer = Printer.objects.filter(
            pk=printer.pk,
            printer_status=Printer.STATUS_AVAILABLE,
        ).update(printer_status=Printer.STATUS_BUSY)

        claimed_job = PrintJob.objects.filter(
            pk=job.pk,
            job_status=PrintJob.STATUS_QUEUED,
        ).update(job_status=PrintJob.STATUS_IN_PROGRESS, printer=printer, started_at=timezone.now())

        if not (claimed_printer and claimed_job):
            transaction.set_rollback(True)
            return None

        audit(
            AuditLog.EVENT_PRINT_JOB_STATUS_CHANGED,
            f"Print job #{job.pk} started on {printer.printer_name} (QUEUED -> IN_PROGRESS).",
            print_request=job.print_request,
        )

    job.refresh_from_db()
    return job


def finish_print_job(job, success, failure_reason="", actor=None, pages_printed=0):
    """Complete or fail an IN_PROGRESS job and close its print request.

    ``pages_printed`` (failed jobs only): the pages that came out of the
    printer before the failure, as reported by the print station. Only those
    are charged (printing/settlement.py); the rest of the hold is released.
    """
    from . import settlement  # noqa: PLC0415

    with transaction.atomic():
        new_status = PrintJob.STATUS_COMPLETED if success else PrintJob.STATUS_FAILED
        total_pages = job.print_request.document_pages * job.print_request.settings.copies
        printed = total_pages if success else min(max(int(pages_printed or 0), 0), max(total_pages - 1, 0))

        updated = PrintJob.objects.filter(
            pk=job.pk,
            job_status=PrintJob.STATUS_IN_PROGRESS,
        ).update(
            job_status=new_status,
            completed_at=timezone.now(),
            failure_reason="" if success else failure_reason[:255],
            pages_printed=printed,
        )

        if not updated:
            raise WorkflowError(f"Print job #{job.pk} is not in progress.")

        job.refresh_from_db()

        if job.printer_id:
            # The printer is free again, or off if it was switched off while printing.
            busy = Printer.objects.filter(pk=job.printer_id, printer_status=Printer.STATUS_BUSY)
            busy.filter(is_on=True).update(printer_status=Printer.STATUS_AVAILABLE)
            busy.filter(is_on=False).update(printer_status=Printer.STATUS_OFFLINE)

        print_request = job.print_request
        if print_request.status == PrintRequest.STATUS_PAYMENT_CONFIRMED:
            transition(
                print_request,
                PrintRequest.STATUS_COMPLETED if success else PrintRequest.STATUS_FAILED,
            )
        else:
            # Inconsistent old data (a job whose request is not paid): close the
            # job and free the printer, but leave the request as it is.
            audit(
                AuditLog.EVENT_PRINT_JOB_STATUS_CHANGED,
                f"Print job #{job.pk} belonged to request #{print_request.pk} in status "
                f"{print_request.status}; the request was left unchanged.",
                user=actor,
                print_request=print_request,
            )
            success = False

        audit(
            AuditLog.EVENT_PRINT_JOB_STATUS_CHANGED,
            (
                f"Print job #{job.pk} finished: IN_PROGRESS -> {new_status}"
                + ("." if success else f" ({failure_reason}); {printed} of {total_pages} page(s) printed.")
            ),
            user=actor,
            print_request=print_request,
        )

        payment = settlement.confirmed_payment(print_request)
        if payment is not None and print_request.status in (PrintRequest.STATUS_COMPLETED, PrintRequest.STATUS_FAILED):
            if success:
                settlement.decide(payment, payment.amount, "all pages printed", user=actor)
            else:
                settlement.decide(
                    payment,
                    settlement.charge_for_pages(print_request, printed, payment.amount),
                    f"job failed after {printed} of {total_pages} page(s)",
                    user=actor,
                )

        if success and not print_request.has_digital_copy:
            _delete_document_file(print_request, actor, "print job completed")
        # A failed job keeps its file so that an administrator can retry it, and
        # a digital copy stays downloadable; cleanup_documents removes both
        # after the retention period.

    return job


def retry_print_job(job, actor):
    """Administrator action: put a FAILED job back into the queue."""
    with transaction.atomic():
        job = PrintJob.objects.select_related("print_request__document").get(pk=job.pk)

        if job.job_status != PrintJob.STATUS_FAILED:
            raise WorkflowError(f"Print job #{job.pk} has not failed, so it cannot be retried.")

        if not job.print_request.document.has_file():
            raise WorkflowError(
                f"Print job #{job.pk} cannot be retried: the document file is no longer available."
            )

        payment = job.print_request.payments.filter(payment_status=PaymentTransaction.STATUS_CONFIRMED).first()
        if payment is not None and payment.amount_to_capture is not None and payment.amount_to_capture < payment.amount:
            raise WorkflowError(
                f"Print job #{job.pk} cannot be retried: the customer was charged only for the "
                f"{job.pages_printed} printed page(s) and the rest was released. "
                "They can print the remaining pages from their request page."
            )

        updated = PrintJob.objects.filter(pk=job.pk, job_status=PrintJob.STATUS_FAILED).update(
            job_status=PrintJob.STATUS_QUEUED,
            started_at=None,
            completed_at=None,
            failure_reason="",
        )
        if not updated:
            raise WorkflowError(f"Print job #{job.pk} has not failed, so it cannot be retried.")

        transition(job.print_request, PrintRequest.STATUS_PAYMENT_CONFIRMED)
        audit(
            AuditLog.EVENT_PRINT_JOB_STATUS_CHANGED,
            f"Print job #{job.pk} re-queued by administrator {actor.username} (FAILED -> QUEUED).",
            user=actor,
            print_request=job.print_request,
        )

    job.refresh_from_db()
    return job


# ---------------------------------------------------------------------------
# Scanning paper documents
# ---------------------------------------------------------------------------

def scanners(user=None):
    """Printers that can scan: those connected to a print station (it has the scanner).

    With a user: only the printers that user may use.
    """
    printers = printers_for(user) if user is not None else Printer.objects.order_by("country", "city", "printer_name", "id")
    return printers.exclude(station_key_hash="")


def create_scan_request(user, printer, channel="web"):
    """The user wants to scan paper at ``printer``."""
    with transaction.atomic():
        printer = Printer.objects.filter(pk=printer.pk).first()

        if printer is None or not printer.has_station:
            raise WorkflowError("This printer has no scanner. Choose another printer.")

        if not can_use_printer(user, printer):
            raise WorkflowError(
                f"You cannot use {printer.printer_name}: it belongs to an organisation you are not a member of."
            )

        if printer.printer_status == Printer.STATUS_OFFLINE:
            raise WorkflowError(f"{printer.printer_name} is offline right now. Choose another printer.")

        waiting = ScanRequest.objects.filter(user=user, status=ScanRequest.STATUS_WAITING).count()
        if waiting >= settings.SCAN_MAX_WAITING_PER_USER:
            raise WorkflowError(
                "You already have scans waiting. Finish or cancel them before you start another one."
            )

        scan = ScanRequest.objects.create(user=user, printer=printer)
        via = " (API)" if channel == "api" else ""
        audit(
            AuditLog.EVENT_SCAN_REQUESTED,
            f"Scan #{scan.pk} requested{via} at {printer.printer_name} ({printer.location}).",
            user=user,
        )

    return scan


def cancel_scan_request(scan, user, reason="cancelled by the user"):
    with transaction.atomic():
        new_status = ScanRequest.STATUS_CANCELLED if user is not None else ScanRequest.STATUS_EXPIRED
        updated = ScanRequest.objects.filter(pk=scan.pk, status=ScanRequest.STATUS_WAITING).update(
            status=new_status, updated_at=timezone.now()
        )

        if not updated:
            raise WorkflowError("This scan is no longer waiting, so it cannot be cancelled.")

        audit(AuditLog.EVENT_SCAN_CANCELLED, f"Scan #{scan.pk} was {reason}.", user=user or scan.user)

    scan.refresh_from_db()
    return scan


def waiting_scans(printer):
    return (
        ScanRequest.objects
        .filter(printer=printer, status=ScanRequest.STATUS_WAITING)
        .select_related("user")
        .order_by("created_at", "id")
    )


def attach_scan(scan, printer, uploaded_file, page_count):
    """The print station of ``printer`` scanned the paper for ``scan``.

    ``uploaded_file`` has already been validated (a readable PDF with
    ``page_count`` pages). It becomes a Document of the scan's owner.
    """
    with transaction.atomic():
        claimed = ScanRequest.objects.filter(
            pk=scan.pk,
            printer=printer,
            status=ScanRequest.STATUS_WAITING,
        ).update(status=ScanRequest.STATUS_SCANNED, scanned_at=timezone.now(), updated_at=timezone.now())

        if not claimed:
            raise WorkflowError("This scan is not waiting at this printer (cancelled, expired or already scanned).")

        scan.refresh_from_db()
        stamp = timezone.localtime(scan.scanned_at).strftime("%Y-%m-%d_%H-%M")
        uploaded_file.name = f"scan_{scan.pk}_{stamp}.pdf"
        document = store_uploaded_document(scan.user, uploaded_file, page_count, source=Document.SOURCE_SCAN)
        scan.document = document
        scan.save(update_fields=["document"])
        audit(
            AuditLog.EVENT_DOCUMENT_SCANNED,
            (
                f"Scan #{scan.pk}: {printer.printer_name} scanned {page_count} page(s) "
                f"for {scan.user.username} ({document.file_name}, {document.file_size} bytes)."
            ),
            user=scan.user,
        )

    return scan


# ---------------------------------------------------------------------------
# Digital copies
# ---------------------------------------------------------------------------

def digital_copy(print_request, user, channel="web"):
    """Return (file name, PDF bytes) of a paid digital copy and audit the download.

    The copy contains the selected pages only.
    """
    print_request = PrintRequest.objects.select_related("document", "settings").get(pk=print_request.pk)

    if not print_request.has_digital_copy:
        raise WorkflowError("This request does not include a digital copy.")

    if print_request.status not in PrintRequest.DIGITAL_COPY_STATUSES:
        raise WorkflowError("The digital copy is available after the payment is confirmed.")

    document = print_request.document
    if not document.has_file():
        raise WorkflowError(
            f"The digital copy is no longer available: files are kept for {settings.DOCUMENT_RETENTION_HOURS} hours."
        )

    content = _digital_copy_content(print_request)

    via = " through the API" if channel == "api" else ""
    audit(
        AuditLog.EVENT_DIGITAL_COPY_DOWNLOADED,
        f"Digital copy of request #{print_request.pk} downloaded{via} ({len(content)} bytes).",
        user=user,
        print_request=print_request,
    )
    return f"chapify_request_{print_request.pk}.pdf", content


def _digital_copy_content(print_request):
    document = print_request.document
    with document.file.open("rb") as handle:
        content = handle.read()

    if print_request.settings.page_range:
        content = extract_pages(content, print_request.settings.page_range, document.page_count)
    return content


def email_digital_copy(print_request):
    """Email the paid digital copy of a scan to the owner's VERIFIED address.

    Called once the payment is confirmed. The address is verified by the
    two-factor login code (printing/two_factor.py), so a scan is never sent to
    an address the user does not control. Returns True if the email was sent.
    The copy can still be downloaded from the request page either way.
    """
    from django.core.mail import EmailMessage

    from .two_factor import mask_email

    print_request = PrintRequest.objects.select_related("document", "settings", "user__profile").get(pk=print_request.pk)
    user = print_request.user

    if not print_request.has_digital_copy or print_request.status not in PrintRequest.DIGITAL_COPY_STATUSES:
        return False

    def note(text):
        audit(AuditLog.EVENT_DIGITAL_COPY_EMAILED, text, user=user, print_request=print_request)

    if not user.profile.email_is_verified():
        note(f"Digital copy of request #{print_request.pk} was not emailed: the email address is not verified.")
        return False
    if not print_request.document.has_file():
        note(f"Digital copy of request #{print_request.pk} was not emailed: the file is no longer stored.")
        return False

    content = _digital_copy_content(print_request)
    name = f"chapify_request_{print_request.pk}.pdf"
    pages = print_request.document_pages
    message = EmailMessage(
        subject=f"Your scanned document (Chapify request #{print_request.pk})",
        body=(
            f"Hello {user.username},\n\n"
            f"Your scanned document is attached as {name} ({pages} page{'s' if pages != 1 else ''}).\n"
            f"You can also download it from your request page for the next "
            f"{settings.DOCUMENT_RETENTION_HOURS} hours.\n\n"
            "Chapify"
        ),
        to=[user.email],
    )
    message.attach(name, content, "application/pdf")
    try:
        message.send()
    except Exception as error:  # SMTP problems must not undo a confirmed payment
        note(f"Digital copy of request #{print_request.pk} could not be emailed ({type(error).__name__}).")
        return False

    note(
        f"Digital copy of request #{print_request.pk} emailed to {mask_email(user.email)} "
        f"({len(content)} bytes)."
    )
    return True


def remaining_pages(print_request):
    """(pages printed, pages not printed) of a failed request's job, or None."""
    job = getattr(print_request, "printjob", None)
    if job is None or job.job_status != PrintJob.STATUS_FAILED:
        return None
    total = print_request.document_pages * print_request.settings.copies
    return job.pages_printed, max(total - job.pages_printed, 0)


def remainder_request(print_request):
    """The open or finished request that prints what ``print_request`` did not, if any."""
    return print_request.remainders.exclude(status=PrintRequest.STATUS_CANCELLED).order_by("-id").first()


def create_remainder_request(print_request, user, channel="web"):
    """After a jam: a new request (and payment) for exactly the pages that were not printed.

    The pages are taken in the order the printer prints them (all selected
    pages of copy 1, then copy 2, ...), so the new PDF continues where the
    printer stopped. Same colour, paper, sides and printer; one copy.
    Returns the new request (or the existing one if it was already created).
    """
    from django.core.files.base import ContentFile

    from . import settlement
    from .page_ranges import parse_page_range

    print_request = PrintRequest.objects.select_related("document", "settings", "printer").get(pk=print_request.pk)

    if print_request.user_id != user.pk:
        raise WorkflowError("Request not found.")

    existing = remainder_request(print_request)
    if existing is not None:
        return existing

    counts = remaining_pages(print_request)
    if print_request.status != PrintRequest.STATUS_FAILED or counts is None or counts[1] == 0:
        raise WorkflowError("Only a request whose printing stopped part-way has pages left to print.")
    if not settlement.is_partial(print_request):
        raise WorkflowError(
            "This request was charged in full, so an administrator prints it again instead."
        )

    document = print_request.document
    if not document.has_file():
        raise WorkflowError(
            f"The document is no longer stored (files are kept for {settings.DOCUMENT_RETENTION_HOURS} hours). "
            "Please upload it again."
        )

    printed, left = counts
    if left > MAX_REMAINDER_PAGES:
        raise WorkflowError(f"{left} pages are left, more than {MAX_REMAINDER_PAGES}. Please upload the document again.")

    selected = parse_page_range(print_request.settings.page_range or "", document.page_count)
    sequence = [number for _ in range(print_request.settings.copies) for number in selected]
    order = sequence[printed:]

    import io

    from pypdf import PdfReader, PdfWriter

    with document.file.open("rb") as handle:
        reader = PdfReader(io.BytesIO(handle.read()), strict=False)
    if reader.is_encrypted:
        reader.decrypt("")
    writer = PdfWriter()
    for number in order:
        writer.add_page(reader.pages[number - 1])
    buffer = io.BytesIO()
    writer.write(buffer)

    stem = os.path.splitext(document.file_name)[0][:150]
    upload = ContentFile(buffer.getvalue(), name=f"{stem}_remaining_pages.pdf")

    with transaction.atomic():
        new_document = store_uploaded_document(user, upload, page_count=len(order), channel=channel)
        options = PrintOptions(
            copies=1,
            color_mode=print_request.settings.color_mode,
            paper_format=print_request.settings.paper_format,
            duplex_mode=print_request.settings.duplex_mode,
            output=PrintRequest.OUTPUT_PRINT,
            printer=print_request.printer,
        )
        # Created even while the printer is still jammed: it can be paid once the
        # printer works again, or the user chooses another printer first.
        new_request = create_print_request(user, new_document, options, channel=channel, require_ready=False)
        PrintRequest.objects.filter(pk=new_request.pk).update(remainder_of=print_request)
        new_request.remainder_of = print_request
        audit(
            AuditLog.EVENT_PRINT_REQUEST_CREATED,
            f"Request #{new_request.pk} prints the {left} page(s) that request #{print_request.pk} "
            f"did not print ({printed} were printed before the failure).",
            user=user,
            print_request=new_request,
        )

    return new_request


def extract_pages(pdf_content, page_range, page_count):
    """A new PDF that contains only the pages in ``page_range``."""
    import io

    from pypdf import PdfReader, PdfWriter

    from .page_ranges import parse_page_range

    reader = PdfReader(io.BytesIO(pdf_content), strict=False)
    if reader.is_encrypted:
        reader.decrypt("")
    writer = PdfWriter()
    for number in parse_page_range(page_range, page_count):
        writer.add_page(reader.pages[number - 1])
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Administration: accounts and printers
# ---------------------------------------------------------------------------

def set_account_status(target_user, new_status, actor):
    """Block or unblock an account (FR-13). Blocked users cannot sign in."""
    if new_status not in (Profile.STATUS_ACTIVE, Profile.STATUS_BLOCKED):
        raise WorkflowError("Unknown account status.")

    if target_user.pk == actor.pk:
        raise WorkflowError("You cannot change the status of your own account.")

    with transaction.atomic():
        profile, _ = Profile.objects.get_or_create(user=target_user)
        old_status = profile.account_status

        if old_status == new_status:
            return profile

        profile.account_status = new_status
        profile.save()  # signals.sync_account_status updates user.is_active

        if new_status != Profile.STATUS_ACTIVE:
            from .api_tokens import revoke_all_tokens

            revoke_all_tokens(target_user, actor, f"account set to {new_status} by {actor.username}")

        audit(
            AuditLog.EVENT_USER_MANAGED,
            f"Administrator {actor.username} changed account status of {target_user.username}: "
            f"{old_status} -> {new_status}.",
            user=actor,
        )

    return profile


def set_role(target_user, new_role, actor):
    if new_role not in (Profile.ROLE_USER, Profile.ROLE_ADMIN):
        raise WorkflowError("Unknown role.")

    if target_user.pk == actor.pk:
        raise WorkflowError("You cannot change your own role.")

    with transaction.atomic():
        profile, _ = Profile.objects.get_or_create(user=target_user)
        old_role = profile.role

        if old_role == new_role:
            return profile

        profile.role = new_role
        profile.save(update_fields=["role"])
        audit(
            AuditLog.EVENT_USER_MANAGED,
            f"Administrator {actor.username} changed role of {target_user.username}: {old_role} -> {new_role}.",
            user=actor,
        )

    return profile


def add_printer(printer_name, location, actor, country=None, city="", organization=None):
    """Add a printer. Without an organisation it is public (usable by every customer).

    A new printer is offline until a print station connects to it.
    """
    from .models import COUNTRY_CHOICES, COUNTRY_LITHUANIA

    printer_name = printer_name.strip()
    location = location.strip()
    city = (city or "").strip()
    country = country or COUNTRY_LITHUANIA

    if not printer_name or not location:
        raise WorkflowError("Printer name and location are required.")

    if country not in dict(COUNTRY_CHOICES):
        raise WorkflowError("Choose the country of the printer.")

    printer = Printer.objects.create(
        printer_name=printer_name[:100],
        location=location[:150],
        country=country,
        city=city[:100],
        organization=organization,
        printer_status=Printer.STATUS_OFFLINE,
    )
    owner = f"for {organization.name}" if organization else "public"
    audit(
        AuditLog.EVENT_ADMIN_ACTION,
        f"Administrator {actor.username} added printer {printer.printer_name} "
        f"({printer.location}, {printer.place}, {owner}).",
        user=actor,
    )
    return printer


def set_printer_power(printers, on, actor):
    """Switch printers on or off. Returns how many changed.

    Switching on: the printer takes the status its print station last
    reported (offline if no station is connected). Switching off: the printer
    is offline at once; a job it is printing is finished first, and scans
    waiting at it are cancelled (the customer cannot scan there any more).
    """
    from . import stations  # stations imports services

    changed = 0
    now = timezone.now()

    for printer in printers:
        with transaction.atomic():
            printer = Printer.objects.select_for_update().get(pk=printer.pk)

            if printer.is_on == on:
                continue

            printer.is_on = on

            if printer.printer_status != Printer.STATUS_BUSY:
                if on and printer.reported_status and stations.is_connected(printer, now):
                    printer.printer_status = printer.reported_status
                else:
                    printer.printer_status = Printer.STATUS_OFFLINE

            printer.save(update_fields=["is_on", "printer_status"])
            audit(
                AuditLog.EVENT_ADMIN_ACTION,
                f"Administrator {actor.username} switched {printer.printer_name} {'on' if on else 'off'}"
                f" (status now {printer.get_printer_status_display().lower()}).",
                user=actor,
            )
            changed += 1

        if not on:
            for scan in ScanRequest.objects.filter(printer=printer, status=ScanRequest.STATUS_WAITING):
                try:
                    cancel_scan_request(scan, None, reason="the printer was switched off")
                except WorkflowError:
                    pass

    return changed


def set_printer_owner(printer, organization, actor):
    """Make a printer public (organization=None) or reserve it for an organisation."""
    Printer.objects.filter(pk=printer.pk).update(organization=organization)
    printer.organization = organization
    owner = f"reserved for {organization.name}" if organization else "made public"
    audit(
        AuditLog.EVENT_ADMIN_ACTION,
        f"Administrator {actor.username}: printer {printer.printer_name} {owner}.",
        user=actor,
    )


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------

def cleanup_documents(older_than_hours=None, dry_run=False, now=None):
    """Apply the retention policy (NFR-10). Returns a summary dict."""
    hours = settings.DOCUMENT_RETENTION_HOURS if older_than_hours is None else older_than_hours
    cutoff = (now or timezone.now()) - timedelta(hours=hours)
    summary = {"expired_requests": 0, "orphan_files": 0, "terminal_files": 0, "expired_scans": 0}

    # 0. Scans nobody performed (the student left the printer).
    scan_cutoff = (now or timezone.now()) - timedelta(minutes=settings.SCAN_WAIT_MINUTES)
    for scan in ScanRequest.objects.filter(status=ScanRequest.STATUS_WAITING, created_at__lt=scan_cutoff):
        summary["expired_scans"] += 1
        if not dry_run:
            try:
                cancel_scan_request(scan, None, reason=f"expired (not scanned within {settings.SCAN_WAIT_MINUTES} minutes)")
            except WorkflowError:
                summary["expired_scans"] -= 1

    # 1. Requests that were never paid: expire (cancel) them.
    stale_requests = PrintRequest.objects.filter(
        status__in=PrintRequest.OPEN_STATUSES,
        updated_at__lt=cutoff,
    )
    for print_request in stale_requests:
        summary["expired_requests"] += 1
        if not dry_run:
            try:
                cancel_print_request(
                    print_request,
                    user=None,
                    reason=f"expired by the retention policy (not paid within {hours} h)",
                )
            except WorkflowError:
                summary["expired_requests"] -= 1

    # 2. Uploads that never became a print request.
    orphan_documents = Document.objects.filter(
        upload_time__lt=cutoff,
        printrequest__isnull=True,
    )
    for document in orphan_documents:
        if document.has_file():
            summary["orphan_files"] += 1
            if not dry_run:
                document.delete_file_from_storage()
                audit(
                    AuditLog.EVENT_DOCUMENT_DELETED,
                    f"Abandoned upload {document.file_name} (document #{document.pk}) deleted by the retention policy.",
                    user=document.user,
                )

    # 3. Finished requests must not keep files. Failed requests keep theirs
    #    for the retention period so that the job can be retried, and so do
    #    completed requests with a digital copy, so that it can be downloaded.
    keeps_file_for_a_while = Q(status=PrintRequest.STATUS_FAILED) | Q(
        status=PrintRequest.STATUS_COMPLETED,
        output__in=[PrintRequest.OUTPUT_DIGITAL, PrintRequest.OUTPUT_PRINT_AND_DIGITAL],
    )
    finished_requests = PrintRequest.objects.filter(
        (Q(status__in=[PrintRequest.STATUS_COMPLETED, PrintRequest.STATUS_CANCELLED]) & ~keeps_file_for_a_while)
        | (keeps_file_for_a_while & Q(updated_at__lt=cutoff))
    ).select_related("document")
    for print_request in finished_requests:
        if print_request.document.has_file():
            summary["terminal_files"] += 1
            if not dry_run:
                _delete_document_file(print_request, None, "retention policy")

    return summary
