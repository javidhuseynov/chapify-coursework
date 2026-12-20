import io
import shutil
import tempfile
import re
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from pypdf import PdfWriter

from printing import services
from printing.forms import registration_form_token
from printing.models import PaymentTransaction
from printing.validators import inspect_uploaded_document

User = get_user_model()
PASSWORD = "Str0ng-test-pass!"


def pdf_bytes(pages=10, password=None):
    """A real PDF with the given number of blank A4 pages."""
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=595, height=842)
    if password:
        writer.encrypt(user_password=password, algorithm="RC4-128")
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def pdf_file(name="lecture_notes.pdf", pages=10, password=None):
    return SimpleUploadedFile(name, pdf_bytes(pages, password), content_type="application/pdf")


def default_options(**overrides):
    values = {
        "copies": 2,
        "color_mode": "COLOR",
        "paper_format": "A4",
        "duplex_mode": "ONE_SIDED",
    }
    values.update(overrides)
    return services.PrintOptions(**values)


def gateway_result(payment, status="APPROVED", **overrides):
    """A verified gateway result, as services.apply_payment_notification receives it."""
    data = {
        "reference": str(payment.reference),
        "amount": str(payment.amount),
        "currency": payment.currency,
        "status": status,
        "gateway_transaction_id": overrides.pop("gateway_transaction_id", "pay_test_0001"),
    }
    data.update(overrides)
    return data


def registration_data(username="newbie", seconds_ago=30, **overrides):
    """POST data for the registration form, as a person would submit it."""
    import time

    data = {
        "username": username,
        "email": f"{username}@example.com",
        "password1": PASSWORD,
        "password2": PASSWORD,
        "website": "",
        "form_started": registration_form_token(time.time() - seconds_ago),
    }
    data.update(overrides)
    return data


def last_login_code(to=None):
    """The 6-digit code in the newest login-code email (optionally sent to ``to``)."""
    for message in reversed(mail.outbox):
        if message.subject.startswith("Your Chapify login code") and (to is None or to in message.to):
            return re.search(r"\b(\d{6})\b", message.body).group(1)
    raise AssertionError("No login code was emailed.")


def query_param(url, name):
    return parse_qs(urlsplit(url).query)[name][0]


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ChapifyTestCase(TestCase):
    """Base class: isolated temporary folder for uploaded files, helper factories."""

    @classmethod
    def setUpClass(cls):
        cls._media_dir = tempfile.mkdtemp(prefix="chapify-test-media-")
        cls._media_override = override_settings(MEDIA_ROOT=cls._media_dir)
        cls._media_override.enable()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls._media_override.disable()
        shutil.rmtree(cls._media_dir, ignore_errors=True)

    def _callSetUp(self):
        # Login lockout counters live in the cache: every test starts clean.
        cache.clear()
        # The printer created by the migrations is off and has no print station;
        # tests act as if it were switched on and its station were running.
        from printing.models import Printer

        Printer.objects.filter(pk=self.printer_id()).update(printer_status=Printer.STATUS_AVAILABLE, is_on=True)
        super()._callSetUp()

    def station_print(self, printer=None, success=True, reason="Paper jam."):
        """Print the next job as a print station does: take it, then report the result.

        Without ``printer`` the first available printer with work takes it.
        Returns the finished job, or None if no printer had anything to print.
        """
        from printing.models import Printer

        printers = [printer] if printer is not None else Printer.objects.filter(
            printer_status=Printer.STATUS_AVAILABLE
        ).order_by("id")

        for candidate in printers:
            job = services.start_next_print_job(candidate)
            if job is not None:
                return services.finish_print_job(job, success, "" if success else reason)

        return None

    def login_with_code(self, username, password=PASSWORD, client=None, follow=False, **extra):
        """Web login in two steps: password, then the emailed code. Returns the final response."""
        client = client or self.client
        response = client.post("/login/", {"username": username, "password": password, **extra})
        assert response.status_code == 302 and response["Location"].endswith("/login/verify/"), response
        return client.post("/login/verify/", {"code": last_login_code()}, follow=follow)

    def api_token_for(self, username, password=PASSWORD, name="tests"):
        """API login in two steps; returns the raw token."""
        from rest_framework.test import APIClient

        api = APIClient()
        first = api.post("/api/auth/token/", {"username": username, "password": password, "name": name}, format="json")
        assert first.status_code == 202, first.content
        second = api.post(
            "/api/auth/token/verify/", {"challenge": first.json()["challenge"], "code": last_login_code()}, format="json"
        )
        assert second.status_code == 201, second.content
        return second.json()["token"]

    def printer_id(self):
        """Id of a public printer (the migrations create one) for print settings forms."""
        from printing.models import Printer

        return Printer.objects.filter(organization__isnull=True).order_by("id").values_list("pk", flat=True).first()

    def make_user(self, username="alice"):
        return User.objects.create_user(username=username, email=f"{username}@example.com", password=PASSWORD)

    def make_admin(self, username="admin"):
        return User.objects.create_superuser(username=username, email=f"{username}@example.com", password=PASSWORD)

    def make_document(self, user, name="lecture_notes.pdf", pages=10):
        uploaded = pdf_file(name, pages)
        return services.store_uploaded_document(user, uploaded, page_count=inspect_uploaded_document(uploaded))

    def make_request(self, user, **option_overrides):
        document = self.make_document(user)
        return services.create_print_request(user, document, default_options(**option_overrides))

    def make_paid_request(self, user, **option_overrides):
        print_request = self.make_request(user, **option_overrides)
        payment = services.initiate_payment(print_request, user)
        services.apply_payment_notification(gateway_result(payment))
        print_request.refresh_from_db()
        return print_request

    def confirmed_payments(self, print_request):
        return PaymentTransaction.objects.filter(
            print_request=print_request,
            payment_status=PaymentTransaction.STATUS_CONFIRMED,
        )
