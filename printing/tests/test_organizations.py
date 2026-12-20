"""Organisations: membership by confirmed email domain and printer access."""

import re
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.test import SimpleTestCase
from django.urls import reverse

from chapify.settings import database_from_url
from printing import organizations, services
from printing.models import AuditLog, Organization, Printer, PrintJob, PrintRequest, Profile, ScanRequest

from .base import PASSWORD, ChapifyTestCase, default_options, gateway_result, last_login_code, registration_data, User


class DomainTests(SimpleTestCase):
    def test_domains_are_normalised_and_validated(self):
        self.assertEqual(organizations.normalise_domain(" @Stud.VU.lt. "), "stud.vu.lt")
        self.assertEqual(organizations.parse_domains("vu.lt, stud.vu.lt vu.lt"), ["stud.vu.lt", "vu.lt"])
        for bad in ("", "localhost", "vu", "-vu.lt", "vu..lt", "user@vu.lt@x", "a b.lt"):
            with self.subTest(bad=bad), self.assertRaises(organizations.OrganizationError):
                organizations.parse_domains(bad) if not bad else organizations.normalise_domain(bad)

    def test_database_url(self):
        config = database_from_url("postgresql://chapify:p%40ss@db.example:5433/chapify_db")
        self.assertEqual(
            (config["ENGINE"], config["NAME"], config["USER"], config["PASSWORD"], config["HOST"], config["PORT"]),
            ("django.db.backends.postgresql", "chapify_db", "chapify", "p@ss", "db.example", "5433"),
        )
        with self.assertRaises(ValueError):
            database_from_url("mysql://x@y/z")


class OrganizationTestCase(ChapifyTestCase):
    def setUp(self):
        self.admin = self.make_admin()
        self.vu = organizations.create_organization(
            "Vilnius University", Organization.KIND_UNIVERSITY, "LT", "Vilnius", "vu.lt, stud.vu.lt", self.admin
        )
        self.ut = organizations.create_organization(
            "University of Tartu", Organization.KIND_UNIVERSITY, "EE", "Tartu", "ut.ee", self.admin
        )
        self.public = Printer.objects.filter(organization__isnull=True).order_by("id").first()
        self.vu_printer = services.add_printer("VU Library", "Library", self.admin, "LT", "Kaunas", self.vu)
        self.ut_printer = services.add_printer("UT Library", "Library", self.admin, "EE", "Tartu", self.ut)
        # As if their print stations were running (new printers are offline until then).
        Printer.objects.filter(pk__in=[self.vu_printer.pk, self.ut_printer.pk]).update(
            printer_status=Printer.STATUS_AVAILABLE, is_on=True
        )
        self.vu_printer.refresh_from_db()
        self.ut_printer.refresh_from_db()

    def member(self, username="vu_student", email="vu_student@stud.vu.lt", organization=None):
        user = User.objects.create_user(username, email, PASSWORD)
        Profile.objects.filter(user=user).update(organization=organization or self.vu)
        return user

    def customer(self, username="customer"):
        return User.objects.create_user(username, f"{username}@example.com", PASSWORD)


