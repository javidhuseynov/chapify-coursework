"""Plain explanation of where a print request stands and why (administrator's request page)."""

from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.utils import timezone
from django.utils.formats import date_format

from . import stations
from .models import AuditLog, PaymentTransaction, Printer, PrintJob, PrintRequest


@dataclass
class Explanation:
    headline: str
    tone: str  # "ok", "info", "warn", "bad", "neutral" (status badge colours)
    details: list = field(default_factory=list)
    can_retry: bool = False


def _when(value):
    return date_format(timezone.localtime(value), "j M Y, H:i") if value else ""


def _printer_reason(printer, job, now):
    """Why a queued job is still waiting for ``printer``."""
    if not printer.is_on:
        return f"{printer.printer_name} is switched off. Switch it on on the Printers page and it will print the job."
    if not stations.is_connected(printer, now):
        return f"{printer.printer_name} is on, but its print station is not connected (is the printer hub running?)."
    if printer.printer_status == Printer.STATUS_ERROR:
        return (
            f"{printer.printer_name} reports a problem (for example a paper jam, no paper or no toner) "
            "and waits for someone on site to fix it."
        )
    if printer.printer_status == Printer.STATUS_BUSY:
        ahead = PrintJob.objects.filter(
            printer=printer,
            job_status=PrintJob.STATUS_QUEUED,
            created_at__lt=job.created_at,
        ).count()
        return (
            f"{printer.printer_name} is printing another job; "
            + (f"{ahead} other job{'s are' if ahead != 1 else ' is'} ahead of this one." if ahead else "this job is next.")
        )
    if printer.printer_status == Printer.STATUS_AVAILABLE:
        return f"{printer.printer_name} is available and will take the job within a few seconds."
    return f"{printer.printer_name} is {printer.get_printer_status_display().lower()}."


def explain(print_request, job=None, now=None):
    """What the administrator needs to know about the request's current state."""
    now = now or timezone.now()
    status = print_request.status
    payment = print_request.latest_payment()

    if status in PrintRequest.OPEN_STATUSES:
        details = [f"The price is {print_request.total_price} EUR; nothing is printed before it is paid."]
        if payment is None:
            details.append("The customer has not started a payment yet.")
        elif payment.payment_status == PaymentTransaction.STATUS_REJECTED:
            details.append(
                f"The last payment attempt ({_when(payment.payment_date)}) was declined by the payment gateway, "
                "for example because the card was refused. The customer can try again."
            )
        elif payment.payment_status == PaymentTransaction.STATUS_INITIATED:
            details.append(
                f"A payment was started on {_when(payment.payment_date)}, but the gateway has not reported a result: "
                "the customer probably left the payment page."
            )
        elif payment.payment_status == PaymentTransaction.STATUS_CANCELLED:
            details.append("The last payment attempt was cancelled.")
        expires = print_request.updated_at + timedelta(hours=settings.DOCUMENT_RETENTION_HOURS)
        details.append(
            f"Unpaid requests are cancelled by the clean-up after {settings.DOCUMENT_RETENTION_HOURS} hours "
            f"without activity (this one from {_when(expires)})."
        )
        headline = "Payment declined" if status == PrintRequest.STATUS_PAYMENT_REJECTED else "Waiting for the customer to pay"
        return Explanation(headline, "warn", details)

    if status == PrintRequest.STATUS_PAYMENT_CONFIRMED:
        if job is None:
            return Explanation("Paid, waiting for the print job to be created", "info")
        if job.job_status == PrintJob.STATUS_IN_PROGRESS:
            return Explanation(
                f"Being printed on {job.printer.printer_name}",
                "info",
                [f"The print station took the job at {_when(job.started_at)} and reports the result when it is done."],
            )
        target = print_request.printer or job.printer
        if target is None:
            return Explanation(
                "Paid, waiting for a printer",
                "warn",
                ["No printer that this customer may use is available. The job is printed by the first one that becomes available."],
            )
        details = [_printer_reason(target, job, now)]
        if print_request.printer_id:
            details.append("The customer chose this printer to collect the copies, so the job waits for it.")
        return Explanation(f"Paid, waiting in the queue for {target.printer_name}", "info", details)

    if status == PrintRequest.STATUS_COMPLETED:
        details = []
        if job is not None and job.job_status == PrintJob.STATUS_COMPLETED:
            details.append(f"Printed on {job.printer.printer_name} at {_when(job.completed_at)}.")
        if print_request.has_digital_copy:
            details.append(
                "The digital copy can still be downloaded."
                if print_request.digital_copy_available
                else f"The digital copy is no longer available (files are kept for {settings.DOCUMENT_RETENTION_HOURS} hours)."
            )
        return Explanation("Completed", "ok", details)

    if status == PrintRequest.STATUS_FAILED:
        details = []
        if job is not None:
            where = f" on {job.printer.printer_name}" if job.printer_id else ""
            reason = (job.failure_reason or "no reason given").rstrip(".")
            details.append(f"Printing failed{where} at {_when(job.completed_at)}: {reason}.")
        from . import settlement  # noqa: PLC0415

        if job is not None and job.job_status == PrintJob.STATUS_FAILED:
            details.append(f"{job.pages_printed} of {job.total_pages} page(s) were printed before the failure.")
        partial = settlement.is_partial(print_request)
        if partial:
            payment = settlement.confirmed_payment(print_request)
            details.append(
                f"The customer is charged {payment.amount_to_capture} {payment.currency} for the printed pages; "
                f"the remaining {payment.amount - payment.amount_to_capture} {payment.currency} of the hold is released. "
                "The customer can print the remaining pages as a new request, so the job is not printed again here."
            )
            return Explanation("Printing failed", "bad", details, can_retry=False)
        can_retry = bool(job and job.job_status == PrintJob.STATUS_FAILED and print_request.document.has_file())
        details.append(
            "The customer has paid, so the job can be printed again once the problem is fixed."
            if can_retry
            else "The file has already been deleted by the retention policy, so the job cannot be printed again."
        )
        return Explanation("Printing failed", "bad", details, can_retry=can_retry)

    if status == PrintRequest.STATUS_CANCELLED:
        event = (
            AuditLog.objects.filter(print_request=print_request, description__iregex=r"cancel|expire")
            .order_by("-event_timestamp", "-id")
            .first()
        )
        return Explanation(
            "Cancelled",
            "neutral",
            [event.description if event else "The request was cancelled before it was paid."],
        )

    return Explanation(print_request.get_status_display(), "neutral")
