"""Fill an (empty or existing) database with demonstration data.

Creates organisations in the Baltic states (universities and a company), 16
printers in Lithuania, Latvia and Estonia (public ones in shopping centres,
shops and stations, and organisation printers), one administrator, three
customers and print requests in every important state, using the same
service functions as the real application (including signed gateway
notifications), so the audit log and the data are realistic.

All printers are simulated: the names and places are demonstration data.

    python manage.py seed_demo
    python manage.py seed_demo --password MyDemoPass123
"""

import secrets

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from printing import services
from printing.models import Organization, OrganizationDomain, Printer, Profile, ScanRequest
from printing.sample_pdf import numbered_pdf
from printing.validators import inspect_uploaded_document

DEMO_USERNAMES = ("demo_admin", "demo_student", "demo_student2", "demo_worker")

# name, kind, country, city, email domains
ORGANIZATIONS = [
    ("Vilnius University", Organization.KIND_UNIVERSITY, "LT", "Vilnius", ["vu.lt", "stud.vu.lt"]),
    ("Kaunas University of Technology", Organization.KIND_UNIVERSITY, "LT", "Kaunas", ["ktu.lt", "ktu.edu"]),
    ("University of Latvia", Organization.KIND_UNIVERSITY, "LV", "Riga", ["lu.lv"]),
    ("Riga Technical University", Organization.KIND_UNIVERSITY, "LV", "Riga", ["rtu.lv"]),
    ("University of Tartu", Organization.KIND_UNIVERSITY, "EE", "Tartu", ["ut.ee"]),
    ("Tallinn University of Technology", Organization.KIND_UNIVERSITY, "EE", "Tallinn", ["taltech.ee"]),
    # A fictional company: its employees are organisational customers too.
    ("Northbalt Logistics (demo company)", Organization.KIND_COMPANY, "EE", "Tallinn", ["northbalt.example"]),
]

# name, venue and address, country, city, organisation (None = public).
# All are offline until a print station connects (start_demo.bat starts one
# for Library Printer 1).
PRINTERS = [
    ("Library Printer 1", "VU Kaunas Faculty, library, Muitinės g. 8", "LT", "Kaunas", "Vilnius University"),
    ("Faculty Printer 2", "VU Faculty of Mathematics and Informatics, Didlaukio g. 47", "LT", "Vilnius", "Vilnius University"),
    ("KTU Santaka Printer", "Santaka Valley, K. Baršausko g. 59", "LT", "Kaunas", "Kaunas University of Technology"),
    ("Kaunas Mall Printer", "Shopping centre, ground floor by the main entrance", "LT", "Kaunas", None),
    ("Vilnius Old Town Copy Point", "Grocery store, Pylimo g.", "LT", "Vilnius", None),
    ("Vilnius Station Printer", "Railway station, main hall", "LT", "Vilnius", None),
    ("Klaipėda Mall Printer", "Shopping centre, 1st floor", "LT", "Klaipėda", None),
    ("LU Library Printer", "University of Latvia library, Raiņa bulvāris", "LV", "Riga", "University of Latvia"),
    ("RTU Ķīpsala Printer", "RTU Ķīpsala campus, Ķīpsalas iela", "LV", "Riga", "Riga Technical University"),
    ("Riga Mall Printer", "Shopping centre, 2nd floor", "LV", "Riga", None),
    ("Daugavpils Grocery Printer", "Grocery store, Rīgas iela", "LV", "Daugavpils", None),
    ("UT Library Printer", "University of Tartu library, ground floor", "EE", "Tartu", "University of Tartu"),
    ("TalTech Mektory Printer", "TalTech Mektory building, Raja tn", "EE", "Tallinn", "Tallinn University of Technology"),
    ("Tallinn Mall Printer", "Shopping centre, ground floor", "EE", "Tallinn", None),
    ("Tartu Grocery Printer", "Grocery store, Riia mnt", "EE", "Tartu", None),
    ("Northbalt Office Printer", "Northbalt Logistics office, 3rd floor", "EE", "Tallinn", "Northbalt Logistics (demo company)"),
]


def create_organizations_and_printers():
    """Organisations and printers (idempotent: existing ones are updated)."""
    organizations = {}
    for name, kind, country, city, domains in ORGANIZATIONS:
        organization, _ = Organization.objects.update_or_create(
            name=name, defaults={"kind": kind, "country": country, "city": city, "is_active": True}
        )
        for domain in domains:
            OrganizationDomain.objects.update_or_create(domain=domain, defaults={"organization": organization})
        organizations[name] = organization

    printers = {}
    for name, location, country, city, owner in PRINTERS:
        printer, _ = Printer.objects.update_or_create(
            printer_name=name,
            defaults={
                "location": location,
                "country": country,
                "city": city,
                "organization": organizations[owner] if owner else None,
                # On while the demo history is created; all are switched off at the end.
                "is_on": True,
                "printer_status": Printer.STATUS_OFFLINE,
            },
        )
        printers[name] = printer

    return organizations, printers


def make_pdf(name, pages):
    """A PDF with the file name and a page number on every page (visible in previews)."""
    return SimpleUploadedFile(name, numbered_pdf(pages, title=name), content_type="application/pdf")


