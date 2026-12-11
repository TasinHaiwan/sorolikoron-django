from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from datetime import timedelta
from rest_framework.test import APIClient

from .admin import RepresentativeApplicationAdmin
from .models import (
    Customer, EmailVerificationCode, PasswordResetCode, Representative, RepresentativeApplication,
    RepresentativeApplicationStatus,
)


class PasswordResetRequestTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="jane@example.com", email="jane@example.com", password="old-password",
        )
        Customer.objects.create(user=self.user, name="Jane")

    def test_known_email_creates_code_and_sends_mail(self):
        response = self.client.post("/api/auth/password-reset/", {"email": "jane@example.com"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(PasswordResetCode.objects.filter(user=self.user).count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["jane@example.com"])

    def test_unknown_email_responds_identically_and_sends_no_mail(self):
        known_response = self.client.post("/api/auth/password-reset/", {"email": "jane@example.com"})
        cache.clear()  # isolate from the request-scoped throttle
        unknown_response = self.client.post(
            "/api/auth/password-reset/", {"email": "nobody@example.com"}
        )

        self.assertEqual(known_response.status_code, unknown_response.status_code)
        self.assertEqual(known_response.json(), unknown_response.json())
        self.assertEqual(len(mail.outbox), 1)  # only the known-email request sent anything

    def test_mail_failure_does_not_reveal_that_the_account_exists(self):
        with mock.patch("accounts.views.send_mail", side_effect=OSError("smtp down")):
            known = self.client.post("/api/auth/password-reset/", {"email": "jane@example.com"})
        cache.clear()
        unknown = self.client.post("/api/auth/password-reset/", {"email": "nobody@example.com"})

        self.assertEqual(known.status_code, 200)
        self.assertEqual(known.json(), unknown.json())

    def test_new_request_supersedes_previous_pending_code(self):
        self.client.post("/api/auth/password-reset/", {"email": "jane@example.com"})
        cache.clear()
        self.client.post("/api/auth/password-reset/", {"email": "jane@example.com"})

        self.assertEqual(PasswordResetCode.objects.filter(user=self.user).count(), 1)

    def test_request_is_throttled(self):
        for _ in range(3):
            response = self.client.post("/api/auth/password-reset/", {"email": "jane@example.com"})
            self.assertEqual(response.status_code, 200)

        throttled = self.client.post("/api/auth/password-reset/", {"email": "jane@example.com"})
        self.assertEqual(throttled.status_code, 429)

    def test_invalid_email_is_rejected(self):
        response = self.client.post("/api/auth/password-reset/", {"email": "not-an-email"})
        self.assertEqual(response.status_code, 400)


class PasswordResetConfirmTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="jane@example.com", email="jane@example.com", password="old-password",
        )
        Customer.objects.create(user=self.user, name="Jane")

    def _request_code(self):
        self.client.post("/api/auth/password-reset/", {"email": "jane@example.com"})
        cache.clear()  # isolate the confirm calls from the request endpoint's throttle
        body = mail.outbox[-1].body
        return next(word.strip(".") for word in body.split() if word.strip(".").isdigit() and len(word.strip(".")) == 6)

    def test_valid_code_sets_new_password(self):
        code = self._request_code()

        response = self.client.post(
            "/api/auth/password-reset/confirm/",
            {"email": "jane@example.com", "code": code, "new_password": "new-password-123"},
        )

        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("new-password-123"))

    def test_code_cannot_be_reused(self):
        code = self._request_code()
        self.client.post(
            "/api/auth/password-reset/confirm/",
            {"email": "jane@example.com", "code": code, "new_password": "new-password-123"},
        )
        cache.clear()

        reuse = self.client.post(
            "/api/auth/password-reset/confirm/",
            {"email": "jane@example.com", "code": code, "new_password": "another-password"},
        )

        self.assertEqual(reuse.status_code, 400)

    def test_wrong_code_is_rejected_and_counts_as_an_attempt(self):
        self._request_code()

        response = self.client.post(
            "/api/auth/password-reset/confirm/",
            {"email": "jane@example.com", "code": "000000", "new_password": "new-password-123"},
        )

        self.assertEqual(response.status_code, 400)
        reset_code = PasswordResetCode.objects.get(user=self.user)
        self.assertEqual(reset_code.attempts, 1)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("old-password"))

    def test_too_many_wrong_attempts_locks_out_the_code(self):
        self._request_code()
        reset_code = PasswordResetCode.objects.get(user=self.user)
        reset_code.attempts = PasswordResetCode.MAX_ATTEMPTS
        reset_code.save(update_fields=["attempts"])

        response = self.client.post(
            "/api/auth/password-reset/confirm/",
            {"email": "jane@example.com", "code": "123456", "new_password": "new-password-123"},
        )

        self.assertEqual(response.status_code, 400)

    def test_expired_code_is_rejected(self):
        self._request_code()
        reset_code = PasswordResetCode.objects.get(user=self.user)
        reset_code.expires_at = timezone.now() - timedelta(seconds=1)
        reset_code.save(update_fields=["expires_at"])

        response = self.client.post(
            "/api/auth/password-reset/confirm/",
            {"email": "jane@example.com", "code": "123456", "new_password": "new-password-123"},
        )

        self.assertEqual(response.status_code, 400)

    def test_unknown_email_gets_generic_error(self):
        response = self.client.post(
            "/api/auth/password-reset/confirm/",
            {"email": "nobody@example.com", "code": "123456", "new_password": "new-password-123"},
        )

        self.assertEqual(response.status_code, 400)

    def test_malformed_code_is_rejected_by_validation(self):
        response = self.client.post(
            "/api/auth/password-reset/confirm/",
            {"email": "jane@example.com", "code": "abc", "new_password": "new-password-123"},
        )

        self.assertEqual(response.status_code, 400)


