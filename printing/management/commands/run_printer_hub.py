import os

from django.core.management.base import BaseCommand

from printing.printer_hub import PrinterHub


class Command(BaseCommand):
    help = (
        "Simulate the devices of all printers (demonstration): pair every printer that has no "
        "running print station and run a print station for it. Printers are switched on and off "
        "in Chapify. Runs until Ctrl+C."
    )

    def add_arguments(self, parser):
        parser.add_argument("--server", default=os.environ.get("CHAPIFY_SERVER", "http://127.0.0.1:8000"),
                            help="Chapify address (default http://127.0.0.1:8000).")
        parser.add_argument("--seconds-per-page", type=float, default=0.5,
                            help="Printing and scanning speed (default 0.5 s per side).")
        parser.add_argument("--scan-after", type=float, default=5.0,
                            help="Seconds before a waiting scan is done, as if the customer put the paper on the glass (default 5).")
        parser.add_argument("--check-every", type=float, default=5.0,
                            help="Seconds between checks for new printers and scans (default 5).")

    def handle(self, *args, **options):
        hub = PrinterHub(
            options["server"],
            seconds_per_page=options["seconds_per_page"],
            scan_after_seconds=options["scan_after"],
        )
        try:
            hub.run_forever(check_every=options["check_every"])
        except KeyboardInterrupt:
            self.stdout.write("Printer hub stopped.")
