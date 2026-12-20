"""Printer hub: simulates the devices of every printer at once, for the demonstration.

In a real deployment every printer has its own print station next to it
(``python -m print_station``), installed and paired once by a technician.
For the demonstration all 16 printers are simulated on one computer, so the
hub does that installation step itself: it pairs every printer that has no
running print station (it creates the station key, as an installer would)
and runs a print station for it in a background thread.

The stations still talk to Chapify only through the printer API over HTTP,
exactly like a separate station. Chapify decides whether a printer is on;
the hub only simulates the hardware next to it:

- a printer switched off in Chapify gets no jobs (the station keeps reporting);
- a scan waiting at a printer is scanned after a few seconds, as if the
  customer had put the paper on the glass;
- a printer for which an administrator creates a key ("Use a separate print
  station") is left to that station; "Disconnect" gives it back to the hub.
"""

import threading
import time
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.utils import timezone

from print_station import VERSION
from print_station.client import ChapifyClient
from print_station.device import SimulatedPrinter
from print_station.station import Station

from . import stations
from .models import Printer
from .sample_pdf import numbered_pdf

HUB_NAME = f"Chapify Printer Hub {VERSION}"


_print_lock = threading.Lock()
QUIET = ("Print station started.", "Print station stopped.")


def _log(message):
    with _print_lock:
        print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)


class ManagedPrinter:
    """One simulated printer: its key, its print station and the thread running it."""

    def __init__(self, printer, key, station):
        self.printer_id = printer.pk
        self.name = printer.printer_name
        self.key_hash = stations.hash_key(key)
        self.station = station
        self.thread = threading.Thread(target=station.run_forever, name=f"station-{printer.pk}", daemon=True)
        self.scans_started = set()

    def start(self):
        self.thread.start()

    def stop(self):
        self.station.stop()


class PrinterHub:
    def __init__(
        self,
        server,
        seconds_per_page=0.5,
        scan_after_seconds=5.0,
        poll_interval=3.0,
        heartbeat_interval=5.0,
        paper_sheets=500,
        scan_file=None,
        log=_log,
        threaded=True,
    ):
        self.server = server
        self.seconds_per_page = seconds_per_page
        self.scan_after_seconds = scan_after_seconds
        self.poll_interval = poll_interval
        self.heartbeat_interval = heartbeat_interval
        self.paper_sheets = paper_sheets
        self.log = log
        # threaded=False: the stations do nothing until step() is called (tests).
        self.threaded = threaded
        self.managed = {}  # printer id -> ManagedPrinter
        self.first_sync = True
        self.scan_file = Path(scan_file) if scan_file else None

    # --- pairing ------------------------------------------------------------------

    def sync(self):
        """Pair new printers, let go of printers another station took over. Returns the number managed."""
        now = timezone.now()
        printers = {printer.pk: printer for printer in Printer.objects.all()}

        for printer_id, managed in list(self.managed.items()):
            printer = printers.get(printer_id)
            if printer is None or printer.station_key_hash != managed.key_hash:
                managed.stop()
                del self.managed[printer_id]
                reason = "was deleted" if printer is None else "has another station or was disconnected"
                self.log(f"{managed.name}: {reason}; the hub stopped simulating it.")

        for printer in printers.values():
            if printer.pk not in self.managed and self._should_pair(printer, now):
                self._pair(printer)

        self.first_sync = False

        self._start_waiting_scans()
        return len(self.managed)

    def _should_pair(self, printer, now):
        """Which printers the hub simulates.

        - A printer with no station key (new, or disconnected by an administrator).
        - A printer an earlier hub ran: at start-up at once (that hub was stopped,
          its connection only looks fresh for a minute), later once it is silent.
        A printer whose key an administrator created for a separate print station
        is left to that station, connected or not.
        """
        if not printer.has_station:
            return True
        if printer.station_info.startswith("Chapify Printer Hub"):
            return self.first_sync or not stations.is_connected(printer, now)
        return False

    def _pair(self, printer):
        key = stations.issue_station_key(printer, actor=None, by="The printer hub")
        device = SimulatedPrinter(
            paper_sheets=self.paper_sheets,
            seconds_per_page=self.seconds_per_page,
            seconds_per_scan_page=self.seconds_per_page,
        )
        name = printer.printer_name
        station = Station(
            ChapifyClient(self.server, key, station_name=HUB_NAME),
            device,
            poll_interval=self.poll_interval,
            heartbeat_interval=self.heartbeat_interval,
            on_event=lambda kind, data: (
                self.log(f"{name}: {data['message']}")
                if kind == "log" and data["message"] not in QUIET else None
            ),
        )
        managed = ManagedPrinter(printer, key, station)
        self.managed[printer.pk] = managed
        if self.threaded:
            managed.start()
        self.log(f"{name}: paired ({printer.place}, {'on' if printer.is_on else 'off'}).")

    # --- scanning -------------------------------------------------------------------

    def _original(self):
        if self.scan_file is None:
            # A two-page document stands for the paper the customer puts on the scanner.
            folder = Path(settings.MEDIA_ROOT) / "printer_hub"
            folder.mkdir(parents=True, exist_ok=True)
            self.scan_file = folder / "scanned_original.pdf"
            if not self.scan_file.exists():
                self.scan_file.write_bytes(numbered_pdf(2, title="Paper document scanned at the printer"))
        return self.scan_file

    def _start_waiting_scans(self):
        for managed in self.managed.values():
            for scan in managed.station.waiting_scans:
                if scan["id"] in managed.scans_started:
                    continue
                waited = (timezone.now() - _parse_time(scan["created_at"])).total_seconds()
                if waited >= self.scan_after_seconds:
                    managed.scans_started.add(scan["id"])
                    managed.station.queue_scan(self._original(), scan["id"])
                    self.log(f"{managed.name}: {scan['owner']} put a document on the scanner.")

    # --- running ----------------------------------------------------------------------

    def run_forever(self, check_every=5.0):
        self.log(f"{HUB_NAME} started; Chapify at {self.server}. Press Ctrl+C to stop.")
        try:
            while True:
                self.sync()
                self._settle_pending()
                time.sleep(check_every)
        finally:
            self.stop()

    def _settle_pending(self):
        """Retry charging or releasing payments whose gateway call failed earlier."""
        from . import settlement

        try:
            settled = settlement.settle_pending()
        except Exception as error:  # the hub must keep the printers running
            self.log(f"Settling payments failed: {error}")
            return
        if settled:
            self.log(f"Settled {settled} payment(s) after an earlier gateway error.")

    def step(self):
        """Without threads: one work cycle of every station (heartbeat, scans, one job)."""
        for managed in list(self.managed.values()):
            managed.station.step()

    def stop(self):
        for managed in self.managed.values():
            managed.stop()
        for managed in self.managed.values():
            if managed.thread.is_alive():
                managed.thread.join(timeout=5)
        self.managed.clear()


def _parse_time(value):
    from django.utils.dateparse import parse_datetime

    parsed = parse_datetime(value) if isinstance(value, str) else value
    return parsed if parsed is not None else timezone.now()
