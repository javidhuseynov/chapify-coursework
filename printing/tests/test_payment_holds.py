"""Authorisation holds: charge only what was printed, release the rest, print the remaining pages."""

import json
from decimal import Decimal
from unittest import mock

from django.core import mail
from django.test import override_settings
from django.urls import reverse

from printing import payment_gateways, services, settlement
from printing.models import AuditLog, PaymentTransaction, Printer, PrintJob, PrintRequest
from printing.payment_gateways import GatewayUnavailable, signature_header
from printing.sample_pdf import numbered_pdf

from .base import PASSWORD, ChapifyTestCase, default_options, gateway_result
from .test_print_station import StationTestMixin
from .test_scanning_and_pages import ScanTestCase, page_texts


def captured(amount):
    return mock.patch.object(
        payment_gateways, "http_request", return_value=(200, {"status": "complete", "amount_captured": str(amount)})
    )


def released():
    return mock.patch.object(payment_gateways, "http_request", return_value=(200, {"status": "released"}))


class HoldTestMixin:
    def pay_with_hold(self, print_request, user):
        payment = services.initiate_payment(print_request, user)
        PaymentTransaction.objects.filter(pk=payment.pk).update(gateway="chapify_pay", gateway_session_id="cs_test_hold")
        payment.refresh_from_db()
        services.apply_payment_notification(gateway_result(payment, held=True))
        payment.refresh_from_db()
        print_request.refresh_from_db()
        return payment

    def run_job(self, success, pages_printed=0):
        job = services.start_next_print_job(Printer.objects.filter(printer_status=Printer.STATUS_AVAILABLE).first())
        with self.captureOnCommitCallbacks(execute=True):
            return services.finish_print_job(job, success, "" if success else "Paper jam on page 4", pages_printed=pages_printed)


class SettlementTests(HoldTestMixin, ChapifyTestCase):
    def setUp(self):
        self.user = self.make_user()
        # 10 pages, black and white, A4, one-sided: 0.10 EUR per page, 1.00 EUR in total.
        self.print_request = self.make_request(self.user, color_mode="BW", copies=1)
        self.payment = self.pay_with_hold(self.print_request, self.user)

    def test_payment_is_only_reserved_at_first(self):
        self.assertEqual(self.payment.payment_status, PaymentTransaction.STATUS_CONFIRMED)
        self.assertEqual(self.payment.settlement, PaymentTransaction.SETTLEMENT_HELD)
        self.assertIsNone(self.payment.amount_to_capture)
        self.assertEqual(self.print_request.status, PrintRequest.STATUS_PAYMENT_CONFIRMED)

    def test_completed_job_captures_the_full_amount(self):
        with captured("1.00") as http:
            self.run_job(True)
        method, url = http.call_args.args[:2]
        self.assertEqual((method, url), ("POST", "http://127.0.0.1:8001/v1/checkout/sessions/cs_test_hold/capture"))
        self.assertEqual(http.call_args.kwargs["json_body"], {"amount": "1.00"})

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.settlement, PaymentTransaction.SETTLEMENT_CAPTURED)
        self.assertEqual(self.payment.captured_amount, Decimal("1.00"))
        self.assertEqual(PrintJob.objects.get().pages_printed, 10)

    def test_jam_charges_only_the_printed_pages(self):
        with captured("0.30") as http:
            self.run_job(False, pages_printed=3)
        self.assertEqual(http.call_args.kwargs["json_body"], {"amount": "0.30"})

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount_to_capture, Decimal("0.30"))
        self.assertEqual(self.payment.captured_amount, Decimal("0.30"))
        self.assertEqual(self.payment.released_amount, Decimal("0.70"))
        job = PrintJob.objects.get()
        self.assertEqual((job.job_status, job.pages_printed), (PrintJob.STATUS_FAILED, 3))
        self.print_request.refresh_from_db()
        self.assertTrue(settlement.is_partial(self.print_request))
        log = AuditLog.objects.filter(event_type=AuditLog.EVENT_PAYMENT_SETTLED).values_list("description", flat=True)
        self.assertTrue(any("0.30 EUR will be charged and 0.70 EUR released" in text for text in log))

    def test_nothing_printed_releases_the_whole_hold(self):
        with released() as http:
            self.run_job(False, pages_printed=0)
        self.assertTrue(http.call_args.args[1].endswith("/cs_test_hold/release"))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.settlement, PaymentTransaction.SETTLEMENT_RELEASED)
        self.assertEqual(self.payment.captured_amount, Decimal("0.00"))

    def test_station_cannot_report_more_pages_than_the_job_has(self):
        with captured("0.90"):
            self.run_job(False, pages_printed=500)
        self.assertEqual(PrintJob.objects.get().pages_printed, 9)  # a failed job printed fewer than all pages
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount_to_capture, Decimal("0.90"))

    def test_unreachable_gateway_is_retried_later(self):
        with mock.patch.object(payment_gateways, "http_request", side_effect=GatewayUnavailable("down")):
            self.run_job(False, pages_printed=3)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.settlement, PaymentTransaction.SETTLEMENT_HELD)
        self.assertEqual(self.payment.amount_to_capture, Decimal("0.30"))

        with captured("0.30"):
            self.assertEqual(settlement.settle_pending(), 1)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.settlement, PaymentTransaction.SETTLEMENT_CAPTURED)

    def test_the_amount_is_decided_only_once(self):
        with captured("0.30"):
            self.run_job(False, pages_printed=3)
        self.payment.refresh_from_db()
        self.assertFalse(settlement.decide(self.payment, Decimal("1.00"), "again"))
        self.assertEqual(self.payment.captured_amount, Decimal("0.30"))

    def test_administrator_cannot_reprint_a_partly_charged_job(self):
        with captured("0.30"):
            self.run_job(False, pages_printed=3)
        with self.assertRaisesMessage(services.WorkflowError, "charged only for the 3 printed page(s)"):
            services.retry_print_job(PrintJob.objects.get(), self.make_admin())

    def test_price_of_printed_pages_follows_the_settings(self):
        colour = self.make_request(self.user, color_mode="COLOR", duplex_mode="DOUBLE_SIDED")
        # 0.10 x 2.00 (colour) x 0.90 (double-sided) = 0.18 per page.
        self.assertEqual(settlement.charge_for_pages(colour, 3), Decimal("0.54"))
        self.assertEqual(settlement.charge_for_pages(colour, 1000), colour.total_price)


