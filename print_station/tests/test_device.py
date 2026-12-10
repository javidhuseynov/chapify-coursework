"""Unit tests for the simulated printer (no server needed)."""

import random
import unittest

from print_station.client import check_server_url, encode_multipart
from print_station.device import SimulatedPrinter, estimate_pages, sides_and_sheets
from print_station.station import describe_pages

PDF = b"%PDF-1.7\n..."


def job(**overrides):
    values = {"pages": 5, "copies": 2, "color_mode": "BW", "paper_format": "A4", "duplex_mode": "ONE_SIDED"}
    values.update(overrides)
    return values


def printer(**kwargs):
    kwargs.setdefault("seconds_per_page", 0)
    kwargs.setdefault("sleep", lambda seconds: None)
    return SimulatedPrinter(**kwargs)


class SheetCountTests(unittest.TestCase):
    def test_one_sided_uses_one_sheet_per_page(self):
        self.assertEqual(sides_and_sheets(job()), (10, 10))

    def test_double_sided_halves_paper_per_copy(self):
        self.assertEqual(sides_and_sheets(job(duplex_mode="DOUBLE_SIDED")), (10, 6))  # 3 sheets x 2 copies


class PrintingTests(unittest.TestCase):
    def test_successful_job_uses_paper_and_toner(self):
        device = printer()
        progress = []
        outcome = device.print_job(job(duplex_mode="DOUBLE_SIDED"), PDF, lambda side, total: progress.append(side))

        self.assertTrue(outcome.success)
        self.assertEqual((outcome.sides_printed, outcome.sheets_used), (10, 6))
        self.assertEqual(device.paper_sheets, 494)
        self.assertLess(device.toner_percent, 100)
        self.assertEqual(progress, list(range(1, 11)))

    def test_colour_uses_more_toner(self):
        bw, colour = printer(), printer()
        bw.print_job(job(), PDF)
        colour.print_job(job(color_mode="COLOR"), PDF)
        self.assertLess(colour.toner_percent, bw.toner_percent)

    def test_not_enough_paper_fails_before_printing(self):
        device = printer(paper_sheets=4)
        outcome = device.print_job(job(), PDF)

        self.assertFalse(outcome.success)
        self.assertIn("Not enough paper", outcome.reason)
        self.assertEqual(device.paper_sheets, 4)

    def test_out_of_paper_is_an_error_until_loaded(self):
        device = printer(paper_sheets=0)
        self.assertEqual(device.status()[0], "ERROR")
        device.load_paper()
        self.assertEqual(device.status()[0], "AVAILABLE")

    def test_jam_stops_the_job_and_needs_the_operator(self):
        device = printer(rng=random.Random(1))
        device.jam_next_job = True
        outcome = device.print_job(job(), PDF)

        self.assertFalse(outcome.success)
        self.assertIn("Paper jam", outcome.reason)
        self.assertEqual(device.status()[0], "ERROR")
        self.assertFalse(device.jam_next_job)
        device.clear_jam()
        self.assertEqual(device.status()[0], "AVAILABLE")

    def test_non_pdf_is_refused(self):
        outcome = printer().print_job(job(), b"MZ\x90 not a pdf")
        self.assertFalse(outcome.success)
        self.assertIn("not a PDF", outcome.reason)

    def test_switched_off_printer_is_offline(self):
        device = printer()
        device.set_online(False)
        self.assertEqual(device.status()[0], "OFFLINE")


class ServerAddressTests(unittest.TestCase):
    def test_plain_http_is_allowed_only_locally_without_warning(self):
        self.assertIsNone(check_server_url("http://127.0.0.1:8000"))
        self.assertIsNone(check_server_url("https://print.example.org"))
        self.assertIn("not encrypted", check_server_url("http://print.example.org"))

    def test_invalid_address_is_refused(self):
        with self.assertRaises(ValueError):
            check_server_url("ftp://example.org")


class ScannerTests(unittest.TestCase):
    PDF3 = b"%PDF-1.4\n1 0 obj << /Type /Pages /Count 3 >>\n" + b"<< /Type /Page >>\n" * 3

    def test_page_estimate_ignores_the_pages_tree(self):
        self.assertEqual(estimate_pages(self.PDF3), 3)
        self.assertEqual(estimate_pages(b"%PDF-1.4 no pages"), 1)

    def test_scan_reports_progress_per_page(self):
        progress = []
        outcome = printer().scan(self.PDF3, lambda page, total: progress.append((page, total)))
        self.assertTrue(outcome.success)
        self.assertEqual((outcome.pages, outcome.content), (3, self.PDF3))
        self.assertEqual(progress, [(1, 3), (2, 3), (3, 3)])

    def test_scanner_needs_power_but_not_paper(self):
        device = printer(paper_sheets=0)
        self.assertTrue(device.scan(self.PDF3).success)
        device.set_online(False)
        self.assertIn("switched off", device.scan(self.PDF3).reason)

    def test_scanner_refuses_files_that_are_not_pdf(self):
        self.assertFalse(printer().scan(b"hello").success)


class StationTextTests(unittest.TestCase):
    def test_page_selection_is_described(self):
        self.assertEqual(describe_pages({"pages": 4, "page_range": ""}), "4 page(s)")
        self.assertEqual(
            describe_pages({"pages": 4, "page_range": "1-3,5", "document_pages": 9}), "pages 1-3,5 (4 of 9)"
        )

    def test_multipart_body(self):
        body, content_type = encode_multipart({"file": ('a"b.pdf', b"%PDF-data", "application/pdf")})
        boundary = content_type.split("boundary=")[1]
        self.assertTrue(content_type.startswith("multipart/form-data; boundary=chapify-"))
        self.assertIn(b'name="file"; filename="ab.pdf"', body)
        self.assertIn(b"%PDF-data\r\n--" + boundary.encode() + b"--", body)
