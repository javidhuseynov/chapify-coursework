import json
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login, update_session_auth_hash
from django.utils.http import url_has_allowed_host_and_scheme
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView, LogoutView
from django.core.paginator import Paginator
from django.db.models import Count, Q, Sum
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_GET, require_POST
from rest_framework.decorators import api_view, parser_classes, permission_classes
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from urllib.parse import urlencode

from django.urls import reverse

from . import (
    api_tokens,
    organizations,
    page_ranges,
    payments,
    pricing,
    request_details,
    services,
    settlement,
    stations,
    two_factor,
)
from .forms import (
    AddPrinterForm,
    DocumentUploadForm,
    OrganizationForm,
    PrintSettingsForm,
    RegisterForm,
    ScanRequestForm,
)
from .models import (
    COUNTRY_CHOICES,
    AuditLog,
    Document,
    LoginChallenge,
    Organization,
    PaymentTransaction,
    Printer,
    PrintJob,
    PrintRequest,
    PrintSettings,
    Profile,
    ScanRequest,
)
from . import rate_limits
from .login_protection import ThrottledAuthenticationForm, client_ip, is_locked, lockout_message
from .permissions import IsChapifyAdmin, chapify_admin_required, is_chapify_admin
from .validators import MAX_DOCUMENT_PAGES, MAX_DOCUMENT_SIZE
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema

from .serializers import (
    AdminSummarySerializer,
    AuditLogSerializer,
    ConflictSerializer,
    CreatePrintRequestResponseSerializer,
    CreatePrintRequestSerializer,
    CreateScanRequestSerializer,
    ErrorSerializer,
    PaymentStartSerializer,
    PaymentTransactionSerializer,
    PrintJobSerializer,
    PrintRequestSerializer,
    PrinterSerializer,
    ScanRequestSerializer,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Statuses a request can actually have (the remaining codes are design-time states).
USER_STATUS_CHOICES = [
    (value, label) for value, label in PrintRequest.STATUS_CHOICES
    if value in (
        PrintRequest.STATUS_AWAITING_PAYMENT,
        PrintRequest.STATUS_PAYMENT_REJECTED,
        PrintRequest.STATUS_PAYMENT_CONFIRMED,
        PrintRequest.STATUS_COMPLETED,
        PrintRequest.STATUS_FAILED,
        PrintRequest.STATUS_CANCELLED,
    )
]


def get_user_print_request_or_404(request, request_id):
    """Object-level access control: users only ever see their own requests."""
    return get_object_or_404(
        PrintRequest.objects.select_related("document", "settings"),
        id=request_id,
        user=request.user,
    )


def get_user_document_or_404(request, document_id):
    return get_object_or_404(Document, id=document_id, user=request.user)


def filter_print_requests(queryset, params, include_username=False):
    status_filter = params.get("status", "").strip()
    search_query = params.get("q", "").strip()

    if status_filter:
        queryset = queryset.filter(status=status_filter)

    if search_query:
        query_filter = Q(document__file_name__icontains=search_query)

        if include_username:
            query_filter |= Q(user__username__icontains=search_query)

        if search_query.isdigit():
            query_filter |= Q(id=int(search_query))

        queryset = queryset.filter(query_filter)

    return queryset, status_filter, search_query


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------

def home(request):
    """Front door: visitors see the login page; after login the role decides."""
    if not request.user.is_authenticated:
        return redirect("login")

    if is_chapify_admin(request.user):
        return redirect("admin_dashboard")

    own_requests = PrintRequest.objects.filter(user=request.user).select_related("document", "settings")
    month_start = timezone.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    completed_this_month = own_requests.filter(
        status=PrintRequest.STATUS_COMPLETED,
        updated_at__gte=month_start,
    )

    return render(
        request,
        "printing/home.html",
        {
            "active_requests": own_requests.filter(
                status__in=[
                    PrintRequest.STATUS_AWAITING_PAYMENT,
                    PrintRequest.STATUS_PAYMENT_REJECTED,
                    PrintRequest.STATUS_PAYMENT_CONFIRMED,
                    PrintRequest.STATUS_FAILED,
                ]
            ).order_by("-updated_at"),
            "recent_requests": own_requests.filter(
                status__in=[PrintRequest.STATUS_COMPLETED, PrintRequest.STATUS_CANCELLED]
            ).order_by("-updated_at")[:5],
            "pages_this_month": sum(
                item.document_pages * item.settings.copies
                for item in completed_this_month
                if item.prints_copies
            ),
            "open_scans": ScanRequest.objects.filter(
                user=request.user,
                status=ScanRequest.STATUS_WAITING,
            ).select_related("printer"),
            "scans_to_finish": ScanRequest.objects.filter(
                user=request.user,
                status=ScanRequest.STATUS_SCANNED,
                document__printrequest__isnull=True,
                scanned_at__gte=timezone.now() - timedelta(hours=settings.DOCUMENT_RETENTION_HOURS),
            ).select_related("printer", "document"),
            "spent_this_month": money(PaymentTransaction.objects.filter(
                print_request__user=request.user,
                payment_status=PaymentTransaction.STATUS_CONFIRMED,
                payment_date__gte=month_start,
            ).aggregate(total=Sum("amount"))["total"]),
            "total_requests": own_requests.count(),
        },
    )


def money(value):
    """Sums of DecimalFields come back without cents on SQLite (Decimal('4')); show 4.00."""
    return (value or Decimal("0")).quantize(Decimal("0.01"))


def paginate(request, queryset, per_page=20):
    return Paginator(queryset, per_page).get_page(request.GET.get("page"))


def pricing_context(document, form=None):
    """Coefficients for the live price estimate on the settings pages.

    ``pages`` is the page count of the whole document; the script works out
    how many of them are selected. ``scan_pages`` is 0 for uploaded documents.
    """
    scan_pages = document.page_count if document.is_scan else 0
    data = {
        "pages": document.page_count,
        "scan_pages": scan_pages,
        "scan_price": float(pricing.SCAN_PAGE_PRICE),
        "base": float(pricing.BASE_PAGE_PRICE),
        "color": {key: float(value) for key, value in pricing.COLOR_COEFFICIENTS.items()},
        "paper": {key: float(value) for key, value in pricing.PAPER_COEFFICIENTS.items()},
        "duplex": {key: float(value) for key, value in pricing.DUPLEX_COEFFICIENTS.items()},
    }
    estimate = None
    values = form.initial if form is not None and not form.is_bound else {}
    try:
        _, selected = page_ranges.normalise_page_range(values.get("page_range", ""), document.page_count)
        _, _, estimate = pricing.calculate_request_price(
            selected,
            int(values.get("copies", 1)),
            values.get("color_mode", "BW"),
            values.get("paper_format", "A4"),
            values.get("duplex_mode", "ONE_SIDED"),
            scanned_pages=scan_pages,
            print_copies=values.get("output", PrintRequest.OUTPUT_PRINT) != PrintRequest.OUTPUT_DIGITAL,
        )
    except (ValueError, TypeError):
        estimate = None
    return {"pricing_data": data, "estimate": estimate}


def settings_form(document, user, data=None, initial=None):
    printers = list(organizations.printers_for(user))

    if initial is None and data is None:
        # Suggest a printer: for a scan the printer that scanned it, otherwise
        # the printer of the user's last request (if the user may still use it).
        usable = {printer.pk for printer in printers}
        scan = getattr(document, "scan_request", None) if document.is_scan else None
        last = (
            PrintRequest.objects.filter(user=user, printer__isnull=False)
            .order_by("-created_at").values_list("printer_id", flat=True).first()
        )
        suggested = scan.printer_id if scan is not None and scan.printer_id else last
        initial = {"printer": suggested} if suggested in usable else {}

    return PrintSettingsForm(
        data, initial=initial, page_count=document.page_count, is_scan=document.is_scan, printers=printers
    )


def format_page_price(value):
    """0.090 -> 0.09, 0.162 -> 0.162 (page prices can have three decimals)."""
    text = f"{value:.3f}"
    return text[:-1] if text.endswith("0") else text


@login_required
def help_page(request):
    prices = []
    for paper, paper_label in PrintSettings.PAPER_CHOICES:
        prices.append(
            {
                "paper": paper_label,
                "prices": [
                    format_page_price(pricing.calculate_page_price(color, paper, duplex))
                    for color, duplex in (
                        ("BW", "ONE_SIDED"),
                        ("BW", "DOUBLE_SIDED"),
                        ("COLOR", "ONE_SIDED"),
                        ("COLOR", "DOUBLE_SIDED"),
                    )
                ],
            }
        )

    return render(
        request,
        "printing/help.html",
        {
            "price_rows": prices,
            "example_price": pricing.calculate_total_price(10, 2, "COLOR", "A4", "ONE_SIDED"),
            "scan_price": pricing.SCAN_PAGE_PRICE,
            "scan_example": pricing.calculate_request_price(4, 2, "BW", "A4", "ONE_SIDED", scanned_pages=4)[2],
            "scan_wait_minutes": settings.SCAN_WAIT_MINUTES,
            "max_size_mb": MAX_DOCUMENT_SIZE // (1024 * 1024),
            "max_pages": MAX_DOCUMENT_PAGES,
            "retention_hours": settings.DOCUMENT_RETENTION_HOURS,
            "login_limit": settings.LOGIN_FAILURE_LIMIT,
            "lockout_minutes": settings.LOGIN_LOCKOUT_SECONDS // 60,
        },
    )


@login_required
def account(request):
    if request.method == "POST":
        password_form = PasswordChangeForm(request.user, request.POST)

        if password_form.is_valid():
            user = password_form.save()
            update_session_auth_hash(request, user)  # stay logged in on this device
            services.audit(
                AuditLog.EVENT_USER_MANAGED,
                f"User {user.username} changed their password.",
                user=user,
            )
            revoked = api_tokens.revoke_all_tokens(user, user, "password changed")
            messages.success(
                request,
                "Your password has been changed."
                + (f" {revoked} signed-in app(s) were logged out." if revoked else ""),
            )
            return redirect("account")
    else:
        password_form = PasswordChangeForm(request.user)

    member_of = organizations.user_organization(request.user)
    matching = organizations.organization_for_email(request.user.email)

    return render(
        request,
        "printing/account.html",
        {
            "password_form": password_form,
            "api_tokens": api_tokens.active_tokens(request.user),
            "member_of": member_of,
            "matching_organization": matching if matching != member_of else None,
            "joined_at": request.user.profile.organization_joined_at if member_of else None,
        },
    )


def _confirmation_link(request):
    return lambda token: request.build_absolute_uri(reverse("account_confirm_organization", args=[token]))


def send_organization_confirmation(request, user):
    """Email a membership link if the user's address belongs to an organisation."""
    organization = organizations.organization_for_email(user.email)

    if organization is None or organizations.user_organization(user) == organization:
        return None

    organizations.send_membership_email(user, organization, _confirmation_link(request))
    return organization


@login_required
@require_POST
def account_request_organization(request):
    if not rate_limits.hit("org-confirmation", str(request.user.pk), 5, 60 * 60):
        messages.error(request, "Too many confirmation emails. Please try again later.")
        return redirect("account")

    organization = send_organization_confirmation(request, request.user)

    if organization is None:
        messages.error(request, "Your email address does not belong to an organisation in Chapify.")
    else:
        messages.success(
            request, f"We sent a confirmation link to {request.user.email}. Open it to join {organization.name}."
        )

    return redirect("account")


@login_required
@require_GET
def account_confirm_organization(request, token):
    try:
        organization = organizations.confirm_membership(request.user, token)
    except organizations.OrganizationError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, f"You are now a member of {organization.name} and can use its printers.")

    return redirect("account")