class Command(BaseCommand):
    help = "Create demonstration users, printers and print requests in all workflow states."

    def add_arguments(self, parser):
        parser.add_argument(
            "--password",
            default=None,
            help="Password for all demo accounts (default: a random one, printed at the end).",
        )

    def handle(self, *args, **options):
        User = get_user_model()

        if User.objects.filter(username__in=DEMO_USERNAMES).exists():
            raise CommandError(
                "Demo accounts already exist. Delete demo_admin, demo_student, demo_student2 and "
                "demo_worker in the Django admin first if you want to recreate the demo data."
            )

        password = options["password"] or secrets.token_urlsafe(9)

        organizations, printers = create_organizations_and_printers()

        # Demo addresses only; no email is sent for them (membership is set directly).
        admin = User.objects.create_superuser("demo_admin", "demo_admin@chapify.example", password)
        student = User.objects.create_user("demo_student", "demo_student@stud.vu.lt", password)
        student2 = User.objects.create_user("demo_student2", "demo_customer@example.com", password)
        worker = User.objects.create_user("demo_worker", "demo_worker@northbalt.example", password)
        Profile.objects.filter(user=admin).update(role=Profile.ROLE_ADMIN)
        Profile.objects.filter(user=student).update(
            organization=organizations["Vilnius University"], organization_joined_at=timezone.now()
        )
        Profile.objects.filter(user=worker).update(
            organization=organizations["Northbalt Logistics (demo company)"], organization_joined_at=timezone.now()
        )

        printer = printers["Library Printer 1"]
        kaunas_mall = printers["Kaunas Mall Printer"]

        def new_request(user, name, pages, **settings_overrides):
            uploaded = make_pdf(name, pages)
            page_count = inspect_uploaded_document(uploaded)
            document = services.store_uploaded_document(user, uploaded, page_count=page_count)
            options_ = {"copies": 1, "color_mode": "BW", "paper_format": "A4", "duplex_mode": "ONE_SIDED"}
            options_.update(settings_overrides)
            # Demo history: created while the printers are off (no readiness check).
            return services.create_print_request(user, document, services.PrintOptions(**options_), require_ready=False)

        def printed_earlier(at_printer, success):
            """Demo history: the job as a print station would have printed it.

            The printer is available only for this moment; without a running
            print station it is offline again afterwards.
            """
            Printer.objects.filter(pk=at_printer.pk).update(printer_status=Printer.STATUS_AVAILABLE)
            job = services.start_next_print_job(at_printer)
            services.finish_print_job(
                job, success, "" if success else "Paper jam (reported by the print station)", actor=admin
            )
            Printer.objects.filter(pk=at_printer.pk).update(printer_status=Printer.STATUS_OFFLINE)

        def gateway(print_request, user, status):
            payment = services.initiate_payment(print_request, user, require_ready=False)
            data = {
                "reference": str(payment.reference),
                "amount": str(payment.amount),
                "currency": payment.currency,
                "status": status,
                "gateway_transaction_id": f"pay_demo_{payment.pk:06d}",
            }
            # Demo history only: applied directly, as if the gateway had reported it.
            services.apply_payment_notification(data)

        # 1. Completed: paid and printed at the student's university printer.
        completed = new_request(student, "lecture_notes.pdf", 12, copies=2, printer=printer)
        gateway(completed, student, "APPROVED")
        printed_earlier(printer, success=True)

        # 2. Failed print job (can be retried from the dashboard): a regular
        #    customer at a public printer in a shopping centre.
        failed = new_request(student2, "thesis_draft.pdf", 30, color_mode="COLOR", printer=kaunas_mall)
        gateway(failed, student2, "APPROVED")
        printed_earlier(kaunas_mall, success=False)

        # 3. Paid and waiting: the chosen faculty printer is offline.
        queued = new_request(
            student, "exam_schedule.pdf", 2, paper_format="A3", printer=printers["Faculty Printer 2"]
        )
        gateway(queued, student, "APPROVED")

        # 4. Payment declined (user can retry).
        declined = new_request(
            student2, "poster.pdf", 1, color_mode="COLOR", paper_format="A3", printer=printers["Riga Mall Printer"]
        )
        gateway(declined, student2, "DECLINED")

        # 5. Waiting for payment, only some pages selected.
        new_request(student, "reading_list.pdf", 5, duplex_mode="DOUBLE_SIDED", page_range="1-3", printer=printer)

        # 6. Cancelled by the user.
        cancelled = new_request(student2, "old_version.pdf", 8, printer=printers["Vilnius Station Printer"])
        services.cancel_print_request(cancelled, student2)

        # 7. A paper document scanned at the library printer, paid as a digital copy.
        scan = ScanRequest.objects.create(user=student, printer=printer)
        scanned = make_pdf("scan.pdf", 4)
        services.attach_scan(scan, printer, scanned, inspect_uploaded_document(scanned))
        scan.refresh_from_db()
        digital = services.create_print_request(
            student,
            scan.document,
            services.PrintOptions(
                copies=1, color_mode="BW", paper_format="A4", duplex_mode="ONE_SIDED", output="DIGITAL"
            ),
        )
        gateway(digital, student, "APPROVED")

        # 8. An employee of a company prints at the office printer (waiting for payment).
        new_request(worker, "delivery_schedule.pdf", 3, printer=printers["Northbalt Office Printer"])

        # Every printer starts switched off: the administrator turns them on in Chapify.
        Printer.objects.filter(pk__in=[item.pk for item in printers.values()]).update(
            is_on=False, printer_status=Printer.STATUS_OFFLINE
        )

        self.stdout.write(self.style.SUCCESS("Demo data created."))
        self.stdout.write("Accounts (all with the same password):")
        for username in DEMO_USERNAMES:
            self.stdout.write(f"  {username}")
        self.stdout.write(f"Password: {password}")
        self.stdout.write(
            "Requests: completed, failed (retry on the dashboard), queued, payment declined, "
            "awaiting payment (pages 1-3 only), cancelled, scanned document paid as a digital copy."
        )
        self.stdout.write(
            f"Organisations: {len(organizations)}; printers: {len(printers)} in Lithuania, Latvia and Estonia. "
            "demo_student is a member of Vilnius University, demo_worker of Northbalt Logistics, "
            "demo_student2 is a regular customer (public printers only)."
        )
