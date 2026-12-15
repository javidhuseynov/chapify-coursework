"""Page selection, document preview, scanning and digital copies."""

import io
import json
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfReader

from printing import page_ranges, payment_gateways, pricing, services, stations
from printing.forms import PrintSettingsForm
from printing.models import AuditLog, Document, Printer, PrintJob, PrintRequest, ScanRequest
from printing.sample_pdf import numbered_pdf

from .base import PASSWORD, ChapifyTestCase, default_options, gateway_result, pdf_file
from .test_print_station import StationTestMixin


def page_texts(content):
    return [page.extract_text().split()[-3] for page in PdfReader(io.BytesIO(content)).pages]


class PageRangeTests(SimpleTestCase):
    def test_empty_selection_means_all_pages(self):
        self.assertEqual(page_ranges.parse_page_range("", 4), [1, 2, 3, 4])
        self.assertEqual(page_ranges.normalise_page_range("  ", 4), ("", 4))

    def test_selection_is_sorted_deduplicated_and_normalised(self):
        self.assertEqual(page_ranges.normalise_page_range(" 8-10 , 1-3,5,2 ", 12), ("1-3,5,8-10", 7))
        self.assertEqual(page_ranges.normalise_page_range("3,4,5", 9), ("3-5", 3))

    def test_selecting_every_page_is_stored_as_all(self):
        self.assertEqual(page_ranges.normalise_page_range("1-3,4", 4), ("", 4))

    def test_invalid_selections_are_refused_with_a_reason(self):
        cases = {
            "0": "start at 1",
            "5-2": "backwards",
            "1-13": "does not exist",
            "a-b": "not a page or a range",
            "1;2": "not a page or a range",
            ",": "at least one page",
            "1" * 300: "too long",
        }
        for text, reason in cases.items():
            with self.subTest(text=text[:10]):
                with self.assertRaisesMessage(page_ranges.PageRangeError, reason):
                    page_ranges.parse_page_range(text, 12)

    def test_description(self):
        self.assertEqual(page_ranges.describe_page_range("", 12), "all 12 pages")
        self.assertEqual(page_ranges.describe_page_range("1-3,5", 12), "pages 1-3, 5 (4 of 12)")
        self.assertEqual(page_ranges.describe_page_range("2", 3), "page 2 (1 of 3)")


class ScanPricingTests(SimpleTestCase):
    def test_scan_fee_is_charged_for_every_scanned_page(self):
        self.assertEqual(pricing.calculate_scan_fee(4), Decimal("0.20"))

    def test_request_price_adds_scan_and_print_fees(self):
        scan, printing_, total = pricing.calculate_request_price(2, 3, "BW", "A4", "ONE_SIDED", scanned_pages=5)
        self.assertEqual((scan, printing_, total), (Decimal("0.25"), Decimal("0.60"), Decimal("0.85")))

    def test_digital_copy_only_costs_the_scan(self):
        self.assertEqual(
            pricing.calculate_request_price(2, 3, "COLOR", "A3", "ONE_SIDED", scanned_pages=5, print_copies=False),
            (Decimal("0.25"), Decimal("0.00"), Decimal("0.25")),
        )

    def test_a_request_must_cost_something(self):
        with self.assertRaises(ValueError):
            pricing.calculate_request_price(2, 1, "BW", "A4", "ONE_SIDED", scanned_pages=0, print_copies=False)


class SamplePdfTests(SimpleTestCase):
    def test_numbered_pdf_is_valid_and_shows_page_numbers(self):
        content = numbered_pdf(3, title="Notes (draft)")
        reader = PdfReader(io.BytesIO(content), strict=True)
        self.assertEqual(len(reader.pages), 3)
        self.assertIn("Page 2 of 3", reader.pages[1].extract_text())