@login_required
@require_POST
def account_leave_organization(request):
    try:
        name = organizations.leave_organization(request.user, request.user)
    except organizations.OrganizationError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, f"You left {name}. You can still use all public printers.")

    return redirect("account")


@login_required
@require_POST
def account_revoke_token(request, token_id):
    token = get_object_or_404(api_tokens.active_tokens(request.user), pk=token_id)
    api_tokens.revoke_token(token, request.user, "revoked by the user on the Account page")
    messages.success(request, f"'{token.name}' has been logged out.")
    return redirect("account")


def register(request):
    if request.user.is_authenticated:
        return redirect("home")

    if request.method == "POST":
        ip = client_ip(request)

        if not rate_limits.hit(
            "register",
            ip,
            settings.REGISTRATION_LIMIT_PER_IP,
            settings.REGISTRATION_LIMIT_WINDOW_SECONDS,
        ):
            services.audit(
                AuditLog.EVENT_REGISTRATION_REFUSED,
                f"Registration refused: too many attempts from {ip}.",
            )
            messages.error(request, "Too many registration attempts from your network. Please try again later.")
            return render(request, "printing/register.html", {"form": RegisterForm()}, status=429)

        form = RegisterForm(request.POST)

        if form.is_valid():
            user = form.save()  # the Profile is created by printing.signals
            services.audit(
                AuditLog.EVENT_ACCOUNT_REGISTERED,
                f"New account registered: {user.username}",
                user=user,
            )
            # The first login code also confirms that the email address is the user's.
            if not _start_two_factor(request, user, "django.contrib.auth.backends.ModelBackend"):
                return redirect("login")
            organization = send_organization_confirmation(request, user)

            messages.success(request, "Your account was created. Enter the code we emailed you to finish.")
            if organization is not None:
                messages.info(
                    request,
                    f"Your address belongs to {organization.name}. After logging in, open the link we sent "
                    f"to {user.email} to use its printers. Public printers can be used right away.",
                )

            return redirect("login_verify")

        if form.bot_suspected:
            services.audit(
                AuditLog.EVENT_REGISTRATION_REFUSED,
                f"Registration refused by bot protection (honeypot or fill time) from {ip}.",
            )
    else:
        form = RegisterForm()

    return render(request, "printing/register.html", {"form": form})


TWO_FACTOR_SESSION_KEY = "chapify_two_factor"


def _start_two_factor(request, user, backend, next_url=""):
    """Password accepted: email a login code and remember the pending login.

    The user is NOT logged in yet; the session only holds the challenge id.
    Returns False (with an error message) if the code could not be sent.
    """
    try:
        challenge = two_factor.send_code(user, LoginChallenge.PURPOSE_WEB, ip=client_ip(request))
    except two_factor.TwoFactorError as error:
        messages.error(request, str(error))
        return False

    request.session.cycle_key()
    request.session[TWO_FACTOR_SESSION_KEY] = {
        "challenge": challenge.public_id,
        "backend": backend,
        "next": next_url,
    }
    return True


class ChapifyLoginView(LoginView):
    """Step 1 of 2: username and password. Step 2 (login_verify) asks for the emailed code."""

    template_name = "printing/login.html"
    form_class = ThrottledAuthenticationForm  # locks out after repeated failures
    redirect_authenticated_user = True

    def form_valid(self, form):
        user = form.get_user()
        next_url = self.get_redirect_url()
        if not _start_two_factor(self.request, user, user.backend, next_url):
            return self.form_invalid(form)
        return redirect("login_verify")


def _pending_two_factor(request):
    pending = request.session.get(TWO_FACTOR_SESSION_KEY) or {}
    challenge = two_factor.open_challenge(pending.get("challenge"), LoginChallenge.PURPOSE_WEB)
    return pending, challenge


