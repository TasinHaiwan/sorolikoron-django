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

    def test_a_representative_can_sign_up_as_a_customer_with_the_same_email(self):
        user = User.objects.create_user(username="rep@new@example.com", email="new@example.com", password="rep-pass-1")
        Representative.objects.create(user=user, name="Rep")
        response, code = self._send_code()
        self.assertEqual(response.status_code, 200)
        response = self.client.post("/api/auth/register/", {**self.details, "code": code})
        self.assertEqual(response.status_code, 201)
        customer = User.objects.get(username="new@example.com")
        self.assertTrue(customer.check_password("secret123"))
        self.assertTrue(hasattr(customer, "customer"))
        user.refresh_from_db()
        self.assertTrue(user.check_password("rep-pass-1"))
        self.assertFalse(hasattr(user, "customer"))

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


class SeparateLoginsTests(TestCase):
    """One email can have a customer account and a representative account, but
    they are separate logins with their own passwords (accounts/logins.py)."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.cust = User.objects.create_user(username="sam@example.com", email="sam@example.com", password="cust-pass-1")
        Customer.objects.create(user=self.cust, name="Sam the customer", phone="01811111111")
        self.rep = User.objects.create_user(username="rep@sam@example.com", email="sam@example.com", password="rep-pass-1")
        Representative.objects.create(user=self.rep, name="Sam the rep", phone="01711111111")

    def _login(self, side, email="sam@example.com", password="cust-pass-1"):
        return self.client.post(f"/api/auth/{side}-login/", {"email": email, "password": password})

    def _me(self, response):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.json()['access']}")
        me = self.client.get("/api/auth/me/").json()
        self.client.credentials()
        return me

    def test_each_side_opens_only_with_its_own_password(self):
        cases = [
            ("customer", "cust-pass-1", 200, "customer", "Sam the customer"),
            ("customer", "rep-pass-1", 401, None, None),
            ("representative", "rep-pass-1", 200, "representative", "Sam the rep"),
            ("representative", "cust-pass-1", 401, None, None),
        ]
        for side, password, code, role, name in cases:
            with self.subTest(side=side, password=password):
                cache.clear()
                response = self._login(side, password=password)
                self.assertEqual(response.status_code, code)
                if role:
                    self.assertEqual(response.json()["user"]["name"], name)
                    me = self._me(response)
                    self.assertEqual((me["role"], me["name"], me["email"]), (role, name, "sam@example.com"))

    def test_the_email_is_matched_whatever_the_capitals(self):
        self.assertEqual(self._login("customer", email="  Sam@Example.com ").status_code, 200)
        self.assertEqual(self._login("representative", email=" SAM@example.COM", password="rep-pass-1").status_code, 200)

    def test_a_customer_only_email_cannot_sign_in_to_the_representative_app(self):
        user = User.objects.create_user(username="cara@example.com", email="cara@example.com", password="c-pass-1")
        Customer.objects.create(user=user, name="Cara")
        self.assertEqual(self._login("representative", "cara@example.com", "c-pass-1").status_code, 401)
        self.assertFalse(Representative.objects.filter(user=user).exists())

    def test_a_representative_only_email_cannot_sign_in_as_a_customer(self):
        user = User.objects.create_user(username="rep@ravi@example.com", email="ravi@example.com", password="r-pass-1")
        Representative.objects.create(user=user, name="Ravi")
        self.assertEqual(self._login("customer", "ravi@example.com", "r-pass-1").status_code, 401)
        self.assertFalse(Customer.objects.exists() and Customer.objects.filter(user=user).exists())

    def test_each_side_changes_only_its_own_phone(self):
        self.client.force_authenticate(self.cust)
        self.assertEqual(self.client.patch("/api/auth/me/?as=customer", {"phone": "01933333333"}).status_code, 200)
        self.assertEqual(Customer.objects.get(user=self.cust).phone, "01933333333")
        self.assertEqual(Representative.objects.get(user=self.rep).phone, "01711111111")

    def test_the_representative_side_is_what_it_was(self):
        self.client.force_authenticate(self.rep)
        self.assertEqual(self.client.get("/api/rep/tasks/").status_code, 200)
        self.assertEqual(self.client.get("/api/service-requests/").status_code, 403)
        self.client.force_authenticate(self.cust)
        self.assertEqual(self.client.get("/api/rep/tasks/").status_code, 403)
        self.assertEqual(self.client.get("/api/service-requests/").status_code, 200)

    def test_sign_in_is_throttled_on_both_sides(self):
        for side, password in (("customer", "cust-pass-1"), ("representative", "rep-pass-1")):
            for _ in range(10):
                self._login(side, password="wrong-pass")
            self.assertEqual(self._login(side, password=password).status_code, 429)

    def test_google_sign_in_opens_the_customer_account(self):
        with mock.patch("accounts.views.verify_google_id_token", return_value={"email": "sam@example.com", "name": "Sam"}):
            response = self.client.post("/api/auth/google/", {"id_token": "x"})
        self.assertEqual(self._me(response)["role"], "customer")
        self.assertEqual(User.objects.filter(email="sam@example.com").count(), 2)

    def test_google_sign_in_makes_a_customer_account_for_a_representative_only_email(self):
        with mock.patch("accounts.views.verify_google_id_token", return_value={"email": "ravi@example.com", "name": "Ravi"}):
            rep = User.objects.create_user(username="rep@ravi@example.com", email="ravi@example.com", password="r-pass-1")
            Representative.objects.create(user=rep, name="Ravi")
            response = self.client.post("/api/auth/google/", {"id_token": "x"})
        self.assertEqual(self._me(response)["role"], "customer")
        rep.refresh_from_db()
        self.assertFalse(hasattr(rep, "customer"))


class OlderAppLoginTests(TestCase):
    """/api/auth/login/, which app versions from before the split still use."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def _account(self, username, password, profile):
        user = User.objects.create_user(username=username, email=username.removeprefix("rep@"), password=password)
        profile.objects.create(user=user, name=username)
        return user

    def _login(self, username, password):
        return self.client.post("/api/auth/login/", {"username": username, "password": password})

    def _user_of(self, response):
        from rest_framework_simplejwt.tokens import AccessToken
        return User.objects.get(pk=AccessToken(response.json()["access"])["user_id"])

    def test_it_signs_in_to_whichever_account_the_password_opens(self):
        cust = self._account("sam@example.com", "cust-pass-1", Customer)
        rep = self._account("rep@sam@example.com", "rep-pass-1", Representative)
        self.assertEqual(self._user_of(self._login("sam@example.com", "cust-pass-1")), cust)
        self.assertEqual(self._user_of(self._login("sam@example.com", "rep-pass-1")), rep)
        response = self._login("sam@example.com", "wrong-pass")
        self.assertEqual((response.status_code, response.json()["detail"]), (401, "No active account found with the given credentials"))

    def test_a_representative_only_account_still_signs_in_with_its_email(self):
        rep = self._account("rep@ravi@example.com", "r-pass-1", Representative)
        response = self._login("ravi@example.com", "r-pass-1")
        self.assertEqual(set(response.json()), {"access", "refresh"})
        self.assertEqual(self._user_of(response), rep)

    def test_it_is_throttled(self):
        self._account("sam@example.com", "cust-pass-1", Customer)
        for _ in range(10):
            self._login("sam@example.com", "wrong-pass")
        self.assertEqual(self._login("sam@example.com", "cust-pass-1").status_code, 429)


