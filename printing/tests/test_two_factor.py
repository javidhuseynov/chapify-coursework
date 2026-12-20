"""Two-factor login: password plus a one-time code sent by email (web and API)."""

from datetime import timedelta

from django.core import mail
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from printing import two_factor
from printing.models import ApiToken, AuditLog, LoginChallenge, Profile

from .base import PASSWORD, ChapifyTestCase, last_login_code, registration_data, User


class WebLoginTests(ChapifyTestCase):
    def setUp(self):
        self.user = self.make_user()

    def password_step(self, username="alice", password=PASSWORD, **extra):
        return self.client.post(reverse("login"), {"username": username, "password": password, **extra})

    def code_step(self, code):
        return self.client.post(reverse("login_verify"), {"code": code})

    def assert_logged_out(self):
        response = self.client.get(reverse("upload_document"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])

    def test_password_alone_does_not_log_in(self):
        response = self.password_step()
        self.assertRedirects(response, reverse("login_verify"), fetch_redirect_response=False)
        self.assert_logged_out()

        page = self.client.get(reverse("login_verify"))
        self.assertContains(page, "a***@example.com")  # the address is masked
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["alice@example.com"])

    def test_correct_code_logs_in_and_verifies_the_email(self):
        self.assertFalse(self.user.profile.email_is_verified())
        self.password_step()
        response = self.code_step(last_login_code())
        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse("upload_document")).status_code, 200)

        profile = Profile.objects.get(user=self.user)
        self.assertTrue(profile.email_is_verified())
        self.assertEqual(profile.email_verified_address, "alice@example.com")

    def test_only_a_hash_of_the_code_is_stored(self):
        self.password_step()
        code = last_login_code()
        challenge = LoginChallenge.objects.get()
        self.assertNotIn(code, challenge.code_hash)
        self.assertNotIn(code, challenge.public_id)
        self.assertFalse(AuditLog.objects.filter(description__contains=code).exists())

    def test_wrong_codes_are_counted_and_end_the_challenge(self):
        self.password_step()
        code = last_login_code()
        wrong = "000000" if code != "000000" else "111111"

        response = self.code_step(wrong)
        self.assertContains(response, "not correct. 4 attempts left", status_code=400)
        for _ in range(3):
            self.code_step(wrong)
        response = self.code_step(wrong)  # 5th wrong code
        self.assertRedirects(response, reverse("login"), fetch_redirect_response=False)

        # Even the right code no longer works: the user must start again.
        self.assertRedirects(self.code_step(code), reverse("login"), fetch_redirect_response=False)
        self.assert_logged_out()
        self.assertEqual(AuditLog.objects.filter(event_type=AuditLog.EVENT_LOGIN_FAILED).count(), 5)

    def test_wrong_codes_count_towards_the_login_lockout(self):
        self.password_step()
        code = last_login_code()
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(5):
            self.code_step(wrong)
        # Locked: the correct password is refused for 15 minutes from this address.
        response = self.password_step()
        self.assertContains(response, "Too many failed login attempts")

    def test_expired_code_is_refused(self):
        self.password_step()
        LoginChallenge.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        response = self.code_step(last_login_code())
        self.assertRedirects(response, reverse("login"), fetch_redirect_response=False)
        self.assert_logged_out()

    def test_a_code_works_only_once(self):
        self.password_step()
        code = last_login_code()
        self.code_step(code)
        self.client.post(reverse("logout"))

        # Replaying the old code with a fresh password step fails: a new code was sent.
        self.password_step()
        response = self.code_step(code)
        self.assertEqual(response.status_code, 400)
        self.assert_logged_out()

    def test_resending_invalidates_the_previous_code(self):
        self.password_step()
        first_challenge = LoginChallenge.objects.get()
        self.client.post(reverse("login_resend_code"))
        second = last_login_code()

        first_challenge.refresh_from_db()
        self.assertIsNotNone(first_challenge.cancelled_at)
        self.assertEqual(LoginChallenge.objects.filter(cancelled_at__isnull=True, used_at__isnull=True).count(), 1)
        with self.assertRaisesMessage(two_factor.TwoFactorError, "no longer valid"):
            two_factor.check_code(first_challenge, "123456")
        self.assertRedirects(self.code_step(second), reverse("home"), fetch_redirect_response=False)

    @override_settings(LOGIN_CODES_PER_HOUR=2)
    def test_number_of_codes_per_hour_is_limited(self):
        self.password_step()
        self.client.post(reverse("login_resend_code"))
        response = self.client.post(reverse("login_resend_code"), follow=True)
        self.assertContains(response, "Too many login codes")
        self.assertEqual(len(mail.outbox), 2)

    def test_next_page_is_kept_but_only_on_this_site(self):
        self.client.post(reverse("login") + "?next=/history/", {"username": "alice", "password": PASSWORD, "next": "/history/"})
        self.assertRedirects(self.code_step(last_login_code()), "/history/", fetch_redirect_response=False)

        self.client.post(reverse("logout"))
        self.password_step(next="https://evil.example/")
        self.assertRedirects(self.code_step(last_login_code()), reverse("home"), fetch_redirect_response=False)

    def test_account_without_email_cannot_get_a_code(self):
        User.objects.filter(pk=self.user.pk).update(email="")
        response = self.password_step()
        self.assertContains(response, "has no email address")
        self.assert_logged_out()

    def test_email_failure_is_reported_not_crashed(self):
        from unittest import mock

        with mock.patch("printing.two_factor.send_mail", side_effect=OSError("SMTP down")):
            response = self.password_step()
        self.assertContains(response, "could not be emailed right now")
        self.assertIsNotNone(LoginChallenge.objects.get().cancelled_at)
        self.assert_logged_out()

    def test_code_page_needs_the_password_step_first(self):
        self.assertRedirects(self.client.get(reverse("login_verify")), reverse("login"), fetch_redirect_response=False)

    def test_changed_address_is_no_longer_verified(self):
        self.login_with_code("alice")
        self.user.refresh_from_db()
        self.assertTrue(self.user.profile.email_is_verified())
        self.user.email = "alice@elsewhere.example"
        self.user.save()
        self.assertFalse(Profile.objects.get(user=self.user).email_is_verified())

    def test_django_admin_uses_the_chapify_login(self):
        response = self.client.get("/admin/login/?next=/admin/")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(reverse("login")))
        self.assertIn("next=%2Fadmin%2F", response["Location"])