def login_verify(request):
    """Step 2 of 2: the 6-digit code from the email."""
    if request.user.is_authenticated:
        return redirect("home")

    pending, challenge = _pending_two_factor(request)
    if challenge is None:
        messages.error(request, "Please log in first.")
        return redirect("login")

    error = None
    if request.method == "POST":
        ip = client_ip(request)
        if is_locked(challenge.user.username, ip):
            request.session.pop(TWO_FACTOR_SESSION_KEY, None)
            messages.error(request, lockout_message())
            return redirect("login")
        try:
            user = two_factor.check_code(challenge, request.POST.get("code", ""), ip=ip)
        except two_factor.TwoFactorError as problem:
            challenge.refresh_from_db()
            if challenge.used_at or challenge.cancelled_at or challenge.expires_at <= timezone.now() or (
                challenge.failed_attempts >= settings.LOGIN_CODE_MAX_ATTEMPTS
            ):
                request.session.pop(TWO_FACTOR_SESSION_KEY, None)
                messages.error(request, str(problem))
                return redirect("login")
            error = str(problem)
        else:
            request.session.pop(TWO_FACTOR_SESSION_KEY, None)
            login(request, user, backend=pending.get("backend"))  # LOGIN_SUCCESS is logged by printing.signals
            next_url = pending.get("next") or ""
            if next_url and url_has_allowed_host_and_scheme(
                next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
            ):
                return redirect(next_url)
            return redirect(settings.LOGIN_REDIRECT_URL)

    return render(
        request,
        "printing/login_verify.html",
        {
            "email": two_factor.mask_email(challenge.email),
            "minutes": settings.LOGIN_CODE_TTL_MINUTES,
            "error": error,
            "demo_account": two_factor.uses_demo_code(challenge.user),
        },
        status=400 if error else 200,
    )


@require_POST
def login_resend_code(request):
    pending, challenge = _pending_two_factor(request)
    if challenge is None or request.user.is_authenticated:
        return redirect("login")

    if not _start_two_factor(request, challenge.user, pending.get("backend"), pending.get("next") or ""):
        return redirect("login_verify")
    messages.success(request, "We sent you a new code. Earlier codes no longer work.")
    return redirect("login_verify")


def admin_login_redirect(request):
    """Django's own admin login would skip the emailed code, so it uses Chapify's login."""
    next_url = request.GET.get("next") or reverse("admin:index")
    return redirect(f"{reverse('login')}?{urlencode({'next': next_url})}")


class ChapifyLogoutView(LogoutView):
    pass


# ---------------------------------------------------------------------------
# User workflow (web)
# ---------------------------------------------------------------------------

@login_required
def upload_document(request):
    if request.method == "POST":
        form = DocumentUploadForm(request.POST, request.FILES)

        if form.is_valid():
            document = services.store_uploaded_document(
                request.user,
                form.cleaned_data["file"],
                page_count=form.page_count,
            )
            return redirect("print_settings", document_id=document.id)
    else:
        form = DocumentUploadForm()

    return render(request, "printing/upload_document.html", {"form": form})


@login_required
def print_settings(request, document_id):
    document = get_user_document_or_404(request, document_id)

    try:
        services.ensure_document_can_be_used(document)
    except services.WorkflowError as error:
        messages.error(request, str(error))
        existing = PrintRequest.objects.filter(document=document, user=request.user).first()
        if existing:
            return redirect("request_status", request_id=existing.id)
        return redirect("upload_document")

    if request.method == "POST":
        form = settings_form(document, request.user, request.POST)

        if form.is_valid():
            try:
                print_request = services.create_print_request(
                    request.user,
                    document,
                    services.PrintOptions.from_cleaned_data(form.cleaned_data),
                )
            except services.WorkflowError as error:
                messages.error(request, str(error))
                return redirect("request_history")

            return redirect("payment", request_id=print_request.id)
    else:
        form = settings_form(document, request.user)

    return render(
        request,
        "printing/print_settings.html",
        {"form": form, "document": document, **pricing_context(document, form)},
    )


@login_required
@require_GET
@xframe_options_sameorigin
def document_preview(request, document_id):
    """The owner's own PDF, shown inline next to the settings (page selection).

    Only the owner can open it, and only while the file is kept. The PDF is
    shown by the browser's built-in viewer, framed by Chapify's own pages.
    """
    document = get_user_document_or_404(request, document_id)

    if not document.has_file():
        raise Http404("The file is no longer available.")

    response = FileResponse(document.file.open("rb"), content_type="application/pdf")
    response["Content-Disposition"] = "inline"
    response["Cache-Control"] = "private, no-store"
    # Allow framing by Chapify's own pages only (the global policy forbids all framing).
    response["Content-Security-Policy"] = "frame-ancestors 'self'"
    return response


@login_required
def payment(request, request_id):
    print_request = get_user_print_request_or_404(request, request_id)

    if not print_request.is_open:
        return redirect("request_status", request_id=print_request.id)

    if request.method == "POST":
        try:
            payment_attempt = services.initiate_payment(print_request, request.user)
            checkout_url = payments.start_checkout(request, payment_attempt)
        except services.WorkflowError as error:
            messages.error(request, str(error))
            return redirect("payment", request_id=print_request.id)

        return redirect(checkout_url)

    return render(
        request,
        "printing/payment.html",
        {
            "print_request": print_request,
            "last_payment": print_request.latest_payment(),
            "printer_problem": services.request_printer_problem(print_request),
        },
    )


@login_required
@require_GET
def payment_return(request):
    """The payer comes back from the gateway's checkout page.

    The URL only says which payment to look at. The result is read from the
    gateway's API (server to server), never taken from the URL.
    """
    reference = request.GET.get("payment", "")

    if request.GET.get("cancelled"):
        payment_attempt = PaymentTransaction.objects.filter(
            reference=reference if services.is_uuid(reference) else None,
            print_request__user=request.user,
        ).first()
        messages.info(request, "Payment cancelled. You have not been charged.")
        if payment_attempt is None:
            return redirect("request_history")
        return redirect("payment", request_id=payment_attempt.print_request_id)

    try:
        payment_attempt, outcome = payments.confirm_on_return(reference, request.GET.get("session_id", ""))
    except payments.GatewayUnavailable as error:
        messages.warning(request, f"{error} Your payment status will update automatically.")
        return redirect("request_history")
    except services.WorkflowError as error:
        messages.error(request, str(error))
        return redirect("request_history")

    if payment_attempt.print_request.user_id != request.user.id:
        return redirect("request_history")

    payment_attempt.refresh_from_db()
    if payment_attempt.payment_status == PaymentTransaction.STATUS_CONFIRMED:
        messages.success(request, "Payment confirmed by the payment service. Your print job is in the queue.")
    elif payment_attempt.payment_status == PaymentTransaction.STATUS_REJECTED:
        messages.warning(request, "The payment was declined. You can try again or cancel the request.")
    else:
        messages.info(request, "The payment service has not confirmed the payment yet. This page updates when it does.")

    return redirect("request_status", request_id=payment_attempt.print_request_id)


@csrf_exempt
@require_POST
def payment_webhook(request):
    """Server-to-server notification from the payment gateway (webhook).

    Authenticated by the HMAC signature in the request header (not by a
    session), so CSRF protection does not apply.
    """
    try:
        outcome = payments.handle_webhook(request.body, request.headers)
    except services.WorkflowError as error:
        return JsonResponse({"received": False, "detail": str(error)}, status=400)

    if outcome is None:
        return JsonResponse({"received": True, "result": "ignored"})

    return JsonResponse(
        {
            "received": True,
            "result": outcome.result,
            "payment_reference": str(outcome.payment.reference),
            "payment_status": outcome.payment.payment_status,
        }
    )