class MembershipTests(OrganizationTestCase):
    def test_email_domain_and_subdomains_match_active_organisations(self):
        self.assertEqual(organizations.organization_for_email("A@Stud.VU.lt"), self.vu)
        self.assertEqual(organizations.organization_for_email("x@mif.vu.lt"), self.vu)
        self.assertIsNone(organizations.organization_for_email("x@notvu.lt"))
        self.assertIsNone(organizations.organization_for_email("x@example.com"))
        organizations.set_active(self.vu, False, self.admin)
        self.assertIsNone(organizations.organization_for_email("x@vu.lt"))

    def test_a_domain_belongs_to_one_organisation(self):
        with self.assertRaisesMessage(organizations.OrganizationError, "already belongs to Vilnius University"):
            organizations.update_domains(self.ut, "ut.ee, vu.lt", self.admin)
        with self.assertRaisesMessage(organizations.OrganizationError, "already exists"):
            organizations.create_organization("Vilnius University", "UNIVERSITY", "LT", "", "other.lt", self.admin)

    def test_registration_with_an_organisation_address_needs_the_emailed_link(self):
        data = registration_data("jonas", email="jonas@stud.vu.lt")
        response = self.client.post(reverse("register"), data, follow=True)
        self.assertContains(response, "belongs to Vilnius University")
        user = User.objects.get(username="jonas")

        # Not a member yet: typing the address is not proof of owning it.
        self.assertIsNone(organizations.user_organization(user))
        self.assertEqual([message.to for message in mail.outbox], [["jonas@stud.vu.lt"], ["jonas@stud.vu.lt"]])
        self.client.post(reverse("login_verify"), {"code": last_login_code()})  # finish the login
        membership = next(message for message in mail.outbox if "organisation/confirm" in message.body)
        link = re.search(r"http://testserver(/account/organisation/confirm/\S+/)", membership.body).group(1)

        response = self.client.get(link, follow=True)
        self.assertContains(response, "You are now a member of Vilnius University")
        self.assertEqual(organizations.user_organization(user), self.vu)
        self.assertTrue(AuditLog.objects.filter(description__contains="jonas confirmed").exists())

    def test_regular_address_sends_no_email(self):
        self.client.post(reverse("register"), registration_data("ona"), follow=True)
        # Only the login code that finishes the registration.
        self.assertEqual([message.subject[:23] for message in mail.outbox], ["Your Chapify login code"])
        self.assertIsNone(organizations.user_organization(User.objects.get(username="ona")))

    def test_link_only_works_for_its_own_account_and_address(self):
        owner = self.customer("owner")
        owner.email = "owner@vu.lt"
        owner.save()
        token = organizations.membership_token(owner, self.vu)

        other = self.customer("other")
        other.email = "other@vu.lt"
        other.save()
        with self.assertRaisesMessage(organizations.OrganizationError, "another account"):
            organizations.confirm_membership(other, token)

        owner.email = "owner@example.com"  # address changed after the link was sent
        owner.save()
        with self.assertRaisesMessage(organizations.OrganizationError, "another account or email"):
            organizations.confirm_membership(owner, token)

        with self.assertRaisesMessage(organizations.OrganizationError, "not valid"):
            organizations.confirm_membership(owner, token[:-2] + "xx")

    def test_link_expires(self):
        user = self.customer("late")
        user.email = "late@vu.lt"
        user.save()
        token = organizations.membership_token(user, self.vu)
        with mock.patch("django.core.signing.time.time", return_value=__import__("time").time() + 73 * 3600):
            with self.assertRaisesMessage(organizations.OrganizationError, "expired"):
                organizations.confirm_membership(user, token)

    def test_account_page_offers_confirmation_and_leaving(self):
        user = self.customer("petras")
        user.email = "petras@vu.lt"
        user.save()
        self.client.force_login(user)
        self.assertContains(self.client.get(reverse("account")), "Send confirmation link")
        self.client.post(reverse("account_request_organization"))
        self.assertEqual(len(mail.outbox), 1)

        organizations.confirm_membership(user, organizations.membership_token(user, self.vu))
        response = self.client.get(reverse("account"))
        self.assertContains(response, "Organisational customer")
        self.assertContains(response, "Leave Vilnius University")

        self.client.post(reverse("account_leave_organization"))
        self.assertIsNone(organizations.user_organization(user))

    def test_confirmation_requires_login(self):
        response = self.client.get(reverse("account_confirm_organization", args=["anything"]))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])


class PrinterAccessTests(OrganizationTestCase):
    def test_customer_types_see_their_printers(self):
        self.assertEqual(set(organizations.printers_for(self.customer())), {self.public})
        self.assertEqual(set(organizations.printers_for(self.member())), {self.public, self.vu_printer})

    def test_deactivated_organisation_loses_its_printers(self):
        student = self.member()
        organizations.set_active(self.vu, False, self.admin)
        self.assertEqual(set(organizations.printers_for(student)), {self.public})

    def test_settings_page_lists_only_usable_printers(self):
        student = self.member()
        self.client.force_login(student)
        document = self.make_document(student)
        page = self.client.get(reverse("print_settings", args=[document.id])).content.decode()
        self.assertIn("VU Library", page)
        self.assertNotIn("UT Library", page)
        self.assertIn("Kaunas, Lithuania", page)

    def test_web_form_refuses_another_organisations_printer(self):
        student = self.member()
        self.client.force_login(student)
        document = self.make_document(student)
        data = {"copies": 1, "color_mode": "BW", "paper_format": "A4", "duplex_mode": "ONE_SIDED"}
        for printer, message in ((self.ut_printer.pk, "Select a valid choice"), ("", "Choose the printer")):
            response = self.client.post(reverse("print_settings", args=[document.id]), {**data, "printer": printer})
            self.assertContains(response, message)
        self.assertFalse(PrintRequest.objects.exists())

        response = self.client.post(reverse("print_settings", args=[document.id]), {**data, "printer": self.vu_printer.pk})
        self.assertEqual(PrintRequest.objects.get().printer, self.vu_printer)

    def test_service_and_api_refuse_another_organisations_printer(self):
        customer = self.customer()
        with self.assertRaisesMessage(services.WorkflowError, "organisation you are not a member of"):
            services.create_print_request(customer, self.make_document(customer), default_options(printer=self.vu_printer))

        self.client.force_login(customer)
        from .base import pdf_file

        data = {"copies": 1, "color_mode": "BW", "paper_format": "A4", "duplex_mode": "ONE_SIDED"}
        response = self.client.post(reverse("api_create_print_request"), {**data, "file": pdf_file(), "printer": self.vu_printer.pk})
        self.assertEqual(response.status_code, 400)
        response = self.client.post(reverse("api_create_print_request"), {**data, "file": pdf_file(), "printer": 99999})
        self.assertEqual(response.json(), {"printer": ["No such printer."]})
        response = self.client.post(reverse("api_create_print_request"), {**data, "file": pdf_file(), "printer": self.public.pk})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["print_request"]["printer"], self.public.pk)

    def test_api_lists_usable_printers(self):
        self.client.force_login(self.member())
        printers = self.client.get(reverse("api_printers")).json()
        by_name = {item["printer_name"]: item for item in printers}
        self.assertEqual(set(by_name), {self.public.printer_name, "VU Library"})
        self.assertEqual(by_name["VU Library"]["organization"], "Vilnius University")
        self.assertIsNone(by_name[self.public.printer_name]["organization"])

    def test_editing_keeps_the_access_rule(self):
        customer = self.customer()
        print_request = self.make_request(customer, printer=self.public)
        with self.assertRaises(services.WorkflowError):
            services.update_print_request(print_request, default_options(printer=self.ut_printer), customer)
        print_request.refresh_from_db()
        self.assertEqual(print_request.printer, self.public)