class SignUpWithEmailCodeTests(TestCase):
    """Email sign-up proves the address first: a 6-digit code is emailed, and
    the account is only created with that code."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.details = {"name": "New Person", "email": "new@example.com", "password": "secret123"}

    def _send_code(self, email="new@example.com"):
        response = self.client.post("/api/auth/register/send-code/", {"email": email})
        code = mail.outbox[-1].body.split("code is ")[1][:6] if response.status_code == 200 else None
        return response, code

    def test_send_code_emails_a_six_digit_code(self):
        response, code = self._send_code()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mail.outbox[0].to, ["new@example.com"])
        self.assertRegex(code, r"^\d{6}$")
        self.assertEqual(EmailVerificationCode.objects.filter(email="new@example.com").count(), 1)

    def test_send_code_refuses_an_email_that_already_has_a_customer_account(self):
        user = User.objects.create_user(username="taken@example.com", email="taken@example.com", password="x")
        Customer.objects.create(user=user, name="Taken")
        response, _ = self._send_code("taken@example.com")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(len(mail.outbox), 0)

    def test_send_code_sends_a_representative_to_sign_in_instead(self):
        user = User.objects.create_user(username="rep@example.com", email="rep@example.com", password="x")
        Representative.objects.create(user=user, name="Rep")
        response, _ = self._send_code("rep@example.com")
        self.assertEqual(response.status_code, 409)
        self.assertIn("Sign in with its password", response.json()["detail"])
        self.assertEqual(len(mail.outbox), 0)

    def test_send_code_reports_when_the_email_cannot_be_sent(self):
        with mock.patch("accounts.views.send_mail", side_effect=OSError("smtp down")):
            response = self.client.post("/api/auth/register/send-code/", {"email": "new@example.com"})
        self.assertEqual(response.status_code, 503)

    def test_register_without_a_code_is_refused(self):
        response = self.client.post("/api/auth/register/", self.details)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(User.objects.filter(username="new@example.com").exists())

    def test_register_with_the_right_code_creates_the_account(self):
        _, code = self._send_code()
        response = self.client.post("/api/auth/register/", {**self.details, "code": code})
        self.assertEqual(response.status_code, 201)
        self.assertIn("access", response.json())
        self.assertTrue(Customer.objects.filter(user__username="new@example.com", name="New Person").exists())
        self.assertIsNotNone(EmailVerificationCode.objects.get(email="new@example.com").consumed_at)

    def test_a_wrong_code_is_refused_and_counted(self):
        _, code = self._send_code()
        wrong = "000000" if code != "000000" else "111111"
        response = self.client.post("/api/auth/register/", {**self.details, "code": wrong})
        self.assertEqual(response.status_code, 400)
        self.assertIn("code", response.json())
        self.assertEqual(EmailVerificationCode.objects.get().attempts, 1)
        self.assertFalse(User.objects.filter(username="new@example.com").exists())

    def test_a_code_stops_working_after_five_wrong_tries(self):
        _, code = self._send_code()
        EmailVerificationCode.objects.update(attempts=EmailVerificationCode.MAX_ATTEMPTS)
        response = self.client.post("/api/auth/register/", {**self.details, "code": code})
        self.assertEqual(response.status_code, 400)

    def test_an_expired_code_is_refused(self):
        _, code = self._send_code()
        EmailVerificationCode.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        response = self.client.post("/api/auth/register/", {**self.details, "code": code})
        self.assertEqual(response.status_code, 400)

    def test_a_code_only_works_for_the_email_it_was_sent_to(self):
        _, code = self._send_code("new@example.com")
        response = self.client.post("/api/auth/register/", {**self.details, "email": "other@example.com", "code": code})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(User.objects.filter(username="other@example.com").exists())

    def test_a_new_code_replaces_the_previous_one(self):
        _, first = self._send_code()
        cache.clear()
        _, second = self._send_code()
        self.assertEqual(EmailVerificationCode.objects.filter(email="new@example.com").count(), 1)
        if first != second:
            response = self.client.post("/api/auth/register/", {**self.details, "code": first})
            self.assertEqual(response.status_code, 400)

    def test_sending_codes_is_throttled(self):
        for _ in range(3):
            self.assertEqual(self._send_code()[0].status_code, 200)
        self.assertEqual(self.client.post("/api/auth/register/send-code/", {"email": "new@example.com"}).status_code, 429)


class SameEmailForCustomerAndRepresentativeTests(TestCase):
    """One email can have one customer and one representative account, sharing
    one password (one User with both profiles)."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.user = User.objects.create_user(username="rep@example.com", email="rep@example.com", password="rep-pass-1")
        self.rep = Representative.objects.create(user=self.user, name="Rina Rep", phone="01711111111")

    def _login(self, email="rep@example.com", password="rep-pass-1"):
        return self.client.post("/api/auth/customer-login/", {"email": email, "password": password})

    def test_a_representative_signing_in_as_a_customer_gets_a_customer_account(self):
        response = self._login()
        self.assertEqual(response.status_code, 200)
        self.assertIn("access", response.json())
        customer = Customer.objects.get(user=self.user)
        self.assertEqual((customer.name, customer.phone), ("Rina Rep", "01711111111"))
        self.assertEqual(response.json()["user"]["name"], "Rina Rep")

    def test_signing_in_again_does_not_add_a_second_customer_account(self):
        self._login()
        self.assertEqual(self._login().status_code, 200)
        self.assertEqual(Customer.objects.filter(user=self.user).count(), 1)

    def test_email_is_matched_whatever_the_capitals(self):
        self.assertEqual(self._login(email="  Rep@Example.com ").status_code, 200)

    def test_a_wrong_password_is_refused_and_adds_nothing(self):
        response = self._login(password="wrong-pass")
        self.assertEqual(response.status_code, 401)
        self.assertFalse(Customer.objects.filter(user=self.user).exists())

    def test_customer_sign_in_works_for_an_ordinary_customer(self):
        customer_user = User.objects.create_user(username="c@example.com", email="c@example.com", password="c-pass-1")
        Customer.objects.create(user=customer_user, name="Cara")
        response = self._login("c@example.com", "c-pass-1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Customer.objects.filter(user=customer_user).count(), 1)

    def test_customer_sign_in_is_throttled(self):
        for _ in range(10):
            self._login(password="wrong-pass")
        self.assertEqual(self._login().status_code, 429)

    def test_me_describes_the_representative_by_default_and_the_customer_on_request(self):
        Customer.objects.create(user=self.user, name="Rina as customer", phone="01822222222")
        self.client.force_authenticate(self.user)

        default = self.client.get("/api/auth/me/").json()
        self.assertEqual(default["role"], "representative")
        self.assertEqual(default["phone"], "01711111111")
        self.assertIsNotNone(default["is_available"])

        as_customer = self.client.get("/api/auth/me/?as=customer").json()
        self.assertEqual(as_customer["role"], "customer")
        self.assertEqual(as_customer["name"], "Rina as customer")
        self.assertEqual(as_customer["phone"], "01822222222")

    def test_updating_the_phone_as_customer_leaves_the_representative_alone(self):
        Customer.objects.create(user=self.user, name="Rina", phone="")
        self.client.force_authenticate(self.user)
        response = self.client.patch("/api/auth/me/?as=customer", {"phone": "01933333333"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Customer.objects.get(user=self.user).phone, "01933333333")
        self.rep.refresh_from_db()
        self.assertEqual(self.rep.phone, "01711111111")


class RepresentativeApplicationWithCustomerEmailTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.user = User.objects.create_user(username="cust@example.com", email="cust@example.com", password="cust-pass-1")
        Customer.objects.create(user=self.user, name="Cust")

    def _apply(self, email="cust@example.com", password="cust-pass-1"):
        return self.client.post(
            "/api/auth/representative-applications/", {"name": "Cust Rep", "email": email, "password": password},
        )

    def test_a_customer_can_apply_with_the_same_email_and_password(self):
        self.assertEqual(self._apply().status_code, 201)

    def test_a_customer_applying_with_a_different_password_is_refused(self):
        response = self._apply(password="other-pass-1")
        self.assertEqual(response.status_code, 400)
        self.assertIn("password", response.json())
        self.assertFalse(RepresentativeApplication.objects.exists())

    def test_an_email_that_is_already_a_representative_is_refused(self):
        Representative.objects.create(user=self.user, name="Already")
        response = self._apply()
        self.assertEqual(response.status_code, 400)
        self.assertIn("email", response.json())

    def test_approval_adds_the_representative_account_to_the_same_login(self):
        self._apply()
        admin_action = RepresentativeApplicationAdmin(RepresentativeApplication, None)
        with mock.patch.object(RepresentativeApplicationAdmin, "message_user"):
            admin_action.approve_applications(None, RepresentativeApplication.objects.all())

        self.assertEqual(User.objects.filter(username="cust@example.com").count(), 1)
        self.user.refresh_from_db()
        self.assertTrue(hasattr(self.user, "customer"))
        self.assertEqual(self.user.representative.name, "Cust Rep")
        self.assertTrue(self.user.check_password("cust-pass-1"))
        self.assertEqual(RepresentativeApplication.objects.get().status, RepresentativeApplicationStatus.APPROVED)

    def test_approval_still_creates_a_new_login_for_a_new_email(self):
        self._apply(email="brand-new@example.com", password="new-pass-1")
        admin_action = RepresentativeApplicationAdmin(RepresentativeApplication, None)
        with mock.patch.object(RepresentativeApplicationAdmin, "message_user"):
            admin_action.approve_applications(None, RepresentativeApplication.objects.all())
        user = User.objects.get(username="brand-new@example.com")
        self.assertTrue(user.check_password("new-pass-1"))
        self.assertFalse(hasattr(user, "customer"))