@login_required
def request_status(request, request_id):
    print_request = get_user_print_request_or_404(request, request_id)
    payment_attempts = list(print_request.payments.order_by("payment_date", "id"))
    print_job = PrintJob.objects.filter(print_request=print_request).select_related("printer").first()
    confirmed = settlement.confirmed_payment(print_request)
    counts = services.remaining_pages(print_request)
    remainder = services.remainder_request(print_request)
    can_print_rest = (
        remainder is None and counts is not None and counts[1] > 0 and settlement.is_partial(print_request)
        and print_request.document.has_file()
    )
    rest_price = None
    if can_print_rest:
        rest_price = settlement.price_of_pages(print_request, counts[1])

    return render(
        request,
        "printing/request_status.html",
        {
            "print_request": print_request,
            "payment_transaction": payment_attempts[-1] if payment_attempts else None,
            "payment_attempts": payment_attempts,
            "money_summary": settlement.describe(confirmed),
            "pages_printed": counts[0] if counts else None,
            "pages_left": counts[1] if counts else None,
            "can_print_rest": can_print_rest,
            "rest_price": rest_price,
            "remainder": remainder,
            "remainder_of": print_request.remainder_of,
            "print_job": print_job,
            "timeline": build_timeline(print_request, payment_attempts, print_job),
            "status_explanation": status_explanation(print_request),
            "page_selection": page_ranges.describe_page_range(
                print_request.settings.page_range, print_request.document.page_count or print_request.document_pages
            ),
            "retention_hours": settings.DOCUMENT_RETENTION_HOURS,
        },
    )


STATUS_EXPLANATIONS = {
    PrintRequest.STATUS_AWAITING_PAYMENT: "Waiting for your payment. Printing starts as soon as it is confirmed.",
    PrintRequest.STATUS_PAYMENT_REJECTED: "The payment was declined. You can try again or change the settings.",
    PrintRequest.STATUS_PAYMENT_CONFIRMED: "Paid. Your document is in the print queue.",
    PrintRequest.STATUS_COMPLETED: "Printed. Collect your pages from the printer shown below.",
    PrintRequest.STATUS_FAILED: "The printer had a problem. You pay only for the pages that were printed.",
    PrintRequest.STATUS_CANCELLED: "This request was cancelled and the file has been deleted.",
}


@login_required
@require_POST
def print_remaining_pages(request, request_id):
    """After a jam: a new request for the pages that were not printed, then its payment."""
    print_request = get_user_print_request_or_404(request, request_id)
    try:
        new_request = services.create_remainder_request(print_request, request.user)
    except services.WorkflowError as error:
        messages.error(request, str(error))
        return redirect("request_status", request_id=print_request.id)

    if new_request.is_open:
        return redirect("payment", request_id=new_request.id)
    return redirect("request_status", request_id=new_request.id)


def status_explanation(print_request):
    if print_request.output == PrintRequest.OUTPUT_DIGITAL:
        if print_request.status == PrintRequest.STATUS_COMPLETED:
            if print_request.document.has_file():
                return "Paid. Your digital copy is ready to download."
            return "Paid. The digital copy has been deleted after the retention period."
        if print_request.status == PrintRequest.STATUS_AWAITING_PAYMENT:
            return "Waiting for your payment. The digital copy can be downloaded as soon as it is confirmed."
    return STATUS_EXPLANATIONS.get(print_request.status, "")


def build_timeline(print_request, payment_attempts, print_job):
    """User-facing history of one request, built from its records (oldest first)."""
    events = []
    scan = getattr(print_request.document, "scan_request", None) if print_request.document.is_scan else None
    if scan is not None and scan.scanned_at:
        where = f" at {scan.printer.printer_name}" if scan.printer else ""
        events.append({"what": f"Paper document scanned{where}", "when": scan.scanned_at, "state": "done"})
    events.append({"what": "Request created", "when": print_request.created_at, "state": "done"})

    for attempt in payment_attempts:
        label = {
            PaymentTransaction.STATUS_INITIATED: "Payment started",
            PaymentTransaction.STATUS_CONFIRMED: "Payment confirmed",
            PaymentTransaction.STATUS_REJECTED: "Payment declined",
            PaymentTransaction.STATUS_CANCELLED: "Payment not completed",
        }[attempt.payment_status]
        state = "failed" if attempt.payment_status == PaymentTransaction.STATUS_REJECTED else "done"
        events.append({"what": f"{label} ({attempt.amount} {attempt.currency})", "when": attempt.payment_date, "state": state})

    if print_job:
        events.append({"what": "Added to the print queue", "when": print_job.created_at, "state": "done"})
        if print_job.started_at:
            events.append({"what": "Printing started", "when": print_job.started_at, "state": "done"})
        if print_job.job_status == PrintJob.STATUS_COMPLETED:
            events.append({"what": "Printed", "when": print_job.completed_at, "state": "done"})
        elif print_job.job_status == PrintJob.STATUS_FAILED:
            events.append({
                "what": "Printing failed",
                "when": print_job.completed_at,
                "state": "failed",
                "detail": print_job.failure_reason,
            })

    if print_request.output == PrintRequest.OUTPUT_DIGITAL and print_request.status == PrintRequest.STATUS_COMPLETED:
        events.append({"what": "Digital copy ready", "when": print_request.updated_at, "state": "done"})

    if print_request.status == PrintRequest.STATUS_CANCELLED:
        events.append({"what": "Request cancelled", "when": print_request.updated_at, "state": "done"})

    next_step = {
        PrintRequest.STATUS_AWAITING_PAYMENT: "Waiting for payment",
        PrintRequest.STATUS_PAYMENT_REJECTED: "Waiting for a new payment",
        PrintRequest.STATUS_PAYMENT_CONFIRMED: "Printing" if print_job and print_job.started_at else "Waiting for a printer",
    }.get(print_request.status)
    if next_step:
        events.append({"what": next_step, "when": None, "state": "current"})

    return events


@login_required
def request_history(request):
    print_requests = (
        PrintRequest.objects
        .filter(user=request.user)
        .select_related("document", "settings")
        .order_by("-created_at")
    )
    print_requests, status_filter, search_query = filter_print_requests(print_requests, request.GET)

    return render(
        request,
        "printing/request_history.html",
        {
            "page_obj": paginate(request, print_requests, per_page=15),
            "status_choices": USER_STATUS_CHOICES,
            "selected_status": status_filter,
            "search_query": search_query,
        },
    )


@login_required
def edit_print_request(request, request_id):
    print_request = get_user_print_request_or_404(request, request_id)

    if not print_request.is_open:
        return redirect("request_status", request_id=print_request.id)

    document = print_request.document

    if request.method == "POST":
        form = settings_form(document, request.user, request.POST)

        if form.is_valid():
            try:
                services.update_print_request(
                    print_request,
                    services.PrintOptions.from_cleaned_data(form.cleaned_data),
                    request.user,
                )
            except services.WorkflowError as error:
                messages.error(request, str(error))
                return redirect("request_status", request_id=print_request.id)

            return redirect("payment", request_id=print_request.id)
    else:
        form = settings_form(document, request.user, initial=PrintSettingsForm.initial_for(print_request))

    return render(
        request,
        "printing/edit_print_request.html",
        {
            "form": form,
            "print_request": print_request,
            "document": document,
            **pricing_context(document, form),
        },
    )


@login_required
def cancel_print_request(request, request_id):
    print_request = get_user_print_request_or_404(request, request_id)

    if not print_request.is_open:
        return redirect("request_status", request_id=print_request.id)

    if request.method == "POST":
        try:
            services.cancel_print_request(print_request, request.user)
        except services.WorkflowError as error:
            messages.error(request, str(error))
            return redirect("request_status", request_id=print_request.id)

        messages.success(request, f"Print request #{print_request.id} was cancelled.")
        return redirect("request_history")

    return render(request, "printing/cancel_print_request.html", {"print_request": print_request})


@login_required
@require_GET
def download_digital_copy(request, request_id):
    print_request = get_user_print_request_or_404(request, request_id)

    try:
        file_name, content = services.digital_copy(print_request, request.user)
    except services.WorkflowError as error:
        messages.error(request, str(error))
        return redirect("request_status", request_id=print_request.id)

    return pdf_attachment(file_name, content)


