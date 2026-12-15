"""Printers switched on and off in Chapify, the printer hub, and the request details page."""

import shutil
import tempfile
import time

from django.test import LiveServerTestCase, override_settings
from django.urls import reverse

from printing import organizations, services, stations
from printing.models import Printer, PrintJob, PrintRequest, ScanRequest
from printing.printer_hub import PrinterHub

from .base import ChapifyTestCase, default_options


class PrinterPowerTests(ChapifyTestCase):
    def setUp(self):
        self.admin = self.make_admin()
        self.user = self.make_user()
        self.printer = Printer.objects.create(printer_name="Hall Printer", location="Hall")

    def heartbeat(self, key, status="AVAILABLE"):
        return self.client.post(
            "/api/printer/heartbeat/",
            data={"status": status},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Printer {key}",
        )

    def test_new_printers_are_off_and_hidden_from_customers(self):
        self.assertFalse(self.printer.is_on)
        self.assertFalse(services.add_printer("New", "Lobby", self.admin, "EE", "Tartu").is_on)
        self.assertNotIn(self.printer, organizations.printers_for(self.user))

        with self.assertRaisesMessage(services.WorkflowError, "switched off"):
            services.create_print_request(self.user, self.make_document(self.user), default_options(printer=self.printer))

        self.client.force_login(self.user)
        names = [item["printer_name"] for item in self.client.get(reverse("api_printers")).json()]
        self.assertNotIn("Hall Printer", names)

    def test_a_printer_that_is_off_stays_offline_whatever_its_station_reports(self):
        key = stations.issue_station_key(self.printer, self.admin)
        self.assertEqual(self.heartbeat(key).status_code, 200)
        self.printer.refresh_from_db()
        self.assertEqual((self.printer.printer_status, self.printer.reported_status), ("OFFLINE", "AVAILABLE"))

        # Switching on uses what the connected station last reported, at once.
        services.set_printer_power([self.printer], True, self.admin)
        self.printer.refresh_from_db()
        self.assertEqual(self.printer.printer_status, Printer.STATUS_AVAILABLE)
        self.assertIn(self.printer, organizations.printers_for(self.user))

        services.set_printer_power([self.printer], False, self.admin)
        self.printer.refresh_from_db()
        self.assertEqual(self.printer.printer_status, Printer.STATUS_OFFLINE)

    def test_switching_on_without_a_station_leaves_it_offline(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse("admin_printer_power", args=[self.printer.pk]), {"power": "on"}, follow=True)
        self.assertContains(response, "no print station is connected")
        self.printer.refresh_from_db()
        self.assertTrue(self.printer.is_on)
        self.assertEqual(self.printer.printer_status, Printer.STATUS_OFFLINE)

    def test_switching_off_lets_the_running_job_finish_and_cancels_waiting_scans(self):
        Printer.objects.filter(pk=self.printer.pk).update(is_on=True, printer_status=Printer.STATUS_AVAILABLE)
        self.printer.refresh_from_db()
        print_request = self.make_paid_request(self.user, printer=self.printer)
        job = services.start_next_print_job(self.printer)
        self.assertEqual(job.print_request, print_request)

        Printer.objects.filter(pk=self.printer.pk).update(station_key_hash="x" * 64)
        scan = ScanRequest.objects.create(user=self.user, printer=self.printer)

        services.set_printer_power([self.printer], False, self.admin)
        self.printer.refresh_from_db()
        self.assertEqual(self.printer.printer_status, Printer.STATUS_BUSY)  # still printing

        services.finish_print_job(job, True)
        self.printer.refresh_from_db()
        self.assertEqual(self.printer.printer_status, Printer.STATUS_OFFLINE)
        scan.refresh_from_db()
        self.assertEqual(scan.status, ScanRequest.STATUS_EXPIRED)

    def test_switch_all_applies_to_the_filtered_printers_only(self):
        Printer.objects.create(printer_name="Riga", location="Mall", country="LV")
        self.client.force_login(self.admin)
        self.client.post(reverse("admin_printers_power"), {"power": "on", "country": "LV"})
        self.assertEqual(set(Printer.objects.filter(is_on=True).values_list("country", flat=True)) - {"LT"}, {"LV"})
        self.printer.refresh_from_db()
        self.assertFalse(self.printer.is_on)

        page = self.client.get(reverse("admin_printers")).content.decode()
        self.assertIn("Turn on", page)
        self.assertIn("Switch all on", page)

    def test_customers_cannot_switch_printers(self):
        self.client.force_login(self.user)
        for url, data in (
            (reverse("admin_printer_power", args=[self.printer.pk]), {"power": "on"}),
            (reverse("admin_printers_power"), {"power": "on"}),
        ):
            self.assertIn(self.client.post(url, data).status_code, (302, 403))
        self.printer.refresh_from_db()
        self.assertFalse(self.printer.is_on)