class PageSelectionWorkflowTests(ChapifyTestCase):
    def setUp(self):
        self.user = self.make_user()
        self.client.login(username="alice", password=PASSWORD)

    def settings_data(self, **overrides):
        data = {"copies": 2, "color_mode": "BW", "paper_format": "A4", "duplex_mode": "ONE_SIDED",
                "printer": self.printer_id()}
        data.update(overrides)
        return data

    def test_custom_selection_sets_pages_and_price(self):
        document = self.make_document(self.user, pages=10)
        response = self.client.post(
            reverse("print_settings", args=[document.id]),
            self.settings_data(page_choice="CUSTOM", page_range="1-3, 5"),
        )
        print_request = PrintRequest.objects.get(document=document)
        self.assertRedirects(response, reverse("payment", args=[print_request.id]))
        self.assertEqual(print_request.settings.page_range, "1-3,5")
        self.assertEqual(print_request.document_pages, 4)
        self.assertEqual(print_request.total_price, Decimal("0.80"))  # 4 pages x 2 copies x 0.10
        self.assertIn("pages 1-3, 5 (4 of 10)", AuditLog.objects.filter(print_request=print_request).first().description)

    def test_without_a_choice_all_pages_are_printed(self):
        # Older clients (e.g. the load test) do not send the page fields.
        document = self.make_document(self.user, pages=10)
        self.client.post(reverse("print_settings", args=[document.id]), self.settings_data())
        print_request = PrintRequest.objects.get(document=document)
        self.assertEqual((print_request.settings.page_range, print_request.document_pages), ("", 10))

    def test_range_is_ignored_when_all_pages_is_chosen(self):
        document = self.make_document(self.user, pages=10)
        self.client.post(
            reverse("print_settings", args=[document.id]),
            self.settings_data(page_choice="ALL", page_range="99"),
        )
        self.assertEqual(PrintRequest.objects.get(document=document).document_pages, 10)

    def test_invalid_selection_is_shown_and_nothing_is_created(self):
        document = self.make_document(self.user, pages=3)
        for page_range, message in (("2-7", "does not exist"), ("", "Type the pages you want")):
            response = self.client.post(
                reverse("print_settings", args=[document.id]),
                self.settings_data(page_choice="CUSTOM", page_range=page_range),
            )
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, message)
        self.assertFalse(PrintRequest.objects.exists())

    def test_editing_changes_the_selection_and_price(self):
        print_request = self.make_request(self.user)  # 10 pages, 2 copies, colour: 4.00
        response = self.client.get(reverse("edit_print_request", args=[print_request.id]))
        self.assertContains(response, 'value="ALL"')

        self.client.post(
            reverse("edit_print_request", args=[print_request.id]),
            self.settings_data(color_mode="COLOR", page_choice="CUSTOM", page_range="6-10"),
        )
        print_request.refresh_from_db()
        self.assertEqual((print_request.settings.page_range, print_request.document_pages), ("6-10", 5))
        self.assertEqual(print_request.total_price, Decimal("2.00"))

        response = self.client.get(reverse("edit_print_request", args=[print_request.id]))
        self.assertContains(response, 'value="6-10"')

    def test_service_refuses_invalid_selection(self):
        document = self.make_document(self.user, pages=3)
        with self.assertRaisesMessage(services.WorkflowError, "does not exist"):
            services.create_print_request(self.user, document, default_options(page_range="4"))

    def test_uploaded_pdf_cannot_be_ordered_as_a_digital_copy(self):
        document = self.make_document(self.user)
        self.assertNotIn("output", PrintSettingsForm(page_count=10, is_scan=False).fields)
        with self.assertRaisesMessage(services.WorkflowError, "only for scanned"):
            services.create_print_request(self.user, document, default_options(output="DIGITAL"))

    def test_settings_page_shows_preview_and_selection(self):
        document = self.make_document(self.user, pages=10)
        response = self.client.get(reverse("print_settings", args=[document.id]))
        self.assertContains(response, reverse("document_preview", args=[document.id]))
        self.assertContains(response, "Only these pages")
        self.assertNotContains(response, "Digital copy")

    def test_station_job_describes_the_selected_pages(self):
        admin = self.make_admin()
        Printer.objects.all().delete()
        printer = Printer.objects.create(is_on=True, printer_name="P", location="L")
        key = stations.issue_station_key(printer, admin)
        self.make_paid_request(self.user, page_range="2,4-5")

        helper = StationTestMixin()
        helper.client = self.client
        helper.heartbeat(key)
        job = helper.next_job(key).json()
        self.assertEqual((job["pages"], job["page_range"], job["document_pages"]), (3, "2,4-5", 10))
        self.assertEqual(job["page_numbers"], [2, 4, 5])