def pdf_attachment(file_name, content):
    response = HttpResponse(content, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{file_name}"'
    response["Cache-Control"] = "private, no-store"
    return response


# ---------------------------------------------------------------------------
# Scanning (web)
# ---------------------------------------------------------------------------

@login_required
def scan_start(request):
    """Choose the printer where the paper document will be scanned."""
    scanners = list(services.scanners(request.user))

    if request.method == "POST":
        form = ScanRequestForm(request.POST, scanners=scanners)

        if form.is_valid():
            try:
                scan = services.create_scan_request(request.user, form.cleaned_data["printer"])
            except services.WorkflowError as error:
                messages.error(request, str(error))
            else:
                return redirect("scan_status", scan_id=scan.id)
    else:
        form = ScanRequestForm(scanners=scanners)

    return render(
        request,
        "printing/scan_start.html",
        {
            "form": form,
            "has_scanners": bool(scanners),
            "scan_price": pricing.SCAN_PAGE_PRICE,
            "wait_minutes": settings.SCAN_WAIT_MINUTES,
            "waiting_scans": ScanRequest.objects.filter(
                user=request.user, status=ScanRequest.STATUS_WAITING
            ).select_related("printer"),
        },
    )


@login_required
def scan_status(request, scan_id):
    scan = get_object_or_404(ScanRequest.objects.select_related("printer", "document"), pk=scan_id, user=request.user)

    if request.method == "POST":
        try:
            services.cancel_scan_request(scan, request.user)
        except services.WorkflowError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, f"Scan #{scan.id} was cancelled.")
            return redirect("home")
        return redirect("scan_status", scan_id=scan.id)

    if scan.status == ScanRequest.STATUS_SCANNED and scan.document_id:
        existing = PrintRequest.objects.filter(document_id=scan.document_id).first()
        if existing:
            return redirect("request_status", request_id=existing.id)
        if scan.document.has_file():
            messages.success(request, f"Your document was scanned: {scan.document.page_count} page(s).")
            return redirect("print_settings", document_id=scan.document_id)

    return render(
        request,
        "printing/scan_status.html",
        {"scan": scan, "wait_minutes": settings.SCAN_WAIT_MINUTES},
    )


# ---------------------------------------------------------------------------
# Administrator pages (web)
# ---------------------------------------------------------------------------

@chapify_admin_required
def admin_report(request):
    confirmed_payments = PaymentTransaction.objects.filter(
        payment_status=PaymentTransaction.STATUS_CONFIRMED
    )
    completed = PrintRequest.objects.filter(status=PrintRequest.STATUS_COMPLETED).select_related("settings")

    def breakdown(queryset, field, labels=None, empty=""):
        return [
            {
                "code": row[field],
                "label": (labels or {}).get(row[field], row[field] or empty) if labels is not None or empty else None,
                "total": row["total"],
            }
            for row in queryset.values(field).annotate(total=Count("id")).order_by("-total")
        ]

    return render(
        request,
        "printing/admin_report.html",
        {
            "total_requests": PrintRequest.objects.count(),
            "confirmed_payments_count": confirmed_payments.count(),
            "rejected_payments_count": PaymentTransaction.objects.filter(
                payment_status=PaymentTransaction.STATUS_REJECTED
            ).count(),
            "total_confirmed_amount": money(confirmed_payments.aggregate(total=Sum("amount"))["total"]),
            "printed_pages": sum(item.document_pages * item.settings.copies for item in completed),
            "breakdowns": [
                {"title": "Requests", "rows": breakdown(PrintRequest.objects, "status")},
                {"title": "Payments", "rows": breakdown(PaymentTransaction.objects, "payment_status")},
                {"title": "Print jobs", "rows": breakdown(PrintJob.objects, "job_status")},
                {"title": "Printers", "rows": breakdown(Printer.objects, "printer_status")},
                {"title": "Printers by country", "rows": breakdown(Printer.objects, "country", dict(COUNTRY_CHOICES))},
                {
                    "title": "Requests by customer type",
                    "rows": breakdown(
                        PrintRequest.objects, "user__profile__organization__name", empty="Regular customers"
                    ),
                },
            ],
        },
    )


@chapify_admin_required
def admin_dashboard(request):
    stations.expire_silent_stations()
    today_start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)

    return render(
        request,
        "printing/admin_dashboard.html",
        {
            "queued_jobs": PrintJob.objects.filter(job_status=PrintJob.STATUS_QUEUED).count(),
            "completed_today": PrintJob.objects.filter(
                job_status=PrintJob.STATUS_COMPLETED, completed_at__gte=today_start
            ).count(),
            "failed_jobs": PrintJob.objects.filter(job_status=PrintJob.STATUS_FAILED).count(),
            "revenue_today": money(PaymentTransaction.objects.filter(
                payment_status=PaymentTransaction.STATUS_CONFIRMED, payment_date__gte=today_start
            ).aggregate(total=Sum("amount"))["total"]),
            "open_requests": PrintRequest.objects.filter(status__in=PrintRequest.OPEN_STATUSES).count(),
            "waiting_scans": ScanRequest.objects.filter(status=ScanRequest.STATUS_WAITING).count(),
            "active_jobs": (
                PrintJob.objects
                .filter(job_status__in=[PrintJob.STATUS_QUEUED, PrintJob.STATUS_IN_PROGRESS])
                .select_related("print_request__user", "print_request__settings", "printer")
                .order_by("created_at")
            ),
            "failed_job_list": (
                PrintJob.objects
                .filter(job_status=PrintJob.STATUS_FAILED)
                .select_related("print_request__user", "printer")
                .order_by("-completed_at")[:10]
            ),
            "printers": Printer.objects.order_by("printer_name"),
            "recent_logs": AuditLog.objects.select_related("user").order_by("-event_timestamp")[:8],
        },
    )


@chapify_admin_required
def admin_requests(request):
    all_requests = (
        PrintRequest.objects
        .select_related("user", "document", "settings")
        .order_by("-created_at")
    )
    filtered, status_filter, search_query = filter_print_requests(all_requests, request.GET, include_username=True)

    return render(
        request,
        "printing/admin_requests.html",
        {
            "page_obj": paginate(request, filtered),
            "status_choices": USER_STATUS_CHOICES,
            "selected_status": status_filter,
            "search_query": search_query,
        },
    )


@chapify_admin_required
def admin_request_detail(request, request_id):
    """Everything about one request: where it stands and why, payments, print job, timeline."""
    print_request = get_object_or_404(
        PrintRequest.objects.select_related(
            "user__profile__organization", "document", "settings", "printer__organization"
        ),
        pk=request_id,
    )
    job = PrintJob.objects.filter(print_request=print_request).select_related("printer").order_by("-id").first()
    document = print_request.document
    scan = getattr(document, "scan_request", None) if document.is_scan else None

    return render(
        request,
        "printing/admin_request_detail.html",
        {
            "item": print_request,
            "job": job,
            "scan": scan,
            "explanation": request_details.explain(print_request, job),
            "payments": print_request.payments.order_by("payment_date", "id"),
            "events": AuditLog.objects.filter(print_request=print_request)
            .select_related("user")
            .order_by("event_timestamp", "id"),
            "customer_organization": organizations.user_organization(print_request.user),
        },
    )


@chapify_admin_required
def admin_audit(request):
    logs = AuditLog.objects.select_related("user").order_by("-event_timestamp", "-id")
    search_query = request.GET.get("q", "").strip()
    event_filter = request.GET.get("status", "").strip()

    if event_filter:
        logs = logs.filter(event_type=event_filter)

    if search_query:
        logs = logs.filter(Q(description__icontains=search_query) | Q(user__username__icontains=search_query))

    return render(
        request,
        "printing/admin_audit.html",
        {
            "page_obj": paginate(request, logs, per_page=50),
            "status_choices": AuditLog.EVENT_CHOICES,
            "selected_status": event_filter,
            "search_query": search_query,
        },
    )


USER_ACTIONS = {
    "block": ("status", Profile.STATUS_BLOCKED, "blocked"),
    "unblock": ("status", Profile.STATUS_ACTIVE, "unblocked"),
    "make_admin": ("role", Profile.ROLE_ADMIN, "is now an administrator"),
    "make_user": ("role", Profile.ROLE_USER, "is now a normal user"),
    "remove_organization": ("organization", None, "was removed from their organisation"),
}