class JobRoutingTests(OrganizationTestCase):
    def paid(self, user, printer=None):
        print_request = self.make_request(user, printer=printer)
        payment = services.initiate_payment(print_request, user)
        services.apply_payment_notification(gateway_result(payment))
        return PrintJob.objects.get(print_request=print_request)

    def station(self, printer, key):
        Printer.objects.filter(pk=printer.pk).update(station_key_hash=key)
        printer.refresh_from_db()
        return printer

    def test_job_goes_only_to_the_chosen_printer(self):
        job = self.paid(self.member(), printer=self.vu_printer)
        self.assertEqual(job.printer, self.vu_printer)
        self.assertIsNone(services.start_next_print_job(self.station(self.public, "a" * 64)))

        vu_station = self.station(self.vu_printer, "b" * 64)
        self.assertEqual(services.start_next_print_job(vu_station).pk, job.pk)

    def test_job_waits_for_an_offline_chosen_printer(self):
        job = self.paid(self.member(), printer=self.vu_printer)
        # The printer went offline after the payment (an offline printer cannot be paid for).
        Printer.objects.filter(pk=self.vu_printer.pk).update(printer_status=Printer.STATUS_OFFLINE)
        self.assertIsNone(self.station_print())  # no other printer takes it
        job.refresh_from_db()
        self.assertEqual((job.job_status, job.printer), (PrintJob.STATUS_QUEUED, self.vu_printer))

        Printer.objects.filter(pk=self.vu_printer.pk).update(printer_status=Printer.STATUS_AVAILABLE)
        self.assertEqual(self.station_print().pk, job.pk)

    def test_organisation_printer_does_not_take_other_peoples_unassigned_jobs(self):
        Printer.objects.filter(organization__isnull=True).update(printer_status=Printer.STATUS_OFFLINE)
        job = self.paid(self.customer())  # no printer chosen (API), no public printer free
        self.assertIsNone(job.printer)

        self.assertIsNone(services.start_next_print_job(self.station(self.vu_printer, "c" * 64)))
        self.assertIsNone(self.station_print())

        member_job = self.paid(self.member())
        self.assertEqual(member_job.printer, self.vu_printer)
        self.assertEqual(services.start_next_print_job(self.vu_printer).pk, member_job.pk)

    def test_station_prints_at_the_chosen_printer(self):
        job = self.paid(self.member(), printer=self.vu_printer)
        processed = self.station_print()
        self.assertEqual((processed.pk, processed.printer), (job.pk, self.vu_printer))


class ScanAccessTests(OrganizationTestCase):
    def test_scanners_are_filtered_and_checked(self):
        for printer, key in ((self.public, "d" * 64), (self.vu_printer, "e" * 64), (self.ut_printer, "f" * 64)):
            Printer.objects.filter(pk=printer.pk).update(station_key_hash=key)

        customer = self.customer()
        self.assertEqual([printer.printer_name for printer in services.scanners(customer)], [self.public.printer_name])
        with self.assertRaisesMessage(services.WorkflowError, "not a member"):
            services.create_scan_request(customer, self.vu_printer)

        student = self.member()
        self.assertEqual(
            {printer.pk for printer in services.scanners(student)}, {self.public.pk, self.vu_printer.pk}
        )
        scan = services.create_scan_request(student, self.vu_printer)
        self.assertEqual(scan.status, ScanRequest.STATUS_WAITING)

        self.client.force_login(customer)
        response = self.client.post(reverse("api_create_scan"), {"printer": self.ut_printer.pk})
        self.assertEqual(response.status_code, 400)
        page = self.client.get(reverse("scan_start")).content.decode()
        self.assertNotIn("VU Library", page)