class RemainingPagesTests(HoldTestMixin, ChapifyTestCase):
    def setUp(self):
        self.user = self.make_user()
        document = services.store_uploaded_document(
            self.user,
            __import__("django.core.files.uploadedfile", fromlist=["SimpleUploadedFile"]).SimpleUploadedFile(
                "notes.pdf", numbered_pdf(5), content_type="application/pdf"
            ),
            page_count=5,
        )
        # Pages 2-4, two copies: the printer prints 2,3,4,2,3,4.
        self.print_request = services.create_print_request(
            self.user, document, default_options(page_range="2-4", copies=2, color_mode="BW")
        )
        self.pay_with_hold(self.print_request, self.user)
        with captured("0.40"):
            self.run_job(False, pages_printed=4)  # 2,3,4,2 printed; 3,4 are missing
        self.client.login(username="alice", password=PASSWORD)

    def test_status_page_explains_and_offers_the_rest(self):
        response = self.client.get(reverse("request_status", args=[self.print_request.id]))
        self.assertContains(response, "4 of 6 pages were printed")
        self.assertContains(response, "You were charged 0.40 EUR; the remaining 0.20 EUR was released.")
        self.assertContains(response, "Print the remaining 2 pages (0.20 EUR)")

    def test_remaining_pages_continue_where_the_printer_stopped(self):
        response = self.client.post(reverse("print_remaining_pages", args=[self.print_request.id]))
        new_request = PrintRequest.objects.exclude(pk=self.print_request.pk).get()
        self.assertRedirects(response, reverse("payment", args=[new_request.id]), fetch_redirect_response=False)

        self.assertEqual(new_request.remainder_of, self.print_request)
        self.assertEqual((new_request.document_pages, new_request.settings.copies), (2, 1))
        self.assertEqual(new_request.total_price, Decimal("0.20"))
        with new_request.document.file.open("rb") as handle:
            self.assertEqual(page_texts(handle.read()), ["3", "4"])

        # Asking again returns the same request instead of a second one.
        self.client.post(reverse("print_remaining_pages", args=[self.print_request.id]))
        self.assertEqual(PrintRequest.objects.count(), 2)
        page = self.client.get(reverse("request_status", args=[self.print_request.id]))
        self.assertContains(page, f"request #{new_request.id}")

    def test_api_creates_the_same_remainder(self):
        token = self.api_token_for("alice")
        response = self.client.post(
            f"/api/requests/{self.print_request.id}/print-remaining/", HTTP_AUTHORIZATION=f"Token {token}"
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["remainder_of"], self.print_request.id)
        self.assertEqual(response.json()["total_price"], "0.20")

    def test_only_the_owner_can_ask(self):
        self.client.logout()
        self.make_user("mallory")
        self.client.login(username="mallory", password=PASSWORD)
        response = self.client.post(reverse("print_remaining_pages", args=[self.print_request.id]))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(PrintRequest.objects.count(), 1)