@chapify_admin_required
def admin_users(request):
    """User account management (FR-13)."""
    users = (
        get_user_model().objects
        .select_related("profile")
        .annotate(request_count=Count("printrequest"))
        .order_by("username")
    )
    users = users.select_related("profile__organization")
    search_query = request.GET.get("q", "").strip()
    status_filter = request.GET.get("status", "").strip()
    organization_filter = request.GET.get("organization", "").strip()

    if search_query:
        users = users.filter(Q(username__icontains=search_query) | Q(email__icontains=search_query))

    if status_filter:
        users = users.filter(profile__account_status=status_filter)

    if organization_filter == "none":
        users = users.filter(profile__organization__isnull=True)
    elif organization_filter.isdigit():
        users = users.filter(profile__organization_id=int(organization_filter))

    return render(
        request,
        "printing/admin_users.html",
        {
            "page_obj": paginate(request, users, per_page=25),
            "search_query": search_query,
            "selected_status": status_filter,
            "status_choices": Profile.STATUS_CHOICES,
            "selected_organization": organization_filter,
            "organizations": Organization.objects.all(),
        },
    )


@chapify_admin_required
@require_POST
def admin_user_action(request, user_id):
    target = get_object_or_404(get_user_model(), pk=user_id)
    action = USER_ACTIONS.get(request.POST.get("action"))

    if action is None:
        messages.error(request, "Unknown action.")
        return redirect("admin_users")

    kind, value, label = action

    try:
        if kind == "status":
            services.set_account_status(target, value, request.user)
        elif kind == "organization":
            organizations.leave_organization(target, request.user)
        else:
            services.set_role(target, value, request.user)
    except (services.WorkflowError, organizations.OrganizationError) as error:
        messages.error(request, str(error))
    else:
        messages.success(request, f"{target.username} {label}.")

    return redirect("admin_users")


@chapify_admin_required
def admin_transactions(request):
    """Payment transaction records (FR-11)."""
    transactions = (
        PaymentTransaction.objects
        .select_related("print_request__user")
        .order_by("-payment_date", "-id")
    )
    search_query = request.GET.get("q", "").strip()
    status_filter = request.GET.get("status", "").strip()

    if status_filter:
        transactions = transactions.filter(payment_status=status_filter)

    if search_query:
        query_filter = (
            Q(print_request__user__username__icontains=search_query)
            | Q(gateway_reference__icontains=search_query)
        )
        if search_query.isdigit():
            query_filter |= Q(print_request_id=int(search_query))
        if services.is_uuid(search_query):
            query_filter |= Q(reference=search_query)
        transactions = transactions.filter(query_filter)

    return render(
        request,
        "printing/admin_transactions.html",
        {
            "page_obj": paginate(request, transactions, per_page=25),
            "confirmed_total": money(
                transactions.filter(payment_status=PaymentTransaction.STATUS_CONFIRMED)
                .aggregate(total=Sum("amount"))["total"]
            ),
            "search_query": search_query,
            "selected_status": status_filter,
            "status_choices": PaymentTransaction.STATUS_CHOICES,
        },
    )


@chapify_admin_required
def admin_printers(request):
    """Printer resources: add printers, choose who may use them, connect their print stations."""
    if request.method == "POST":
        form = AddPrinterForm(request.POST)

        if form.is_valid():
            data = form.cleaned_data
            try:
                printer = services.add_printer(
                    data["printer_name"],
                    data["location"],
                    request.user,
                    country=data["country"],
                    city=data["city"],
                    organization=data["organization"],
                )
            except services.WorkflowError as error:
                messages.error(request, str(error))
            else:
                messages.success(request, f"Printer {printer.printer_name} added.")
            return redirect("admin_printers")

        messages.error(request, "The printer was not added: " + " ".join(
            f"{form.fields[name].label or name}: {' '.join(errors)}" for name, errors in form.errors.items()
        ))
        return redirect("admin_printers")

    stations.expire_silent_stations()
    printers = (
        Printer.objects
        .select_related("organization")
        .annotate(
            job_count=Count("printjob", distinct=True),
            waiting_scan_count=Count(
                "scan_requests", filter=Q(scan_requests__status=ScanRequest.STATUS_WAITING), distinct=True
            ),
        )
        .order_by("country", "city", "printer_name")
    )
    filtered, country_filter, owner_filter = _printer_filters(request.GET)
    printers = printers.filter(pk__in=filtered.values("pk"))

    printers = list(printers)
    now = timezone.now()
    for printer in printers:
        printer.station_connected = stations.is_connected(printer, now)
        printer.run_by_hub = printer.station_connected and printer.station_info.startswith("Chapify Printer Hub")
        printer.seen_recently = (
            printer.station_last_seen_at is not None
            and (now - printer.station_last_seen_at).total_seconds() < 60
        )

    return render(
        request,
        "printing/admin_printers.html",
        {
            "printers": printers,
            "add_form": AddPrinterForm(),
            "countries": COUNTRY_CHOICES,
            "organizations": Organization.objects.all(),
            "selected_country": country_filter,
            "selected_owner": owner_filter,
            "on_count": sum(1 for printer in printers if printer.is_on),
        },
    )


def _printer_filters(params):
    """The country / owner filter of the Printers page, applied to a queryset."""
    country = (params.get("country") or "").strip()
    owner = (params.get("owner") or "").strip()
    printers = Printer.objects.all()

    if country in dict(COUNTRY_CHOICES):
        printers = printers.filter(country=country)

    if owner == "public":
        printers = printers.filter(organization__isnull=True)
    elif owner.isdigit():
        printers = printers.filter(organization_id=int(owner))

    return printers, country, owner


def _back_to_printers(country, owner):
    query = urlencode({key: value for key, value in (("country", country), ("owner", owner)) if value})
    return redirect(reverse("admin_printers") + (f"?{query}" if query else ""))


@chapify_admin_required
@require_POST
def admin_printer_power(request, printer_id):
    """Switch one printer on or off."""
    printer = get_object_or_404(Printer, pk=printer_id)
    on = request.POST.get("power") == "on"
    services.set_printer_power([printer], on, request.user)
    printer.refresh_from_db()

    if on and printer.printer_status == Printer.STATUS_OFFLINE:
        messages.warning(
            request,
            f"{printer.printer_name} is on, but its print station is not connected, so it stays offline. "
            "Start the printer hub (start_demo.bat) or a print station for it.",
        )
    else:
        messages.success(request, f"{printer.printer_name} is now {'on' if on else 'off'}.")

    return _back_to_printers(request.POST.get("country", ""), request.POST.get("owner", ""))


@chapify_admin_required
@require_POST
def admin_printers_power(request):
    """Switch every printer in the current filter on or off."""
    printers, country, owner = _printer_filters(request.POST)
    on = request.POST.get("power") == "on"
    changed = services.set_printer_power(list(printers), on, request.user)
    messages.success(request, f"{changed} printer{'s' if changed != 1 else ''} switched {'on' if on else 'off'}.")
    return _back_to_printers(country, owner)


@chapify_admin_required
@require_POST
def admin_printer_owner(request, printer_id):
    printer = get_object_or_404(Printer, pk=printer_id)
    value = request.POST.get("organization", "")
    organization = get_object_or_404(Organization, pk=value) if value.isdigit() else None
    services.set_printer_owner(printer, organization, request.user)
    messages.success(
        request,
        f"{printer.printer_name} is now "
        + (f"reserved for members of {organization.name}." if organization else "a public printer."),
    )
    return _back_to_printers(request.POST.get("country", ""), request.POST.get("owner", ""))