class RegistrationTests(ChapifyTestCase):
    def test_new_account_must_enter_the_emailed_code(self):
        response = self.client.post(reverse("register"), registration_data("newbie"))
        self.assertRedirects(response, reverse("login_verify"), fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse("upload_document")).status_code, 302)  # not logged in yet

        self.client.post(reverse("login_verify"), {"code": last_login_code("newbie@example.com")})
        self.assertEqual(self.client.get(reverse("upload_document")).status_code, 200)
        self.assertTrue(Profile.objects.get(user__username="newbie").email_is_verified())


class ApiTwoFactorTests(ChapifyTestCase):
    def setUp(self):
        self.user = self.make_user()

    def step1(self, password=PASSWORD):
        return self.client.post("/api/auth/token/", {"username": "alice", "password": password, "name": "phone"})

    def step2(self, challenge, code):
        return self.client.post("/api/auth/token/verify/", {"challenge": challenge, "code": code})

    def test_password_step_sends_a_code_but_no_token(self):
        response = self.step1()
        self.assertEqual(response.status_code, 202)
        self.assertNotIn("token", response.json())
        self.assertIn("a***@example.com", response.json()["detail"])
        self.assertFalse(ApiToken.objects.exists())

    def test_code_step_issues_the_token_once(self):
        challenge = self.step1().json()["challenge"]
        code = last_login_code()
        response = self.step2(challenge, code)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["name"], "phone")
        self.assertEqual(self.client.get("/api/my/requests/", HTTP_AUTHORIZATION=f"Token {response.json()['token']}").status_code, 200)

        self.assertEqual(self.step2(challenge, code).status_code, 400)  # used up
        self.assertEqual(ApiToken.objects.count(), 1)

    def test_wrong_code_and_unknown_challenge(self):
        challenge = self.step1().json()["challenge"]
        code = last_login_code()
        wrong = "000000" if code != "000000" else "111111"
        response = self.step2(challenge, wrong)
        self.assertEqual(response.status_code, 400)
        self.assertIn("attempts left", response.json()["detail"])
        self.assertEqual(self.step2("no-such-challenge", code).status_code, 400)
        self.assertFalse(ApiToken.objects.exists())

    def test_wrong_password_sends_no_code(self):
        self.assertEqual(self.step1(password="wrong").status_code, 400)
        self.assertEqual(mail.outbox, [])

    def test_web_challenge_cannot_be_used_for_a_token(self):
        self.client.post(reverse("login"), {"username": "alice", "password": PASSWORD})
        web_challenge = LoginChallenge.objects.get(purpose=LoginChallenge.PURPOSE_WEB)
        response = self.step2(web_challenge.public_id, last_login_code())
        self.assertEqual(response.status_code, 400)

    def test_blocked_account_cannot_finish(self):
        challenge = self.step1().json()["challenge"]
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(self.step2(challenge, last_login_code()).status_code, 400)