class FullyChargedFailureTests(ChapifyTestCase):
    def test_request_charged_in_full_is_reprinted_by_an_administrator_instead(self):
        user = self.make_user()
        print_request = self.make_paid_request(user)  # charged at once, no hold
        self.station_print(success=False)
        with self.assertRaisesMessage(services.WorkflowError, "charged in full"):
            services.create_remainder_request(print_request, user)
        services.retry_print_job(PrintJob.objects.get(), self.make_admin())  # still possible


class StationReportsPrintedPagesTests(StationTestMixin, HoldTestMixin, ChapifyTestCase):
    def setUp(self):
        self.admin = self.make_admin()
        self.user = self.make_user()
        Printer.objects.all().delete()
        self.printer = Printer.objects.create(is_on=True, printer_name="Library Printer", location="Library")
        self.key = self.connect_station()
        self.heartbeat(self.key)
        self.print_request = self.make_request(self.user, color_mode="BW", copies=1)
        self.pay_with_hold(self.print_request, self.user)

    def test_failure_report_carries_the_printed_pages(self):
        job_id = self.next_job(self.key).json()["id"]
        with captured("0.60"), self.captureOnCommitCallbacks(execute=True):
            response = self.call(
                "post", f"/api/printer/jobs/{job_id}/fail/", self.key, {"reason": "Paper jam on page 7 of 10", "pages_printed": 6}
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(PrintJob.objects.get(pk=job_id).pages_printed, 6)
        self.assertEqual(settlement.confirmed_payment(self.print_request).captured_amount, Decimal("0.60"))

    def test_negative_page_count_is_refused(self):
        job_id = self.next_job(self.key).json()["id"]
        response = self.call("post", f"/api/printer/jobs/{job_id}/fail/", self.key, {"reason": "Jam", "pages_printed": -1})
        self.assertEqual(response.status_code, 400)


class DigitalCopyHoldAndEmailTests(HoldTestMixin, ScanTestCase):
    def test_digital_copy_only_is_captured_at_once_and_emailed(self):
        self.login_with_code("alice")  # entering the code verifies the address
        mail.outbox.clear()
        scan = self.scanned_document(pages=5)
        print_request = services.create_print_request(
            self.user, scan.document, default_options(output="DIGITAL", page_range="2-3")
        )
        with captured("0.25"), self.captureOnCommitCallbacks(execute=True):
            payment = self.pay_with_hold(print_request, self.user)
        payment.refresh_from_db()
        self.assertEqual((payment.settlement, payment.captured_amount), (PaymentTransaction.SETTLEMENT_CAPTURED, Decimal("0.25")))

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["alice@example.com"])
        name, content, mimetype = message.attachments[0]
        self.assertEqual((name, mimetype), (f"chapify_request_{print_request.id}.pdf", "application/pdf"))
        self.assertEqual(page_texts(content), ["2", "3"])
        self.assertTrue(AuditLog.objects.filter(event_type=AuditLog.EVENT_DIGITAL_COPY_EMAILED, description__contains="emailed to a***@example.com").exists())

    def test_unverified_address_gets_no_email(self):
        scan = self.scanned_document(pages=2)
        print_request = services.create_print_request(self.user, scan.document, default_options(output="DIGITAL"))
        with self.captureOnCommitCallbacks(execute=True):
            self.pay(print_request)
        self.assertEqual(mail.outbox, [])
        self.assertTrue(AuditLog.objects.filter(description__contains="not emailed: the email address is not verified").exists())
        self.assertTrue(print_request.digital_copy_available)  # still downloadable

    def test_printed_copies_only_are_not_emailed(self):
        self.login_with_code("alice")
        mail.outbox.clear()
        scan = self.scanned_document(pages=2)
        print_request = services.create_print_request(self.user, scan.document, default_options(output="PRINT"))
        with self.captureOnCommitCallbacks(execute=True):
            self.pay(print_request)
        self.assertEqual(mail.outbox, [])