@chapify_admin_required
def admin_organizations(request):
    """Organisations whose members (confirmed by email domain) may use their printers."""
    if request.method == "POST":
        form = OrganizationForm(request.POST)

        if form.is_valid():
            data = form.cleaned_data
            try:
                organization = organizations.create_organization(
                    data["name"], data["kind"], data["country"], data["city"], data["domains"], request.user
                )
            except organizations.OrganizationError as error:
                messages.error(request, str(error))
            else:
                messages.success(request, f"Organisation {organization.name} added.")
                return redirect("admin_organizations")
    else:
        form = OrganizationForm()

    items = (
        Organization.objects
        .prefetch_related("domains")
        .annotate(
            member_count=Count("members", distinct=True),
            printer_count=Count("printers", distinct=True),
        )
        .order_by("country", "name")
    )

    return render(
        request,
        "printing/admin_organizations.html",
        {
            "organizations": items,
            "form": form,
            "public_printer_count": Printer.objects.filter(organization__isnull=True).count(),
            "regular_customer_count": Profile.objects.filter(
                organization__isnull=True, role=Profile.ROLE_USER
            ).count(),
        },
    )


@chapify_admin_required
@require_POST
def admin_organization_action(request, organization_id):
    organization = get_object_or_404(Organization, pk=organization_id)
    action = request.POST.get("action")

    try:
        if action == "domains":
            domains = organizations.update_domains(organization, request.POST.get("domains", ""), request.user)
            messages.success(request, f"Domains of {organization.name}: {', '.join(domains)}.")
        elif action in ("activate", "deactivate"):
            organizations.set_active(organization, action == "activate", request.user)
            messages.success(request, f"{organization.name} was {action}d.")
        else:
            messages.error(request, "Unknown action.")
    except organizations.OrganizationError as error:
        messages.error(request, str(error))

    return redirect("admin_organizations")


@chapify_admin_required
@require_POST
def admin_printer_station(request, printer_id):
    """Connect a printer to a print station (new key, shown once) or disconnect it."""
    printer = get_object_or_404(Printer, pk=printer_id)

    if request.POST.get("action") == "disconnect":
        try:
            stations.disconnect_station(printer, request.user)
        except services.WorkflowError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, f"The print station of {printer.printer_name} was disconnected.")
        return redirect("admin_printers")

    try:
        raw_key = stations.issue_station_key(printer, request.user)
    except services.WorkflowError as error:
        messages.error(request, f"The print station could not be connected: {error}")
        return redirect("admin_printers")
    printer.refresh_from_db()
    # The key is rendered directly (not stored in a message or the session) and
    # never shown again.
    response = render(
        request,
        "printing/admin_station_key.html",
        {"printer": printer, "station_key": raw_key, "server_url": request.build_absolute_uri("/").rstrip("/")},
    )
    response["Cache-Control"] = "no-store"
    return response


@chapify_admin_required
@require_POST
def admin_retry_print_job(request, job_id):
    job = get_object_or_404(PrintJob, pk=job_id)

    try:
        services.retry_print_job(job, request.user)
    except services.WorkflowError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, f"Print job #{job.id} is back in the queue.")

    if request.POST.get("back") == "request":
        return redirect("admin_request_detail", request_id=job.print_request_id)
    return redirect("admin_dashboard")


# ---------------------------------------------------------------------------
# REST API - user endpoints
# ---------------------------------------------------------------------------

