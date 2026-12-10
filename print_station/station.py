"""The print station's work loop.

    every few seconds: heartbeat (status, paper, toner), list waiting scans
    when the operator scans: read the chosen file, scan it, upload it to Chapify
    when available:    ask for the next job
    for each job:      download the PDF, check its SHA-256 hash, print the
                       selected pages, report "complete" or "fail", write a receipt

The document is kept in memory only while it is printed and is never written
to disk; the receipt contains job details, not the document. The same holds
for scans: the scanned pages go to Chapify and are not kept by the station.
"""

import hashlib
import json
import queue
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .client import MAX_SCAN_BYTES, ApiError, ConnectionProblem
from .device import STATUS_AVAILABLE, sides_and_sheets


def describe_pages(job):
    """ "12 page(s)" or "pages 1-3,5 (4 of 12)" for logs and the window."""
    if job.get("page_range"):
        return f"pages {job['page_range']} ({job['pages']} of {job.get('document_pages', '?')})"
    return f"{job['pages']} page(s)"


class Station:
    def __init__(
        self,
        client,
        device,
        poll_interval=3.0,
        heartbeat_interval=10.0,
        receipts_dir=None,
        on_event=None,
        clock=time.monotonic,
    ):
        self.client = client
        self.device = device
        self.poll_interval = poll_interval
        self.heartbeat_interval = heartbeat_interval
        self.receipts_dir = Path(receipts_dir) if receipts_dir else None
        self.on_event = on_event or (lambda kind, data: None)
        self.clock = clock
        self.connected = False
        self.printer = None  # {"id", "name", "location", "status"} from Chapify
        self.current_job = None
        self.current_scan = None
        self._last_problem = ""
        self._ever_connected = False
        self.waiting_scans = []  # [{"id", "owner", "created_at"}] at this printer
        self._scan_queue = queue.Queue()  # (scan id or None, path) chosen by the operator
        self._last_heartbeat = None
        self.stop_event = threading.Event()
        self._wakeup = threading.Event()

    # --- events (for the window or the console) ---------------------------------

    def emit(self, kind, **data):
        self.on_event(kind, data)

    def log(self, message):
        self.emit("log", message=message)

    # --- heartbeat --------------------------------------------------------------

    def heartbeat(self):
        status, message = self.device.status()
        try:
            reply = self.client.heartbeat(
                status, message, self.device.paper_sheets, self.device.toner_level()
            )
        except ConnectionProblem as error:
            self._set_connected(False, str(error))
            return False
        except ApiError as error:
            self._set_connected(False, f"Chapify refused the station: {error.detail}")
            return False

        self._last_heartbeat = self.clock()
        self.printer = reply["printer"]
        self._set_connected(True, "")
        self.emit("heartbeat", printer=self.printer, queued=reply.get("queued_jobs", 0), status=status, message=message)
        self.refresh_scans(reply.get("waiting_scans"))
        return True

    def refresh_scans(self, count=None):
        """Fetch the scans waiting at this printer (skipped when the heartbeat says there are none)."""
        if count == 0:
            scans = []
        else:
            try:
                scans = self.client.waiting_scans()
            except (ConnectionProblem, ApiError) as error:
                self.log(f"Could not list waiting scans: {getattr(error, 'detail', error)}")
                return
        if scans != self.waiting_scans:
            self.waiting_scans = scans
            self.emit("scans", scans=scans)

    def request_heartbeat(self):
        """Send the state at the next opportunity (after an operator action)."""
        self._last_heartbeat = None
        self._wakeup.set()

    def heartbeat_if_due(self):
        if self._last_heartbeat is None or self.clock() - self._last_heartbeat >= self.heartbeat_interval:
            self.heartbeat()

    def _set_connected(self, connected, problem):
        # Report every change, and also a new reason while still not connected
        # (the first failure at start-up would otherwise never be shown).
        changed = connected != self.connected
        if not changed and (connected or problem == self._last_problem):
            return
        was_connected_before = self._ever_connected
        self.connected = connected
        self._last_problem = "" if connected else problem
        self._ever_connected = self._ever_connected or connected
        self.emit("connection", connected=connected, problem=problem)
        if connected:
            self.log("Connected to Chapify.")
        elif was_connected_before and changed:
            self.log(f"Connection lost. {problem}")
        else:
            self.log(f"Cannot connect to Chapify. {problem}")

    # --- jobs -------------------------------------------------------------------

    def step(self):
        """One cycle: heartbeat if due, scans the operator started, then at most one job.

        Returns True if a scan or a job was processed.
        """
        self.heartbeat_if_due()

        if self.connected and self.process_scans():
            return True

        if not self.connected or self.device.status()[0] != STATUS_AVAILABLE:
            return False

        try:
            job = self.client.next_job()
        except ConnectionProblem as error:
            self._set_connected(False, str(error))
            return False
        except ApiError as error:
            if error.status == 409:
                # Chapify still considers the printer unavailable: report our state now.
                self.heartbeat()
            else:
                self.log(f"Could not take a job: {error.detail}")
            return False

        if job is None:
            return False

        self.process(job)
        return True

    def process(self, job):
        self.current_job = job
        sides, sheets = sides_and_sheets(job)
        self.emit("job_started", job=job, sides=sides, sheets=sheets)
        self.log(
            f"Job #{job['id']}{' (resumed)' if job.get('resumed') else ''}: {job['file_name']} for "
            f"{job['owner']}, {describe_pages(job)} x {job['copies']}, {job['color_mode']}, "
            f"{job['paper_format']}, {job['duplex_mode']}."
        )
        started = datetime.now(timezone.utc)

        try:
            outcome = self._print(job)
            if outcome.success:
                self.client.complete(job["id"])
                self.log(f"Job #{job['id']} printed: {outcome.sides_printed} side(s) on {outcome.sheets_used} sheet(s).")
            else:
                self.client.fail(job["id"], outcome.reason)
                self.log(f"Job #{job['id']} failed: {outcome.reason}.")
        except ConnectionProblem as error:
            # Chapify's watchdog fails the job if the station stays away.
            self._set_connected(False, str(error))
            self.emit("job_finished", job=job, success=False, reason="Connection lost")
            self.current_job = None
            return
        except ApiError as error:
            self.log(f"Chapify did not accept the result of job #{job['id']}: {error.detail}")
            self.emit("job_finished", job=job, success=False, reason=error.detail)
            self.current_job = None
            return

        self._write_receipt(job, outcome, started)
        self.emit("job_finished", job=job, success=outcome.success, reason=outcome.reason)
        self.current_job = None
        self.heartbeat()

    def _print(self, job):
        from .device import PrintOutcome

        document = self.client.download(job["document_url"])

        if len(document) != job["document_size"] or hashlib.sha256(document).hexdigest() != job["document_sha256"]:
            return PrintOutcome(False, "The downloaded document is damaged (size or SHA-256 hash mismatch)")

        def progress(side, total):
            self.emit("progress", job=job, side=side, total=total)
            self.heartbeat_if_due()

        try:
            return self.device.print_job(job, document, on_progress=progress)
        finally:
            del document  # never written to disk

    # --- scanning -------------------------------------------------------------

    def queue_scan(self, path, scan_id=None):
        """Operator action: scan the file at ``path`` for scan ``scan_id``.

        ``scan_id`` None means the oldest scan waiting at this printer. The
        work happens in the station thread (see process_scans).
        """
        self._scan_queue.put((scan_id, str(path)))
        self._wakeup.set()

    def process_scans(self):
        """Do the scans the operator started. Returns True if any was processed."""
        processed = False
        while True:
            try:
                scan_id, path = self._scan_queue.get_nowait()
            except queue.Empty:
                return processed
            processed = True
            self.scan(scan_id, path)

    def scan(self, scan_id, path):
        """Scan the paper (the file at ``path``) for a waiting scan and send it to Chapify."""
        if scan_id is None:
            self.refresh_scans()
            if not self.waiting_scans:
                self.log("No scan is waiting at this printer; nothing was scanned.")
                self.emit("scan_finished", scan=None, success=False, reason="No scan is waiting")
                return False
            scan_id = self.waiting_scans[0]["id"]

        scan = next((item for item in self.waiting_scans if item["id"] == scan_id), {"id": scan_id, "owner": "?"})
        self.current_scan = scan
        name = Path(path).name
        self.emit("scan_started", scan=scan, file_name=name)
        self.log(f"Scan #{scan_id} for {scan['owner']}: scanning {name}.")

        try:
            original = self._read_original(path)
            outcome = self.device.scan(original, on_progress=lambda page, total: self._scan_progress(scan, page, total))
            if not outcome.success:
                return self._scan_failed(scan, outcome.reason)
            result = self.client.upload_scan(scan_id, name, outcome.content)
        except (OSError, ValueError) as error:
            return self._scan_failed(scan, str(error))
        except ConnectionProblem as error:
            self._set_connected(False, str(error))
            return self._scan_failed(scan, "Connection lost")
        except ApiError as error:
            return self._scan_failed(scan, f"Chapify refused the scan: {error.detail}")
        finally:
            original = None  # the scanned pages are not kept by the station

        self.log(f"Scan #{scan_id} sent to Chapify: {result['pages']} page(s) for {scan['owner']}.")
        self._write_scan_receipt(scan, name, result)
        self.emit("scan_finished", scan=scan, success=True, reason="", pages=result["pages"])
        self.current_scan = None
        self.refresh_scans()
        return True

    @staticmethod
    def _read_original(path):
        path = Path(path)
        size = path.stat().st_size
        if size > MAX_SCAN_BYTES:
            raise ValueError(f"The file is {size / 1048576:.1f} MB; Chapify accepts at most 5 MB")
        return path.read_bytes()

    def _scan_progress(self, scan, page, total):
        self.emit("scan_progress", scan=scan, page=page, total=total)
        self.heartbeat_if_due()

    def _scan_failed(self, scan, reason):
        self.log(f"Scan #{scan['id']} failed: {reason}.")
        self.emit("scan_finished", scan=scan, success=False, reason=reason)
        self.current_scan = None
        return False

    def _write_scan_receipt(self, scan, file_name, result):
        if self.receipts_dir is None:
            return
        self.receipts_dir.mkdir(parents=True, exist_ok=True)
        receipt = {
            "scan": scan["id"],
            "printer": (self.printer or {}).get("name"),
            "owner": scan["owner"],
            "original": file_name,
            "pages": result["pages"],
            "result": "sent to Chapify",
            "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        path = self.receipts_dir / f"scan-{scan['id']}.json"
        path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")

    def _write_receipt(self, job, outcome, started):
        if self.receipts_dir is None:
            return
        self.receipts_dir.mkdir(parents=True, exist_ok=True)
        receipt = {
            "job": job["id"],
            "print_request": job["print_request"],
            "printer": (self.printer or {}).get("name"),
            "owner": job["owner"],
            "file_name": job["file_name"],
            "settings": {key: job.get(key) for key in ("pages", "page_range", "copies", "color_mode", "paper_format", "duplex_mode")},
            "result": "printed" if outcome.success else "failed",
            "reason": outcome.reason,
            "sides_printed": outcome.sides_printed,
            "sheets_used": outcome.sheets_used,
            "started_at": started.isoformat(timespec="seconds"),
            "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        path = self.receipts_dir / f"job-{job['id']}.json"
        path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")

    # --- running ----------------------------------------------------------------

    def run_once(self):
        """Heartbeat, queued scans, then print every job that is waiting. Returns the number processed."""
        self.heartbeat()
        processed = 0
        while self.step():
            processed += 1
        return processed

    def run_forever(self):
        self.log("Print station started.")
        while not self.stop_event.is_set():
            try:
                worked = self.step()
            except Exception as error:  # keep the station alive; report the problem
                self.log(f"Unexpected error: {error!r}")
                worked = False
            if not worked:
                self._wakeup.wait(self.poll_interval)
                self._wakeup.clear()
        self.log("Print station stopped.")

    def stop(self):
        self.stop_event.set()
        self._wakeup.set()