class GatewayAdapterHoldTests(ChapifyTestCase):
    def setUp(self):
        self.user = self.make_user()
        self.payment = services.initiate_payment(self.make_request(self.user, color_mode="BW", copies=1), self.user)

    def test_chapify_pay_checkout_asks_for_a_hold_and_reports_it(self):
        gateway = payment_gateways.ChapifyPayGateway()
        reply = {"id": "cs_test_1", "url": "http://127.0.0.1:8001/pay/cs_test_1/", "expires_at": 2_000_000_000}
        with mock.patch.object(payment_gateways, "http_request", return_value=(201, reply)) as http:
            gateway.create_checkout(self.payment, "http://testserver/payments/return/?payment=x", "http://c")
        self.assertEqual(http.call_args.kwargs["json_body"]["capture_method"], "manual")

        session = {"payment_status": "authorized", "merchant_reference": str(self.payment.reference),
                   "amount": "1.00", "currency": "EUR", "id": "cs_test_1", "payment": {"id": "pay_test_1"}}
        result = gateway._result(session)
        self.assertEqual((result.status, result.held), ("APPROVED", True))
        self.assertFalse(gateway._result({**session, "payment_status": "paid"}).held)

    @override_settings(PAYMENT_GATEWAY="stripe", STRIPE_SECRET_KEY="sk_test_abc", STRIPE_WEBHOOK_SECRET="whsec_stripe")
    def test_stripe_uses_manual_capture_and_payment_intents(self):
        gateway = payment_gateways.StripeGateway()
        reply = {"id": "cs_test_s", "url": "https://checkout.stripe.com/c/pay/cs_test_s", "expires_at": 2_000_000_000}
        with mock.patch.object(payment_gateways, "http_request", return_value=(200, reply)) as http:
            gateway.create_checkout(self.payment, "https://chapify.example/payments/return/?payment=x", "https://c")
        self.assertEqual(dict(http.call_args.kwargs["form"])["payment_intent_data[capture_method]"], "manual")

        # A completed manual-capture session stays "unpaid"; the PaymentIntent says it is authorised.
        stripe_session = {"id": "cs_test_s", "status": "complete", "payment_status": "unpaid", "amount_total": 100,
                          "currency": "eur", "client_reference_id": str(self.payment.reference), "payment_intent": "pi_test_9"}
        body = json.dumps({"type": "checkout.session.completed", "livemode": False, "data": {"object": stripe_session}}).encode()
        with mock.patch.object(payment_gateways, "http_request", return_value=(200, {"status": "requires_capture"})) as http:
            result = gateway.parse_webhook(body, {"Stripe-Signature": signature_header("whsec_stripe", body)})
        self.assertEqual(http.call_args.args[1], "https://api.stripe.com/v1/payment_intents/pi_test_9")
        self.assertTrue(result.held)

        PaymentTransaction.objects.filter(pk=self.payment.pk).update(gateway_reference="pi_test_9")
        self.payment.refresh_from_db()
        with mock.patch.object(payment_gateways, "http_request", return_value=(200, {"status": "succeeded", "amount_received": 30})) as http:
            self.assertEqual(gateway.capture(self.payment, Decimal("0.30")), Decimal("0.30"))
        self.assertEqual(http.call_args.args[1], "https://api.stripe.com/v1/payment_intents/pi_test_9/capture")
        self.assertEqual(dict(http.call_args.kwargs["form"]), {"amount_to_capture": "30"})
        with mock.patch.object(payment_gateways, "http_request", return_value=(200, {"status": "canceled"})) as http:
            gateway.release(self.payment)
        self.assertTrue(http.call_args.args[1].endswith("/pi_test_9/cancel"))