@extend_schema(
    tags=["Print requests"], summary="List my print requests", operation_id="my_requests_list",
    parameters=[
        OpenApiParameter("status", str, description="Only requests with this status code, e.g. AWAITING_PAYMENT."),
        OpenApiParameter("q", str, description="Search by request number or file name."),
    ],
    responses=PrintRequestSerializer(many=True),
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def api_my_requests(request):
    print_requests = (
        PrintRequest.objects
        .filter(user=request.user)
        .select_related("document", "settings")
        .order_by("-created_at")
    )
    print_requests, _, _ = filter_print_requests(print_requests, request.GET)
    return Response(PrintRequestSerializer(print_requests, many=True).data)


@extend_schema(
    tags=["Print requests"], summary="Get one of my print requests", operation_id="my_requests_retrieve",
    responses={200: PrintRequestSerializer, 404: OpenApiResponse(ErrorSerializer, description="Not found or not yours.")},
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def api_request_detail(request, request_id):
    print_request = get_user_print_request_or_404(request, request_id)
    return Response(PrintRequestSerializer(print_request).data)


@extend_schema(
    tags=["Print requests"], summary="List my payment attempts", responses=PaymentTransactionSerializer(many=True),
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def api_my_payments(request):
    user_payments = PaymentTransaction.objects.filter(
        print_request__user=request.user
    ).order_by("-payment_date")
    return Response(PaymentTransactionSerializer(user_payments, many=True).data)


@extend_schema(
    tags=["Print requests"], summary="List my print jobs", responses=PrintJobSerializer(many=True),
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def api_my_print_jobs(request):
    jobs = PrintJob.objects.filter(
        print_request__user=request.user
    ).select_related("printer").order_by("-created_at")
    return Response(PrintJobSerializer(jobs, many=True).data)


@extend_schema(
    tags=["Print requests"],
    summary="Upload a PDF (or use a scan) and create a print request",
    description=(
        "Multipart upload. The page count is read from the PDF on the server and the "
        "price is calculated by the server; a client cannot set either. The client "
        "chooses which pages to print (page_range). For a scanned document, send its id "
        "as 'document' instead of a file, and choose the output: printed copies, a "
        "digital copy, or both."
    ),
    request={"multipart/form-data": CreatePrintRequestSerializer},
    responses={201: CreatePrintRequestResponseSerializer, 400: OpenApiResponse(description="Invalid file or settings.")},
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser, FormParser])
def api_create_print_request(request):
    serializer = CreatePrintRequestSerializer(data=request.data)

    if not serializer.is_valid():
        return Response(serializer.errors, status=400)

    data = dict(serializer.validated_data)

    if data.get("printer") is not None:
        data["printer"] = Printer.objects.filter(pk=data["printer"]).select_related("organization").first()
        if data["printer"] is None:
            return Response({"printer": ["No such printer."]}, status=400)

    if data.get("document"):
        document = Document.objects.filter(pk=data["document"], user=request.user).first()
        if document is None:
            return Response({"document": ["No such document of yours."]}, status=400)
    else:
        document = services.store_uploaded_document(
            request.user,
            data["file"],
            page_count=serializer.page_count,
            channel="api",
        )

    try:
        print_request = services.create_print_request(
            request.user,
            document,
            services.PrintOptions.from_cleaned_data(data),
            channel="api",
        )
    except services.WorkflowError as error:
        return Response({"detail": str(error)}, status=400)

    return Response(
        {
            "message": "Print request created successfully.",
            "print_request": PrintRequestSerializer(print_request).data,
        },
        status=201,
    )


@extend_schema(
    tags=["Print requests"],
    summary="Start paying a print request",
    description=(
        "Creates a payment attempt and returns the payment gateway's checkout URL. "
        "The request becomes paid only when the gateway confirms the payment."
    ),
    request=None,
    responses={
        201: PaymentStartSerializer,
        404: OpenApiResponse(ErrorSerializer),
        409: OpenApiResponse(ConflictSerializer, description="The request cannot be paid now."),
        503: OpenApiResponse(ErrorSerializer, description="The payment gateway cannot be reached."),
    },
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def api_initiate_payment(request, request_id):
    """Start a payment. Returns the gateway checkout URL for the payer.

    There is deliberately no endpoint that lets a user confirm or reject a
    payment: only a signed gateway notification can do that.
    """
    print_request = get_user_print_request_or_404(request, request_id)

    try:
        payment_attempt = services.initiate_payment(print_request, request.user)
    except services.WorkflowError as error:
        return Response({"detail": str(error), "current_status": print_request.status}, status=409)

    try:
        checkout_url = payments.start_checkout(request, payment_attempt)
    except payments.GatewayUnavailable as error:
        return Response({"detail": str(error)}, status=503)

    return Response(
        {
            "payment_reference": str(payment_attempt.reference),
            "amount": str(payment_attempt.amount),
            "currency": payment_attempt.currency,
            "payment_status": payment_attempt.payment_status,
            "checkout_url": checkout_url,
        },
        status=201,
    )


@extend_schema(
    tags=["Print requests"], summary="Cancel an unpaid print request", request=None,
    responses={200: PrintRequestSerializer, 404: OpenApiResponse(ErrorSerializer), 409: OpenApiResponse(ErrorSerializer, description="The request can no longer be cancelled.")},
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def api_cancel_print_request(request, request_id):
    print_request = get_user_print_request_or_404(request, request_id)

    try:
        services.cancel_print_request(print_request, request.user)
    except services.WorkflowError as error:
        return Response({"detail": str(error)}, status=409)

    print_request.refresh_from_db()
    return Response(PrintRequestSerializer(print_request).data)


@extend_schema(
    tags=["Print requests"],
    summary="Print the pages a failed request did not print",
    description=(
        "After a paper jam the customer is charged only for the printed pages. This creates a new "
        "request (one copy, same settings and printer) for exactly the remaining pages, to be paid "
        "like any request. Calling it again returns the same new request."
    ),
    request=None,
    responses={201: PrintRequestSerializer, 404: OpenApiResponse(ErrorSerializer), 409: OpenApiResponse(ErrorSerializer)},
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def api_print_remaining_pages(request, request_id):
    print_request = get_user_print_request_or_404(request, request_id)

    try:
        new_request = services.create_remainder_request(print_request, request.user, channel="api")
    except services.WorkflowError as error:
        return Response({"detail": str(error)}, status=409)

    return Response(PrintRequestSerializer(new_request).data, status=201)


@extend_schema(
    tags=["Print requests"],
    summary="Download the digital copy of a paid scan request",
    description="The PDF contains the selected pages. Available after payment, while the file is kept.",
    responses={(200, "application/pdf"): OpenApiTypes.BINARY, 404: ErrorSerializer, 409: ErrorSerializer},
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def api_digital_copy(request, request_id):
    print_request = get_user_print_request_or_404(request, request_id)

    try:
        file_name, content = services.digital_copy(print_request, request.user, channel="api")
    except services.WorkflowError as error:
        return Response({"detail": str(error)}, status=409)

    return pdf_attachment(file_name, content)


# ---------------------------------------------------------------------------
# REST API - scanning
# ---------------------------------------------------------------------------

@extend_schema(
    tags=["Scanning"], summary="List printers that can scan", responses=PrinterSerializer(many=True),
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def api_scanners(request):
    return Response(PrinterSerializer(services.scanners(request.user), many=True).data)


@extend_schema(
    tags=["Printers"],
    summary="List the printers you can use",
    description=(
        "Public printers (shopping centres, shops) plus, for confirmed members of an "
        "organisation, that organisation's printers. Ordered by country and city."
    ),
    responses=PrinterSerializer(many=True),
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def api_printers(request):
    return Response(PrinterSerializer(organizations.printers_for(request.user), many=True).data)


@extend_schema(
    tags=["Scanning"], summary="List my scan requests", responses=ScanRequestSerializer(many=True),
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def api_my_scans(request):
    scans = ScanRequest.objects.filter(user=request.user).select_related("printer", "document")
    return Response(ScanRequestSerializer(scans, many=True).data)


@extend_schema(
    tags=["Scanning"],
    summary="Request a scan at a printer",
    description=(
        "The scan is performed at the printer's print station. When its status is SCANNED, "
        "create a request with the scanned document's id (POST /api/requests/create/)."
    ),
    request=CreateScanRequestSerializer,
    responses={201: ScanRequestSerializer, 400: OpenApiResponse(ErrorSerializer), 404: OpenApiResponse(ErrorSerializer)},
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def api_create_scan(request):
    serializer = CreateScanRequestSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    printer = get_object_or_404(Printer, pk=serializer.validated_data["printer"])

    try:
        scan = services.create_scan_request(request.user, printer, channel="api")
    except services.WorkflowError as error:
        return Response({"detail": str(error)}, status=400)

    return Response(ScanRequestSerializer(scan).data, status=201)


@extend_schema(
    tags=["Scanning"], summary="Cancel a waiting scan", request=None,
    responses={200: ScanRequestSerializer, 404: OpenApiResponse(ErrorSerializer), 409: OpenApiResponse(ErrorSerializer)},
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def api_cancel_scan(request, scan_id):
    scan = get_object_or_404(ScanRequest, pk=scan_id, user=request.user)

    try:
        scan = services.cancel_scan_request(scan, request.user)
    except services.WorkflowError as error:
        return Response({"detail": str(error)}, status=409)

    return Response(ScanRequestSerializer(scan).data)


# ---------------------------------------------------------------------------
# REST API - administrator endpoints
# ---------------------------------------------------------------------------

ADMIN_API_PERMISSIONS = [IsAuthenticated, IsChapifyAdmin]


@extend_schema(tags=["Administration"], summary="Totals for the dashboard", responses=AdminSummarySerializer)
@api_view(["GET"])
@permission_classes(ADMIN_API_PERMISSIONS)
def api_admin_summary(request):
    return Response(
        {
            "total_requests": PrintRequest.objects.count(),
            "confirmed_payments": PaymentTransaction.objects.filter(
                payment_status=PaymentTransaction.STATUS_CONFIRMED
            ).count(),
            "rejected_payments": PaymentTransaction.objects.filter(
                payment_status=PaymentTransaction.STATUS_REJECTED
            ).count(),
            "queued_jobs": PrintJob.objects.filter(job_status=PrintJob.STATUS_QUEUED).count(),
            "completed_jobs": PrintJob.objects.filter(job_status=PrintJob.STATUS_COMPLETED).count(),
            "failed_jobs": PrintJob.objects.filter(job_status=PrintJob.STATUS_FAILED).count(),
        }
    )


@extend_schema(
    tags=["Administration"], summary="List all print requests",
    parameters=[
        OpenApiParameter("status", str, description="Only requests with this status code, e.g. AWAITING_PAYMENT."),
        OpenApiParameter("q", str, description="Search by request number or file name or username."),
    ],
    responses=PrintRequestSerializer(many=True),
)
@api_view(["GET"])
@permission_classes(ADMIN_API_PERMISSIONS)
def api_admin_requests(request):
    print_requests = (
        PrintRequest.objects
        .select_related("document", "settings", "user")
        .order_by("-created_at")
    )
    print_requests, _, _ = filter_print_requests(print_requests, request.GET, include_username=True)
    return Response(PrintRequestSerializer(print_requests, many=True).data)


@extend_schema(tags=["Administration"], summary="List all payment attempts", responses=PaymentTransactionSerializer(many=True))
@api_view(["GET"])
@permission_classes(ADMIN_API_PERMISSIONS)
def api_admin_transactions(request):
    all_payments = PaymentTransaction.objects.all().order_by("-payment_date")
    return Response(PaymentTransactionSerializer(all_payments, many=True).data)


@extend_schema(tags=["Administration"], summary="List all print jobs", responses=PrintJobSerializer(many=True))
@api_view(["GET"])
@permission_classes(ADMIN_API_PERMISSIONS)
def api_admin_print_jobs(request):
    jobs = PrintJob.objects.select_related("printer").order_by("-created_at")
    return Response(PrintJobSerializer(jobs, many=True).data)


@extend_schema(tags=["Administration"], summary="List printers", responses=PrinterSerializer(many=True))
@api_view(["GET"])
@permission_classes(ADMIN_API_PERMISSIONS)
def api_admin_printers(request):
    printers = Printer.objects.all().order_by("printer_name")
    return Response(PrinterSerializer(printers, many=True).data)


@extend_schema(tags=["Administration"], summary="Latest 100 audit log entries", responses=AuditLogSerializer(many=True))
@api_view(["GET"])
@permission_classes(ADMIN_API_PERMISSIONS)
def api_admin_audit_logs(request):
    logs = AuditLog.objects.select_related("user").order_by("-event_timestamp")[:100]
    return Response(AuditLogSerializer(logs, many=True).data)