class HelperTests(ChapifyTestCase):
    def test_mask_email(self):
        self.assertEqual(two_factor.mask_email("jonas@stud.vu.lt"), "j***@stud.vu.lt")
        self.assertEqual(two_factor.mask_email(""), "your email address")


class OutboxEmailBackendTests(ChapifyTestCase):
    """Without SMTP, emails are saved as .eml files and summarised in the server window."""

    def test_message_is_saved_with_its_attachment_and_summarised_without_it(self):
        import email as email_parser
        import io
        import shutil
        import tempfile
        from pathlib import Path

        from django.core.mail import EmailMessage

        from printing.email_backend import OutboxEmailBackend

        folder = tempfile.mkdtemp(prefix="chapify-outbox-")
        self.addCleanup(shutil.rmtree, folder, True)
        stream = io.StringIO()
        with override_settings(EMAIL_OUTBOX_DIR=folder):
            backend = OutboxEmailBackend(stream=stream)
            message = EmailMessage("Your scan", "Attached.", "chapify@example.com", ["alice@example.com"])
            message.attach("scan.pdf", b"%PDF-1.4 fake", "application/pdf")
            self.assertEqual(backend.send_messages([message]), 1)

        saved = list(Path(folder).glob("*.eml"))
        self.assertEqual(len(saved), 1)
        parsed = email_parser.message_from_bytes(saved[0].read_bytes())
        self.assertEqual(parsed["Subject"], "Your scan")
        self.assertEqual([part.get_filename() for part in parsed.walk() if part.get_filename()], ["scan.pdf"])
        summary = stream.getvalue()
        self.assertIn("Email to alice@example.com: Your scan", summary)
        self.assertIn("Attachments: scan.pdf", summary)
        self.assertNotIn("%PDF", summary)


@override_settings(DEBUG=True, DEMO_LOGIN_CODE="246810", DEMO_ACCOUNTS=["demo_student"])
class DemoLoginCodeTests(ChapifyTestCase):
    """Local demonstration: demo accounts (made-up addresses) use a fixed code from .env."""

    def setUp(self):
        self.demo = User.objects.create_user("demo_student", "demo_student@stud.vu.lt", PASSWORD)
        self.real = self.make_user()

    def test_demo_account_gets_no_email_and_uses_the_demo_code(self):
        self.client.post(reverse("login"), {"username": "demo_student", "password": PASSWORD})
        self.assertEqual(mail.outbox, [])
        self.assertContains(self.client.get(reverse("login_verify")), "demo account")
        response = self.client.post(reverse("login_verify"), {"code": "246810"})
        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)
        self.assertFalse(Profile.objects.get(user=self.demo).email_is_verified())  # proves nothing about a mailbox

    def test_demo_code_does_not_work_for_real_accounts(self):
        self.client.post(reverse("login"), {"username": "alice", "password": PASSWORD})
        self.assertEqual(len(mail.outbox), 1)  # a real code was emailed
        self.assertEqual(self.client.post(reverse("login_verify"), {"code": "246810"}).status_code, 400)

    def test_demo_code_needs_the_password_first_and_debug_on(self):
        self.assertRedirects(
            self.client.post(reverse("login_verify"), {"code": "246810"}), reverse("login"), fetch_redirect_response=False
        )
        with override_settings(DEBUG=False):
            self.client.post(reverse("login"), {"username": "demo_student", "password": PASSWORD})
            self.assertEqual(len(mail.outbox), 1)  # with DEBUG off it is an ordinary account
            self.assertEqual(self.client.post(reverse("login_verify"), {"code": "246810"}).status_code, 400)

    def test_api_token_for_a_demo_account(self):
        first = self.client.post("/api/auth/token/", {"username": "demo_student", "password": PASSWORD})
        self.assertEqual(first.status_code, 202)
        self.assertIn("Demo account", first.json()["detail"])
        second = self.client.post("/api/auth/token/verify/", {"challenge": first.json()["challenge"], "code": "246810"})
        self.assertEqual(second.status_code, 201)


class StaticAssetVersionTests(ChapifyTestCase):
    def test_stylesheet_url_changes_with_its_content(self):
        page = self.client.get(reverse("login")).content.decode()
        self.assertRegex(page, r'href="/static/chapify/app\.css\?v=[0-9a-f]{10}"')
        self.assertRegex(page, r'src="/static/chapify/app\.js\?v=[0-9a-f]{10}"')