class PrinterReadinessTests(HoldTestMixin, StationTestMixin, ChapifyTestCase):
    """No payment (and no new request) for a printer that cannot print the job now."""

    def setUp(self):
        self.admin = self.make_admin()
        self.user = self.make_user()
        Printer.objects.all().delete()
        self.printer = Printer.objects.create(is_on=True, printer_name="Library Printer", location="Library")
        self.key = self.connect_station()
        self.heartbeat(self.key)
        self.printer.refresh_from_db()

    def jam(self):
        self.heartbeat(self.key, status="ERROR", message="Paper jam: remove the jammed paper")
        self.printer.refresh_from_db()

    def new_request(self, **options):
        document = self.make_document(self.user, pages=10)
        return services.create_print_request(
            self.user, document, default_options(printer=self.printer, copies=1, color_mode="BW", **options)
        )

    def test_station_message_is_stored_and_cleared(self):
        self.jam()
        self.assertEqual(self.printer.status_message, "Paper jam: remove the jammed paper")
        self.heartbeat(self.key)
        self.printer.refresh_from_db()
        self.assertEqual(self.printer.status_message, "")

    def test_jammed_printer_cannot_get_new_requests(self):
        self.jam()
        with self.assertRaisesMessage(services.WorkflowError, "Library Printer reports paper jam: remove the jammed paper."):
            self.new_request()

    def test_request_cannot_be_paid_while_the_printer_is_jammed(self):
        print_request = self.new_request()
        self.jam()
        with self.assertRaisesMessage(services.WorkflowError, "You can pay when it is ready again"):
            services.initiate_payment(print_request, self.user)
        self.assertFalse(PaymentTransaction.objects.exists())

        self.client.login(username="alice", password=PASSWORD)
        page = self.client.get(reverse("payment", args=[print_request.id]))
        self.assertContains(page, "reports paper jam")
        self.assertContains(page, "disabled>Pay")
        response = self.client.post(reverse("payment", args=[print_request.id]))
        self.assertRedirects(response, reverse("payment", args=[print_request.id]), fetch_redirect_response=False)
        self.assertFalse(PaymentTransaction.objects.exists())

        token = self.api_token_for("alice")
        api = self.client.post(f"/api/requests/{print_request.id}/payment/", HTTP_AUTHORIZATION=f"Token {token}")
        self.assertEqual(api.status_code, 409)

        self.heartbeat(self.key)  # jam cleared
        self.assertEqual(services.initiate_payment(print_request, self.user).payment_status, "INITIATED")

    def test_reported_error_counts_even_while_the_job_result_freed_the_printer(self):
        print_request = self.new_request()
        Printer.objects.filter(pk=self.printer.pk).update(
            printer_status=Printer.STATUS_AVAILABLE, reported_status=Printer.STATUS_ERROR, status_message="Paper jam"
        )
        with self.assertRaises(services.WorkflowError):
            services.initiate_payment(print_request, self.user)

    def test_offline_printer_and_too_little_paper(self):
        print_request = self.new_request()
        self.heartbeat(self.key, paper_sheets=4)
        with self.assertRaisesMessage(services.WorkflowError, "has 4 sheet(s) of paper left; this job needs 10"):
            services.initiate_payment(print_request, self.user)
        with self.assertRaisesMessage(services.WorkflowError, "needs 10"):
            self.new_request()
        with self.assertRaisesMessage(services.WorkflowError, "needs 5"):
            self.new_request(duplex_mode="DOUBLE_SIDED")
        self.heartbeat(self.key, paper_sheets=5)
        self.new_request(duplex_mode="DOUBLE_SIDED")  # exactly enough

        self.heartbeat(self.key, status="OFFLINE")
        with self.assertRaisesMessage(services.WorkflowError, "is offline at the moment"):
            services.initiate_payment(print_request, self.user)

    def test_remaining_pages_wait_for_the_printer_to_be_fixed(self):
        print_request = self.new_request()
        self.pay_with_hold(print_request, self.user)
        with captured("0.30"):
            self.run_job(False, pages_printed=3)
        self.jam()

        # The remainder is created (so the user sees it), but it cannot be paid yet.
        remainder = services.create_remainder_request(print_request, self.user)
        with self.assertRaisesMessage(services.WorkflowError, "reports paper jam"):
            services.initiate_payment(remainder, self.user)

        self.heartbeat(self.key)
        services.initiate_payment(remainder, self.user)