class SeparatePasswordResetTests(TestCase):
    """A reset changes the password of one side only."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.cust = User.objects.create_user(username="sam@example.com", email="sam@example.com", password="cust-pass-1")
        Customer.objects.create(user=self.cust, name="Sam")
        self.rep = User.objects.create_user(username="rep@sam@example.com", email="sam@example.com", password="rep-pass-1")
        Representative.objects.create(user=self.rep, name="Sam")

    def _reset(self, role=None, new_password="new-pass-123"):
        extra = {"role": role} if role else {}
        self.client.post("/api/auth/password-reset/", {"email": "sam@example.com", **extra})
        code = mail.outbox[-1].body.split("account is ")[1][:6]
        cache.clear()
        return self.client.post(
            "/api/auth/password-reset/confirm/",
            {"email": "sam@example.com", "code": code, "new_password": new_password, **extra},
        )

    def _passwords(self):
        self.cust.refresh_from_db()
        self.rep.refresh_from_db()
        return self.cust.check_password("new-pass-123"), self.rep.check_password("new-pass-123")

    def test_the_representative_app_resets_only_the_representative_password(self):
        self.assertEqual(self._reset("representative").status_code, 200)
        self.assertIn("representative", mail.outbox[-1].subject)
        self.assertEqual(self._passwords(), (False, True))
        self.assertTrue(self.cust.check_password("cust-pass-1"))

    def test_the_website_resets_only_the_customer_password(self):
        self.assertEqual(self._reset("customer").status_code, 200)
        self.assertIn("customer", mail.outbox[-1].subject)
        self.assertEqual(self._passwords(), (True, False))

    def test_older_apps_reset_the_customer_account_when_there_are_both(self):
        self.assertEqual(self._reset().status_code, 200)
        self.assertEqual(self._passwords(), (True, False))

    def test_older_apps_reset_a_representative_only_account(self):
        self.cust.delete()
        self.assertEqual(self._reset().status_code, 200)
        self.rep.refresh_from_db()
        self.assertTrue(self.rep.check_password("new-pass-123"))

    def test_a_code_for_one_side_does_not_open_the_other(self):
        self.client.post("/api/auth/password-reset/", {"email": "sam@example.com", "role": "customer"})
        code = mail.outbox[-1].body.split("account is ")[1][:6]
        cache.clear()
        response = self.client.post(
            "/api/auth/password-reset/confirm/",
            {"email": "sam@example.com", "code": code, "new_password": "new-pass-123", "role": "representative"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._passwords(), (False, False))


class RepresentativeApplicationWithCustomerEmailTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.user = User.objects.create_user(username="cust@example.com", email="cust@example.com", password="cust-pass-1")
        Customer.objects.create(user=self.user, name="Cust")

    def _apply(self, email="cust@example.com", password="rep-pass-1"):
        return self.client.post(
            "/api/auth/representative-applications/", {"name": "Cust Rep", "email": email, "password": password},
        )

    def _approve(self):
        admin_action = RepresentativeApplicationAdmin(RepresentativeApplication, None)
        with mock.patch.object(RepresentativeApplicationAdmin, "message_user"):
            admin_action.approve_applications(None, RepresentativeApplication.objects.all())

    def test_a_customer_applies_with_the_same_email_and_any_password(self):
        self.assertEqual(self._apply().status_code, 201)

    def test_an_email_that_is_already_a_representative_is_refused(self):
        rep = User.objects.create_user(username="rep@cust@example.com", email="cust@example.com", password="x")
        Representative.objects.create(user=rep, name="Already")
        response = self._apply()
        self.assertEqual(response.status_code, 400)
        self.assertIn("email", response.json())

    def test_approval_makes_a_separate_representative_login(self):
        self._apply()
        self._approve()
        rep = User.objects.get(username="rep@cust@example.com")
        self.assertEqual((rep.email, rep.representative.name), ("cust@example.com", "Cust Rep"))
        self.assertTrue(rep.check_password("rep-pass-1"))
        self.assertFalse(hasattr(rep, "customer"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("cust-pass-1"))
        self.assertFalse(hasattr(self.user, "representative"))
        self.assertEqual(RepresentativeApplication.objects.get().status, RepresentativeApplicationStatus.APPROVED)
        cache.clear()
        response = self.client.post("/api/auth/representative-login/", {"email": "cust@example.com", "password": "rep-pass-1"})
        self.assertEqual(response.status_code, 200)

    def test_a_deleted_representative_can_apply_again_and_be_approved(self):
        rep = User.objects.create_user(username="rep@cust@example.com", email="cust@example.com", password="old-rep-pass")
        Representative.objects.create(user=rep, name="Was a rep")
        Representative.objects.filter(user=rep).delete()  # what admin's Delete does: the login stays

        self.assertEqual(self._apply(password="again-pass-1").status_code, 201)
        self._approve()
        rep.refresh_from_db()
        self.assertEqual(rep.representative.name, "Cust Rep")
        self.assertTrue(rep.check_password("again-pass-1"))
        self.assertFalse(rep.check_password("old-rep-pass"))
        self.assertEqual(User.objects.filter(username__istartswith="rep@").count(), 1)
        cache.clear()
        response = self.client.post("/api/auth/representative-login/", {"email": "cust@example.com", "password": "again-pass-1"})
        self.assertEqual(response.status_code, 200)

    def test_a_login_left_by_a_deleted_representative_cannot_sign_in(self):
        rep = User.objects.create_user(username="rep@gone@example.com", email="gone@example.com", password="gone-pass")
        for path, body in (
            ("/api/auth/representative-login/", {"email": "gone@example.com", "password": "gone-pass"}),
            ("/api/auth/login/", {"username": "gone@example.com", "password": "gone-pass"}),
        ):
            with self.subTest(path):
                cache.clear()
                self.assertEqual(self.client.post(path, body).status_code, 401)
        self.assertFalse(hasattr(rep, "representative"))

    def test_approval_for_a_new_email(self):
        self._apply(email="brand-new@example.com", password="new-pass-1")
        self._approve()
        rep = User.objects.get(username="rep@brand-new@example.com")
        self.assertTrue(rep.check_password("new-pass-1"))
        self.assertFalse(User.objects.filter(username="brand-new@example.com").exists())


class SplittingSharedLoginsTests(TestCase):
    """Migration 0008: logins used for both sides become two."""

    def _split(self, reverse=False):
        from importlib import import_module
        from django.apps import apps as global_apps
        migration = import_module("accounts.migrations.0008_separate_representative_logins")
        (migration.join_again if reverse else migration.separate)(global_apps, None)

    def _user(self, username, *profiles, password="pw-1", **fields):
        user = User.objects.create_user(username=username, email=username, password=password, **fields)
        for profile in profiles:
            profile.objects.create(user=user, name=f"{profile.__name__} {username}")
        return user

    def test_a_shared_login_keeps_the_customer_and_the_representative_moves_to_a_new_one(self):
        shared = self._user("both@example.com", Customer, Representative, password="shared-pass")
        rep_id = shared.representative.pk
        self._split()

        shared.refresh_from_db()
        self.assertEqual(shared.username, "both@example.com")
        self.assertTrue(hasattr(shared, "customer"))
        self.assertFalse(Representative.objects.filter(user=shared).exists())
        rep = Representative.objects.get(pk=rep_id).user
        self.assertEqual((rep.username, rep.email), ("rep@both@example.com", "both@example.com"))
        self.assertTrue(rep.check_password("shared-pass"))  # the same at first, separate from now on
        self.assertFalse(hasattr(rep, "customer"))

    def test_a_representative_only_login_is_renamed_and_stays_the_same_login(self):
        rep = self._user("Ravi@Example.com", Representative)
        self._split()
        rep.refresh_from_db()
        self.assertEqual(rep.username, "rep@ravi@example.com")
        self.assertEqual(rep.representative.name, "Representative Ravi@Example.com")
        self.assertEqual(User.objects.count(), 1)

    def test_staff_and_customers_are_left_as_they_are(self):
        admin = self._user("boss", Representative, is_staff=True)
        cust = self._user("cara@example.com", Customer)
        self._split()
        admin.refresh_from_db()
        cust.refresh_from_db()
        self.assertEqual((admin.username, cust.username), ("boss", "cara@example.com"))
        self.assertFalse(Representative.objects.filter(user=admin).exists())
        self.assertEqual(Representative.objects.get().user.username, "rep@boss")

    def test_running_it_twice_changes_nothing_more(self):
        self._user("both@example.com", Customer, Representative)
        self._user("ravi@example.com", Representative)
        self._split()
        before = sorted(User.objects.values_list("username", flat=True))
        self._split()
        self.assertEqual(sorted(User.objects.values_list("username", flat=True)), before)

    def test_it_can_be_undone(self):
        shared = self._user("both@example.com", Customer, Representative)
        self._user("ravi@example.com", Representative)
        self._split()
        self._split(reverse=True)
        self.assertEqual(sorted(User.objects.values_list("username", flat=True)), ["both@example.com", "ravi@example.com"])
        shared.refresh_from_db()
        self.assertTrue(hasattr(shared, "representative") and hasattr(shared, "customer"))