class AdminOrganizationTests(OrganizationTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)

    def test_admin_creates_organisation_and_edits_domains(self):
        response = self.client.post(
            reverse("admin_organizations"),
            {"name": "Riga Technical University", "kind": "UNIVERSITY", "country": "LV", "city": "Riga", "domains": "rtu.lv"},
            follow=True,
        )
        self.assertContains(response, "Organisation Riga Technical University added")
        rtu = Organization.objects.get(name="Riga Technical University")
        self.assertEqual(rtu.domain_list, ["rtu.lv"])

        self.client.post(reverse("admin_organization_action", args=[rtu.pk]), {"action": "domains", "domains": "rtu.lv, edu.rtu.lv"})
        self.assertEqual(rtu.domain_list, ["edu.rtu.lv", "rtu.lv"])
        response = self.client.post(
            reverse("admin_organization_action", args=[rtu.pk]), {"action": "domains", "domains": "ut.ee"}, follow=True
        )
        self.assertContains(response, "already belongs to University of Tartu")

        self.client.post(reverse("admin_organization_action", args=[rtu.pk]), {"action": "deactivate"})
        rtu.refresh_from_db()
        self.assertFalse(rtu.is_active)

    def test_admin_reserves_a_printer_and_removes_a_member(self):
        self.client.post(reverse("admin_printer_owner", args=[self.public.pk]), {"organization": self.ut.pk})
        self.public.refresh_from_db()
        self.assertEqual(self.public.organization, self.ut)
        self.client.post(reverse("admin_printer_owner", args=[self.public.pk]), {"organization": ""})
        self.public.refresh_from_db()
        self.assertIsNone(self.public.organization)

        student = self.member()
        self.client.post(reverse("admin_user_action", args=[student.pk]), {"action": "remove_organization"})
        self.assertIsNone(organizations.user_organization(student))

    def test_pages_and_filters(self):
        self.member()
        self.assertContains(self.client.get(reverse("admin_organizations")), "stud.vu.lt")
        response = self.client.get(reverse("admin_printers"), {"country": "EE"})
        self.assertContains(response, "UT Library")
        self.assertNotContains(response, "VU Library</strong>")
        response = self.client.get(reverse("admin_printers"), {"owner": "public"})
        self.assertNotContains(response, "UT Library</strong>")
        response = self.client.get(reverse("admin_users"), {"organization": self.vu.pk})
        self.assertContains(response, "vu_student")
        self.assertContains(response, "Member of Vilnius University")

    def test_customers_cannot_manage_organisations(self):
        self.client.force_login(self.customer())
        response = self.client.get(reverse("admin_organizations"))
        self.assertIn(response.status_code, (302, 403))
        response = self.client.post(reverse("admin_organization_action", args=[self.vu.pk]), {"action": "deactivate"})
        self.assertIn(response.status_code, (302, 403))
        self.vu.refresh_from_db()
        self.assertTrue(self.vu.is_active)


class BalticDemoDataTests(ChapifyTestCase):
    def test_seed_creates_baltic_printers_and_customer_types(self):
        call_command("seed_demo", "--password", "Demo-pass-123", stdout=StringIO())
        demo_printers = Printer.objects.exclude(city="")
        self.assertGreaterEqual(demo_printers.count(), 13)
        self.assertLessEqual(demo_printers.count(), 18)
        self.assertEqual(set(demo_printers.values_list("country", flat=True)), {"LT", "LV", "EE"})
        self.assertTrue(demo_printers.filter(organization__isnull=True).exists())
        self.assertTrue(demo_printers.filter(organization__kind=Organization.KIND_COMPANY).exists())

        student = User.objects.get(username="demo_student")
        customer = User.objects.get(username="demo_student2")
        worker = User.objects.get(username="demo_worker")
        self.assertEqual(organizations.user_organization(student).name, "Vilnius University")
        self.assertIsNone(organizations.user_organization(customer))
        self.assertEqual(organizations.user_organization(worker).kind, Organization.KIND_COMPANY)
        # Every request with a printer uses a printer its owner may use.
        for print_request in PrintRequest.objects.filter(printer__isnull=False):
            self.assertTrue(organizations.can_use_printer(print_request.user, print_request.printer))