class RequestDetailTests(ChapifyTestCase):
    def setUp(self):
        self.admin = self.make_admin()
        self.user = self.make_user()
        self.client.force_login(self.admin)

    def page(self, print_request):
        return self.client.get(reverse("admin_request_detail", args=[print_request.pk]))

    def test_unpaid_request(self):
        print_request = self.make_request(self.user)
        response = self.page(print_request)
        self.assertContains(response, "Waiting for the customer to pay")
        self.assertContains(response, "has not started a payment")
        self.assertContains(response, "lecture_notes.pdf")

    def test_paid_request_waiting_for_a_printer_that_is_off(self):
        printer = Printer.objects.get(pk=self.printer_id())
        print_request = self.make_paid_request(self.user, printer=printer)
        Printer.objects.filter(pk=printer.pk).update(is_on=False, printer_status=Printer.STATUS_OFFLINE)
        response = self.page(print_request)
        self.assertContains(response, "waiting in the queue")
        self.assertContains(response, "is switched off")
        self.assertContains(response, "Payment confirmed")  # timeline

    def test_failed_request_explains_and_prints_again(self):
        print_request = self.make_paid_request(self.user)
        job = self.station_print(success=False, reason="No toner.")
        response = self.page(print_request)
        self.assertContains(response, "Printing failed")
        self.assertContains(response, "No toner.")
        self.assertContains(response, "Print again")

        response = self.client.post(reverse("admin_retry_print_job", args=[job.pk]), {"back": "request"})
        self.assertRedirects(response, reverse("admin_request_detail", args=[print_request.pk]))
        job.refresh_from_db()
        self.assertEqual(job.job_status, PrintJob.STATUS_QUEUED)

    def test_completed_and_cancelled_requests(self):
        completed = self.make_paid_request(self.user)
        self.station_print()
        self.assertContains(self.page(completed), "Printed on")

        cancelled = self.make_request(self.user)
        services.cancel_print_request(cancelled, self.user)
        response = self.page(cancelled)
        self.assertContains(response, "Cancelled")
        self.assertContains(response, "cancel")

    def test_list_links_to_details_and_customers_are_refused(self):
        print_request = self.make_request(self.user)
        self.assertContains(
            self.client.get(reverse("admin_requests")), reverse("admin_request_detail", args=[print_request.pk])
        )
        self.client.force_login(self.user)
        self.assertEqual(self.page(print_request).status_code, 403)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class PrinterHubTests(LiveServerTestCase):
    """The hub pairs printers and runs real print stations against a live Chapify server.

    The stations are stepped from the test (threaded=False) instead of running in
    their own threads, so that the test database is used by one thread at a time.
    """

    def setUp(self):
        self.media = tempfile.mkdtemp(prefix="chapify-hub-media-")
        override = override_settings(MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)
        self.addCleanup(shutil.rmtree, self.media, True)

        self.helper = ChapifyTestCase()
        self.user = self.helper.make_user()
        self.admin = self.helper.make_admin()
        Printer.objects.all().delete()
        self.hub_log = []
        self.kaunas = Printer.objects.create(printer_name="Kaunas", location="Mall")
        self.riga = Printer.objects.create(printer_name="Riga", location="Mall", country="LV")
        self.hub = PrinterHub(
            self.live_server_url, seconds_per_page=0, scan_after_seconds=0,
            poll_interval=0.1, heartbeat_interval=0, log=self.hub_log.append,
            # Stations work only inside wait_for(): the in-memory test database
            # must not be used by two threads at the same time.
            threaded=False,
        )
        self.addCleanup(self.hub.stop)

    def wait_for(self, check, seconds=15):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.hub.sync()
            self.hub.step()
            if check():
                return True
            time.sleep(0.05)
        self.fail("timed out; hub log:\n" + "\n".join(self.hub_log[-30:]))

    def test_hub_pairs_printers_which_are_switched_on_in_chapify(self):
        self.assertEqual(self.hub.sync(), 2)
        self.wait_for(lambda: all(stations.is_connected(p) for p in Printer.objects.all()))
        self.assertEqual(set(Printer.objects.values_list("printer_status", flat=True)), {"OFFLINE"})  # still off

        services.set_printer_power([self.kaunas], True, self.admin)
        self.wait_for(lambda: Printer.objects.get(pk=self.kaunas.pk).printer_status == "AVAILABLE")
        print_request = self.helper.make_paid_request(self.user, printer=Printer.objects.get(pk=self.kaunas.pk))
        self.wait_for(lambda: PrintRequest.objects.get(pk=print_request.pk).status == PrintRequest.STATUS_COMPLETED)

    def test_hub_scans_for_a_waiting_customer(self):
        self.hub.sync()
        self.wait_for(lambda: stations.is_connected(Printer.objects.get(pk=self.riga.pk)))
        services.set_printer_power([self.riga], True, self.admin)
        self.wait_for(lambda: Printer.objects.get(pk=self.riga.pk).printer_status == "AVAILABLE")
        scan = services.create_scan_request(self.user, Printer.objects.get(pk=self.riga.pk))
        self.wait_for(lambda: ScanRequest.objects.get(pk=scan.pk).status == ScanRequest.STATUS_SCANNED)

    def test_hub_leaves_printers_with_their_own_station_alone(self):
        key = stations.issue_station_key(self.kaunas, self.admin)
        stations.record_heartbeat(Printer.objects.get(pk=self.kaunas.pk), "AVAILABLE")
        self.assertEqual(self.hub.sync(), 1)  # only Riga
        self.assertEqual(stations.printer_for_key(key), Printer.objects.get(pk=self.kaunas.pk))

        # A new key for a hub printer (a separate station takes over): the hub lets go.
        self.wait_for(lambda: stations.is_connected(Printer.objects.get(pk=self.riga.pk)))
        stations.issue_station_key(Printer.objects.get(pk=self.riga.pk), self.admin)
        self.assertEqual(self.hub.sync(), 0)