class DocumentPreviewTests(ChapifyTestCase):
    def setUp(self):
        self.user = self.make_user()
        self.document = self.make_document(self.user)

    def test_owner_sees_the_pdf_inline_framed_only_by_chapify(self):
        self.client.login(username="alice", password=PASSWORD)
        response = self.client.get(reverse("document_preview", args=[self.document.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertEqual(response["Content-Disposition"], "inline")
        self.assertEqual(response["X-Frame-Options"], "SAMEORIGIN")
        self.assertEqual(response["Content-Security-Policy"], "frame-ancestors 'self'")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertTrue(b"".join(response.streaming_content).startswith(b"%PDF"))

    def test_other_users_and_visitors_cannot_see_it(self):
        self.make_user("mallory")
        self.client.login(username="mallory", password=PASSWORD)
        self.assertEqual(self.client.get(reverse("document_preview", args=[self.document.id])).status_code, 404)
        self.client.logout()
        response = self.client.get(reverse("document_preview", args=[self.document.id]))
        self.assertEqual(response.status_code, 302)

    def test_deleted_file_is_gone(self):
        self.document.delete_file_from_storage()
        self.client.login(username="alice", password=PASSWORD)
        self.assertEqual(self.client.get(reverse("document_preview", args=[self.document.id])).status_code, 404)

    def test_pages_allow_local_previews_in_frames(self):
        self.client.login(username="alice", password=PASSWORD)
        response = self.client.get(reverse("upload_document"))
        self.assertIn("frame-src 'self' blob:", response["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", response["Content-Security-Policy"])
        self.assertContains(response, "data-upload-preview")


class ScanTestCase(StationTestMixin, ChapifyTestCase):
    def setUp(self):
        self.admin = self.make_admin()
        self.user = self.make_user()
        Printer.objects.all().delete()
        self.printer = Printer.objects.create(is_on=True, printer_name="Library Printer", location="Library")
        self.other_printer = Printer.objects.create(is_on=True, printer_name="Faculty Printer", location="Faculty")
        self.key = self.connect_station()
        self.heartbeat(self.key)
        self.printer.refresh_from_db()

    def upload(self, scan, key=None, content=None, name="scan.pdf"):
        content = numbered_pdf(5) if content is None else content
        return self.client.post(
            f"/api/printer/scans/{scan.id}/upload/",
            {"file": SimpleUploadedFile(name, content, content_type="application/pdf")},
            HTTP_AUTHORIZATION=f"Printer {key or self.key}",
        )

    def scanned_document(self, pages=5):
        scan = services.create_scan_request(self.user, self.printer)
        response = self.upload(scan, content=numbered_pdf(pages))
        self.assertEqual(response.status_code, 200, response.content)
        scan.refresh_from_db()
        return scan

    def pay(self, print_request, status="APPROVED"):
        payment = services.initiate_payment(print_request, self.user)
        services.apply_payment_notification(gateway_result(payment, status=status))
        print_request.refresh_from_db()
        return print_request


class ScanRequestTests(ScanTestCase):
    def test_only_printers_with_a_station_can_scan(self):
        self.assertEqual(list(services.scanners()), [self.printer])
        with self.assertRaisesMessage(services.WorkflowError, "no scanner"):
            services.create_scan_request(self.user, self.other_printer)

    def test_offline_printer_cannot_scan(self):
        self.heartbeat(self.key, status="OFFLINE")
        with self.assertRaisesMessage(services.WorkflowError, "offline"):
            services.create_scan_request(self.user, self.printer)

    def test_number_of_waiting_scans_is_limited(self):
        for _ in range(3):
            services.create_scan_request(self.user, self.printer)
        with self.assertRaisesMessage(services.WorkflowError, "already have scans waiting"):
            services.create_scan_request(self.user, self.printer)

    def test_web_flow_from_request_to_settings(self):
        self.client.login(username="alice", password=PASSWORD)
        response = self.client.get(reverse("scan_start"))
        self.assertContains(response, "Library Printer, Library")
        self.assertNotContains(response, "Faculty Printer")

        response = self.client.post(reverse("scan_start"), {"printer": self.printer.id})
        scan = ScanRequest.objects.get(user=self.user)
        self.assertRedirects(response, reverse("scan_status", args=[scan.id]))
        response = self.client.get(reverse("scan_status", args=[scan.id]))
        self.assertContains(response, "Waiting for your pages")
        self.assertContains(response, 'http-equiv="refresh"')
        self.assertContains(self.client.get(reverse("home")), f"Scan #{scan.id}")

        self.assertEqual(self.upload(scan).status_code, 200)
        scan.refresh_from_db()
        response = self.client.get(reverse("scan_status", args=[scan.id]))
        self.assertRedirects(response, reverse("print_settings", args=[scan.document_id]))
        response = self.client.get(reverse("print_settings", args=[scan.document_id]))
        self.assertContains(response, "Scan settings")
        self.assertContains(response, "Digital copy (PDF)")
        self.assertContains(response, "Includes scanning: 5 pages")

    def test_no_scanner_page(self):
        stations.disconnect_station(self.printer, self.admin)
        self.client.login(username="alice", password=PASSWORD)
        self.assertContains(self.client.get(reverse("scan_start")), "No printer can scan right now")

    def test_user_cancels_a_waiting_scan(self):
        scan = services.create_scan_request(self.user, self.printer)
        self.client.login(username="alice", password=PASSWORD)
        self.assertRedirects(self.client.post(reverse("scan_status", args=[scan.id])), reverse("home"))
        scan.refresh_from_db()
        self.assertEqual(scan.status, ScanRequest.STATUS_CANCELLED)
        self.assertEqual(self.upload(scan).status_code, 409)

    def test_other_users_cannot_see_a_scan(self):
        scan = services.create_scan_request(self.user, self.printer)
        self.make_user("mallory")
        self.client.login(username="mallory", password=PASSWORD)
        self.assertEqual(self.client.get(reverse("scan_status", args=[scan.id])).status_code, 404)

    def test_retention_expires_scans_nobody_did(self):
        scan = services.create_scan_request(self.user, self.printer)
        ScanRequest.objects.filter(pk=scan.pk).update(created_at=timezone.now() - timedelta(minutes=31))
        summary = services.cleanup_documents()
        scan.refresh_from_db()
        self.assertEqual((summary["expired_scans"], scan.status), (1, ScanRequest.STATUS_EXPIRED))
        self.assertTrue(AuditLog.objects.filter(event_type=AuditLog.EVENT_SCAN_CANCELLED).exists())


class StationScanApiTests(ScanTestCase):
    def test_station_lists_only_its_own_waiting_scans(self):
        scan = services.create_scan_request(self.user, self.printer)
        response = self.call("get", "/api/printer/scans/", self.key)
        self.assertEqual([(item["id"], item["owner"]) for item in response.json()], [(scan.id, "alice")])
        self.assertEqual(self.heartbeat(self.key).json()["waiting_scans"], 1)

        other_key = self.connect_station(self.other_printer)
        self.assertEqual(self.call("get", "/api/printer/scans/", other_key).json(), [])

    def test_upload_creates_a_scanned_document_for_the_student(self):
        scan = services.create_scan_request(self.user, self.printer)
        response = self.upload(scan, content=numbered_pdf(4))
        self.assertEqual(response.json(), {"id": scan.id, "status": "SCANNED", "pages": 4})

        scan.refresh_from_db()
        document = scan.document
        self.assertEqual((document.user, document.source, document.page_count), (self.user, Document.SOURCE_SCAN, 4))
        self.assertTrue(document.file_name.startswith(f"scan_{scan.id}_"))
        self.assertTrue(AuditLog.objects.filter(event_type=AuditLog.EVENT_DOCUMENT_SCANNED).exists())

    def test_a_scan_is_uploaded_once(self):
        scan = services.create_scan_request(self.user, self.printer)
        self.assertEqual(self.upload(scan).status_code, 200)
        self.assertEqual(self.upload(scan).status_code, 409)
        self.assertEqual(Document.objects.count(), 1)

    def test_another_printer_cannot_upload(self):
        scan = services.create_scan_request(self.user, self.printer)
        other_key = self.connect_station(self.other_printer)
        self.assertEqual(self.upload(scan, key=other_key).status_code, 404)
        self.assertEqual(self.client.post(f"/api/printer/scans/{scan.id}/upload/").status_code, 401)

    def test_upload_is_checked_like_any_document(self):
        scan = services.create_scan_request(self.user, self.printer)
        response = self.upload(scan, content=b"not a pdf")
        self.assertEqual(response.status_code, 400)
        scan.refresh_from_db()
        self.assertEqual(scan.status, ScanRequest.STATUS_WAITING)


class DigitalCopyTests(ScanTestCase):
    def test_digital_copy_only_is_complete_after_payment_and_keeps_the_file(self):
        scan = self.scanned_document(pages=5)
        print_request = services.create_print_request(
            self.user, scan.document, default_options(output="DIGITAL", page_range="2-3")
        )
        self.assertEqual((print_request.scan_fee, print_request.total_price), (Decimal("0.25"), Decimal("0.25")))

        self.pay(print_request)
        self.assertEqual(print_request.status, PrintRequest.STATUS_COMPLETED)
        self.assertFalse(PrintJob.objects.filter(print_request=print_request).exists())
        self.assertTrue(print_request.digital_copy_available)

        self.client.login(username="alice", password=PASSWORD)
        response = self.client.get(reverse("request_status", args=[print_request.id]))
        self.assertContains(response, "Download PDF")
        self.assertNotContains(response, "Print job")

        response = self.client.get(reverse("download_digital_copy", args=[print_request.id]))
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertEqual(page_texts(response.content), ["2", "3"])  # only the selected pages
        self.assertTrue(AuditLog.objects.filter(event_type=AuditLog.EVENT_DIGITAL_COPY_DOWNLOADED).exists())

    def test_no_download_before_payment_or_for_others(self):
        scan = self.scanned_document()
        print_request = services.create_print_request(self.user, scan.document, default_options(output="DIGITAL"))
        with self.assertRaisesMessage(services.WorkflowError, "after the payment"):
            services.digital_copy(print_request, self.user)

        self.make_user("mallory")
        self.client.login(username="mallory", password=PASSWORD)
        self.assertEqual(self.client.get(reverse("download_digital_copy", args=[print_request.id])).status_code, 404)

    def test_printed_copies_of_a_scan_come_out_of_the_scanning_printer(self):
        Printer.objects.filter(pk=self.other_printer.pk).update(printer_status=Printer.STATUS_AVAILABLE)
        # The other printer has a lower id, so it would be chosen without the scan rule.
        Printer.objects.filter(pk=self.printer.pk).update(printer_name="Z printer")
        scan = self.scanned_document(pages=5)
        print_request = services.create_print_request(
            self.user, scan.document, default_options(output="PRINT_AND_DIGITAL", copies=2, color_mode="BW")
        )
        self.assertEqual(print_request.total_price, Decimal("1.25"))  # scan 0.25 + 5 x 2 x 0.10

        self.pay(print_request)
        job = PrintJob.objects.get(print_request=print_request)
        self.assertEqual(job.printer, self.printer)

        services.start_next_print_job(self.printer)
        services.finish_print_job(job, True)
        print_request.refresh_from_db()
        self.assertEqual(print_request.status, PrintRequest.STATUS_COMPLETED)
        self.assertTrue(print_request.document.has_file())  # digital copy still downloadable

    def test_plain_print_requests_still_delete_the_file_after_printing(self):
        print_request = self.make_paid_request(self.user)
        job = services.start_next_print_job(self.printer)
        services.finish_print_job(job, True)
        print_request.refresh_from_db()
        self.assertFalse(print_request.document.has_file())

    def test_retention_deletes_digital_copies_after_the_retention_period(self):
        scan = self.scanned_document()
        print_request = self.pay(
            services.create_print_request(self.user, scan.document, default_options(output="DIGITAL"))
        )
        services.cleanup_documents()
        self.assertTrue(print_request.document.has_file())

        PrintRequest.objects.filter(pk=print_request.pk).update(updated_at=timezone.now() - timedelta(hours=25))
        services.cleanup_documents()
        print_request.refresh_from_db()
        self.assertFalse(print_request.document.has_file())
        self.assertFalse(print_request.digital_copy_available)

    def test_edit_can_switch_between_outputs(self):
        scan = self.scanned_document(pages=4)
        print_request = services.create_print_request(self.user, scan.document, default_options(output="DIGITAL"))
        services.update_print_request(print_request, default_options(output="PRINT", copies=1, color_mode="BW"), self.user)
        print_request.refresh_from_db()
        self.assertEqual((print_request.output, print_request.scan_fee, print_request.total_price),
                         ("PRINT", Decimal("0.20"), Decimal("0.60")))

    def test_gateway_gets_a_breakdown_that_adds_up(self):
        scan = self.scanned_document(pages=5)
        print_request = services.create_print_request(
            self.user, scan.document, default_options(output="PRINT_AND_DIGITAL", page_range="1-2", copies=3, color_mode="BW")
        )
        payment = services.initiate_payment(print_request, self.user)
        description, items = payment_gateways.checkout_details(payment)
        self.assertEqual(description, f"Chapify request #{print_request.id}: scan, digital copy and printing")
        self.assertEqual([item["amount"] for item in items], ["0.25", "0.60"])
        self.assertIn("2 pages x 3 copies", items[1]["label"])
        self.assertEqual(sum(Decimal(item["amount"]) for item in items), payment.amount)


class ScanApiTests(ScanTestCase):
    def setUp(self):
        super().setUp()
        self.client.login(username="alice", password=PASSWORD)

    def test_scan_and_order_a_digital_copy_through_the_api(self):
        self.assertEqual([item["id"] for item in self.client.get("/api/scanners/").json()], [self.printer.id])

        response = self.client.post("/api/scans/create/", {"printer": self.printer.id})
        self.assertEqual(response.status_code, 201)
        scan = ScanRequest.objects.get(pk=response.json()["id"])
        self.assertEqual(self.upload(scan).status_code, 200)

        body = self.client.get("/api/my/scans/").json()[0]
        self.assertEqual((body["status"], body["document"]["source"], body["document"]["page_count"]), ("SCANNED", "SCAN", 5))

        response = self.client.post(
            "/api/requests/create/",
            {"document": body["document"]["id"], "output": "DIGITAL", "page_range": "1",
             "copies": 1, "color_mode": "BW", "paper_format": "A4", "duplex_mode": "ONE_SIDED"},
        )
        self.assertEqual(response.status_code, 201, response.content)
        created = response.json()["print_request"]
        self.assertEqual((created["output"], created["scan_fee"], created["total_price"]), ("DIGITAL", "0.25", "0.25"))
        self.assertEqual(created["settings"]["page_range"], "1")

        print_request = self.pay(PrintRequest.objects.get(pk=created["id"]))
        response = self.client.get(f"/api/requests/{print_request.id}/digital-copy/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(page_texts(response.content), ["1"])
        self.assertTrue(self.client.get(f"/api/my/requests/{print_request.id}/").json()["digital_copy_available"])

    def test_api_page_range_is_checked_before_the_file_is_stored(self):
        response = self.client.post(
            "/api/requests/create/",
            {"file": pdf_file(pages=3), "page_range": "2-9", "copies": 1, "color_mode": "BW",
             "paper_format": "A4", "duplex_mode": "ONE_SIDED"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("page_range", response.json())
        self.assertFalse(Document.objects.exists())

    def test_api_upload_with_selection(self):
        response = self.client.post(
            "/api/requests/create/",
            {"file": pdf_file(pages=6), "page_range": "4-6", "copies": 1, "color_mode": "BW",
             "paper_format": "A4", "duplex_mode": "ONE_SIDED"},
        )
        body = response.json()["print_request"]
        self.assertEqual((body["document_pages"], body["total_price"], body["output"]), (3, "0.30", "PRINT"))

    def test_api_refuses_unclear_or_impossible_requests(self):
        base = {"copies": 1, "color_mode": "BW", "paper_format": "A4", "duplex_mode": "ONE_SIDED"}
        self.assertEqual(self.client.post("/api/requests/create/", base).status_code, 400)  # neither file nor document
        response = self.client.post("/api/requests/create/", {**base, "file": pdf_file(), "output": "DIGITAL"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("output", response.json())

        other = self.make_user("bob")
        foreign = self.make_document(other)
        response = self.client.post("/api/requests/create/", {**base, "document": foreign.id})
        self.assertEqual(response.status_code, 400)

    def test_api_cancel_scan(self):
        scan = services.create_scan_request(self.user, self.printer)
        response = self.client.post(f"/api/scans/{scan.id}/cancel/")
        self.assertEqual(response.json()["status"], "CANCELLED")
        self.assertEqual(self.client.post(f"/api/scans/{scan.id}/cancel/").status_code, 409)

    def test_api_refuses_printer_without_scanner(self):
        response = self.client.post("/api/scans/create/", {"printer": self.other_printer.id})
        self.assertEqual(response.status_code, 400)


class AdminScanViewTests(ScanTestCase):
    def test_admin_sees_waiting_scans(self):
        services.create_scan_request(self.user, self.printer)
        self.client.login(username="admin", password=PASSWORD)
        self.assertContains(self.client.get(reverse("admin_dashboard")), "Scans waiting")
        self.assertContains(self.client.get(reverse("admin_printers")), "1 scan waiting")


@override_settings(CHAPIFY_PAYMENT_GATEWAY="chapify_pay")
class ScanCheckoutTests(ScanTestCase):
    def test_line_items_are_sent_to_chapify_pay(self):
        scan = self.scanned_document(pages=2)
        print_request = services.create_print_request(self.user, scan.document, default_options(output="DIGITAL"))
        payment = services.initiate_payment(print_request, self.user)
        reply = {"id": "cs_test_1", "url": "http://127.0.0.1:8001/pay/cs_test_1/", "expires_at": 4102444800}
        with mock.patch.object(payment_gateways, "http_request", return_value=(201, reply)) as http:
            payment_gateways.ChapifyPayGateway().create_checkout(payment, "http://x/ok", "http://x/cancel")
        body = http.call_args.kwargs["json_body"]
        self.assertEqual(body["line_items"], [{"label": "Scanning, 2 pages", "amount": "0.10"}])
        self.assertEqual(body["description"], f"Chapify request #{print_request.id}: scan to digital copy")
        json.dumps(body)  # serialisable
