from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Customer, Representative
from .models import Service, ServiceRequest, TaskDismissal, TaskStatus


class TaskLifecycleNotificationTests(TestCase):
    """
    Confirms the three rep-triggered status transitions, and admin-style
    assignment, each dispatch exactly one push to the right person —
    mocking tasks.notifications.dispatch_push so no real FCM call is made.
    """

    def setUp(self):
        self.client = APIClient()

        self.customer_user = User.objects.create_user(username="jane@example.com", password="pw")
        self.customer = Customer.objects.create(user=self.customer_user, name="Jane")

        self.rep_user = User.objects.create_user(username="rep@example.com", password="pw")
        self.rep = Representative.objects.create(user=self.rep_user, name="Rep")

        self.task = ServiceRequest.objects.create(
            requested_by=self.customer,
            service_title="Pipe repair",
            contact_number="0123456789",
            status=TaskStatus.PENDING,
        )
        self.client.force_authenticate(self.rep_user)

    def test_confirm_notifies_the_customer(self):
        with patch("tasks.notifications.dispatch_push") as mock_dispatch:
            # The task must already be assigned to this rep to confirm it.
            self.task.assigned_representative = self.rep
            self.task.save()
            mock_dispatch.reset_mock()  # ignore the assignment push triggered by that save()

            response = self.client.post(f"/api/rep/tasks/{self.task.id}/confirm/")

        self.assertEqual(response.status_code, 200)
        mock_dispatch.assert_called_once()
        args, kwargs = mock_dispatch.call_args
        self.assertEqual(args[0], self.customer_user)

    def test_start_notifies_the_customer(self):
        # Assignment and the status change must be separate save()s: the
        # existing reassignment signal always resets status to PENDING
        # whenever assigned_representative changes in the same save().
        with patch("tasks.notifications.dispatch_push"):  # ignore the assignment push
            self.task.assigned_representative = self.rep
            self.task.save()
            self.task.status = TaskStatus.CONFIRMED
            self.task.save()

        with patch("tasks.notifications.dispatch_push") as mock_dispatch:
            response = self.client.post(f"/api/rep/tasks/{self.task.id}/start/")

        self.assertEqual(response.status_code, 200)
        mock_dispatch.assert_called_once()
        self.assertEqual(mock_dispatch.call_args[0][0], self.customer_user)

    def test_complete_notifies_the_customer(self):
        with patch("tasks.notifications.dispatch_push"):  # ignore the assignment push
            self.task.assigned_representative = self.rep
            self.task.save()
            self.task.status = TaskStatus.IN_PROGRESS
            self.task.save()

        with patch("tasks.notifications.dispatch_push") as mock_dispatch:
            response = self.client.post(f"/api/rep/tasks/{self.task.id}/complete/")

        self.assertEqual(response.status_code, 200)
        mock_dispatch.assert_called_once()
        self.assertEqual(mock_dispatch.call_args[0][0], self.customer_user)

    def test_assigning_a_rep_notifies_that_rep(self):
        with patch("tasks.notifications.dispatch_push") as mock_dispatch:
            self.task.assigned_representative = self.rep
            self.task.save()

        mock_dispatch.assert_called_once()
        self.assertEqual(mock_dispatch.call_args[0][0], self.rep_user)

    def test_reassigning_to_a_different_rep_notifies_the_new_rep_only(self):
        with patch("tasks.notifications.dispatch_push"):  # ignore the first assignment push
            self.task.assigned_representative = self.rep
            self.task.save()

        other_rep_user = User.objects.create_user(username="rep2@example.com", password="pw")
        other_rep = Representative.objects.create(user=other_rep_user, name="Rep Two")

        with patch("tasks.notifications.dispatch_push") as mock_dispatch:
            self.task.assigned_representative = other_rep
            self.task.save()

        mock_dispatch.assert_called_once()
        self.assertEqual(mock_dispatch.call_args[0][0], other_rep_user)

    def test_saving_with_no_assignment_change_does_not_notify(self):
        with patch("tasks.notifications.dispatch_push"):  # ignore the assignment push
            self.task.assigned_representative = self.rep
            self.task.save()

        with patch("tasks.notifications.dispatch_push") as mock_dispatch:
            self.task.details = "updated details"
            self.task.save()

        mock_dispatch.assert_not_called()


class RepTaskDetailViewTests(TestCase):
    def setUp(self):
        self.client = APIClient()

        self.customer_user = User.objects.create_user(username="jane@example.com", password="pw")
        self.customer = Customer.objects.create(user=self.customer_user, name="Jane")

        self.rep_user = User.objects.create_user(username="rep@example.com", password="pw")
        self.rep = Representative.objects.create(user=self.rep_user, name="Rep")

        # Creating with assigned_representative already set fires the
        # real assignment-notification signal (not what this test class
        # is about) — mock it so no background thread outlives the test.
        with patch("tasks.notifications.dispatch_push"):
            self.task = ServiceRequest.objects.create(
                requested_by=self.customer,
                service_title="Pipe repair",
                contact_number="0123456789",
                status=TaskStatus.PENDING,
                assigned_representative=self.rep,
            )
        self.client.force_authenticate(self.rep_user)

    def test_rep_can_fetch_their_own_assigned_task(self):
        response = self.client.get(f"/api/rep/tasks/{self.task.id}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], self.task.id)

    def test_fetching_a_task_assigned_to_someone_else_404s(self):
        other_rep_user = User.objects.create_user(username="rep2@example.com", password="pw")
        Representative.objects.create(user=other_rep_user, name="Rep Two")
        self.client.force_authenticate(other_rep_user)

        response = self.client.get(f"/api/rep/tasks/{self.task.id}/")
        self.assertEqual(response.status_code, 404)

    def test_fetching_a_dismissed_task_404s_since_it_clears_the_assignment(self):
        self.task.assigned_representative = None
        self.task.status = TaskStatus.DISMISSED
        self.task.save()

        response = self.client.get(f"/api/rep/tasks/{self.task.id}/")
        self.assertEqual(response.status_code, 404)


class PublicServiceListTests(TestCase):
    """The service catalogue is public (the website shows it to visitors);
    a visitor still can't see or send service requests."""

    def setUp(self):
        Service.objects.create(title="Hall Office", order=0)
        Service.objects.create(title="Retired service", order=1, is_active=False)
        self.client = APIClient()

    def test_visitor_can_list_active_services(self):
        res = self.client.get("/api/services/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual([s["title"] for s in res.json()], ["Hall Office"])

    def test_visitor_cannot_use_service_requests(self):
        self.assertEqual(self.client.get("/api/service-requests/").status_code, 401)
        res = self.client.post("/api/service-requests/", {"service_title": "Hall Office", "contact_number": "01712345678"}, format="json")
        self.assertEqual(res.status_code, 401)


class OnHoldAndAdminStatusTests(TestCase):
    """Admin can put any task in any status, "On hold" included."""

    LIST_URL = "/admin/tasks/servicerequest/"

    def setUp(self):
        self.admin_user = User.objects.create_superuser(username="admin@example.com", password="pw")
        self.client.force_login(self.admin_user)

        self.customer_user = User.objects.create_user(username="jane@example.com", password="pw")
        self.customer = Customer.objects.create(user=self.customer_user, name="Jane")
        self.rep = self._rep("rep@example.com")

        patcher = patch("tasks.notifications.dispatch_push")
        self.dispatch = patcher.start()
        self.addCleanup(patcher.stop)

        self.task = self._task(assigned_representative=self.rep)

    def _rep(self, username):
        return Representative.objects.create(
            user=User.objects.create_user(username=username, password="pw"), name=username,
        )

    def _task(self, **kwargs):
        return ServiceRequest.objects.create(
            requested_by=self.customer, service_title="Pipe repair", contact_number="0123456789", **kwargs,
        )

    def _api(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def _open_list(self):
        """What the admin's browser would send back if Save were pressed untouched."""
        formset = self.client.get(self.LIST_URL).context["cl"].formset
        data = {f"form-{key}": formset.management_form[key].value() for key in ("TOTAL_FORMS", "INITIAL_FORMS")}
        for form in formset:
            data[form["id"].html_name] = form.instance.pk
            for name in ("status", "assigned_representative"):
                value = form[name].value()
                data[form[name].html_name] = data[form[name].html_initial_name] = "" if value is None else value
        data["_save"] = "Save"
        return data

    def _prefix(self, data, task):
        return next(k[: -len("-id")] for k, v in data.items() if k.endswith("-id") and v == task.pk)

    def _save_list(self, data):
        self.assertEqual(self.client.post(self.LIST_URL, data).status_code, 302)
        self.task.refresh_from_db()

    def test_admin_can_move_a_task_from_any_status_to_any_status(self):
        for before in TaskStatus.values:
            for after in TaskStatus.values:
                with self.subTest(before=before, after=after):
                    ServiceRequest.objects.filter(pk=self.task.pk).update(status=before)
                    data = self._open_list()
                    data[f"{self._prefix(data, self.task)}-status"] = after
                    self._save_list(data)
                    self.assertEqual(self.task.status, after)

    def test_the_list_page_really_sends_the_loaded_value_back(self):
        html = self.client.get(self.LIST_URL).content.decode()
        self.assertIn('name="initial-form-0-status"', html)
        self.assertIn('name="initial-form-0-assigned_representative"', html)

    def test_status_can_be_changed_on_the_tasks_own_page(self):
        url = f"{self.LIST_URL}{self.task.pk}/change/"
        form = self.client.get(url).context["adminform"].form
        data = {name: form[name].value() or "" for name in form.fields if name != "is_custom"}
        data |= {"status": "on_hold", "dismissals-TOTAL_FORMS": 0, "dismissals-INITIAL_FORMS": 0}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, TaskStatus.ON_HOLD)

    def test_saving_an_old_list_page_keeps_a_representatives_change(self):
        other = self._task()
        data = self._open_list()
        ServiceRequest.objects.filter(pk=self.task.pk).update(status=TaskStatus.CONFIRMED)
        data[f"{self._prefix(data, other)}-status"] = "on_hold"
        self._save_list(data)
        other.refresh_from_db()
        self.assertEqual(other.status, TaskStatus.ON_HOLD)
        self.assertEqual(self.task.status, TaskStatus.CONFIRMED)

    def test_assigning_a_rep_on_an_old_list_page_still_starts_fresh(self):
        data = self._open_list()
        ServiceRequest.objects.filter(pk=self.task.pk).update(status=TaskStatus.IN_PROGRESS)
        data[f"{self._prefix(data, self.task)}-assigned_representative"] = self._rep("rep2@example.com").pk
        self._save_list(data)
        self.assertEqual(self.task.status, TaskStatus.PENDING)

    def test_a_status_picked_while_assigning_a_rep_is_kept(self):
        data = self._open_list()
        prefix = self._prefix(data, self.task)
        data[f"{prefix}-assigned_representative"] = self._rep("rep2@example.com").pk
        data[f"{prefix}-status"] = "on_hold"
        self._save_list(data)
        self.assertEqual(self.task.status, TaskStatus.ON_HOLD)

    def test_customer_sees_an_on_hold_request_among_ongoing_ones(self):
        ServiceRequest.objects.filter(pk=self.task.pk).update(status=TaskStatus.ON_HOLD)
        res = self._api(self.customer_user).get("/api/service-requests/?ongoing=true")
        self.assertEqual([r["status"] for r in res.json()], ["on_hold"])

    def test_representative_sees_an_on_hold_task_but_cannot_act_on_it(self):
        ServiceRequest.objects.filter(pk=self.task.pk).update(status=TaskStatus.ON_HOLD)
        api = self._api(self.rep.user)
        self.assertEqual([t["status"] for t in api.get("/api/rep/tasks/").json()], ["on_hold"])
        for action in ("confirm", "undo-confirm", "start", "complete", "dismiss"):
            res = api.post(f"/api/rep/tasks/{self.task.pk}/{action}/", {"reason": "other"}, format="json")
            self.assertEqual(res.status_code, 400, action)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, TaskStatus.ON_HOLD)
        self.assertFalse(TaskDismissal.objects.exists())


class ChatRequestTests(TestCase):
    """The website saves a request when the customer picks WhatsApp or Messenger."""

    URL = "/api/service-requests/"

    def setUp(self):
        self.user = User.objects.create_user(username="jane@example.com", password="pw")
        self.customer = Customer.objects.create(user=self.user, name="Jane", phone="01711111111")
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def _pick(self, channel="whatsapp", title="Pick & Drop", **extra):
        return self.api.post(self.URL, {"service_title": title, "channel": channel, **extra}, format="json")

    def test_picking_an_app_saves_a_pending_request_with_that_app(self):
        res = self._pick("messenger")
        self.assertEqual(res.status_code, 201)
        request = ServiceRequest.objects.get()
        self.assertEqual((request.requested_by, request.service_title, request.channel, request.status),
                         (self.customer, "Pick & Drop", "messenger", TaskStatus.PENDING))
        listed = self.api.get(self.URL).json()[0]
        self.assertEqual(listed["channel"], "messenger")
        self.assertIn("updated_at", listed)

    def test_the_phone_number_comes_from_the_profile(self):
        self._pick()
        self.assertEqual(ServiceRequest.objects.get().contact_number, "01711111111")

    def test_a_customer_without_a_saved_number_can_still_ask_in_a_chat(self):
        Customer.objects.filter(pk=self.customer.pk).update(phone="")
        self.user.refresh_from_db()
        self.assertEqual(self._pick().status_code, 201)
        self.assertEqual(ServiceRequest.objects.get().contact_number, "")

    def test_a_request_without_a_chat_still_needs_a_number(self):
        for body in ({"service_title": "Hall Office"}, {"service_title": "Hall Office", "contact_number": ""}):
            res = self.api.post(self.URL, body, format="json")
            self.assertEqual(res.status_code, 400)
            self.assertIn("contact_number", res.json())
        self.assertFalse(ServiceRequest.objects.exists())

    def test_the_mobile_apps_form_works_as_before(self):
        res = self.api.post(self.URL, {
            "service_title": "Hall Office", "is_custom": False, "details": "Two forms",
            "contact_number": "01999999999", "preferred_date": None, "location": "",
        }, format="json")
        self.assertEqual(res.status_code, 201)
        request = ServiceRequest.objects.get()
        self.assertEqual((request.contact_number, request.details, request.channel), ("01999999999", "Two forms", ""))

    def test_an_unknown_app_is_refused(self):
        res = self._pick("telegram")
        self.assertEqual(res.status_code, 400)
        self.assertIn("channel", res.json())

    def test_a_visitor_cannot_save_a_request(self):
        res = APIClient().post(self.URL, {"service_title": "Pick & Drop", "channel": "whatsapp"}, format="json")
        self.assertEqual(res.status_code, 401)

    def test_picking_again_right_away_keeps_one_request_with_the_latest_app(self):
        first = self._pick("whatsapp").json()
        second = self._pick("messenger").json()
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(ServiceRequest.objects.get().channel, "messenger")

    def test_these_are_separate_requests(self):
        def age(**fields):
            ServiceRequest.objects.update(**fields)

        rep = Representative.objects.create(user=User.objects.create_user(username="rep@example.com"), name="Rep")
        cases = {
            "another service": lambda: self._pick(title="Hall Office"),
            "a custom request with the same name": lambda: self._pick(is_custom=True),
            "asked again later": lambda: (age(created_at=timezone.now() - timedelta(minutes=6)), self._pick()),
            "the first one is already being handled": lambda: (age(status=TaskStatus.CONFIRMED), self._pick()),
            "the first one was put on hold": lambda: (age(status=TaskStatus.ON_HOLD), self._pick()),
            "a representative already has the first one": lambda: (age(assigned_representative=rep), self._pick()),
        }
        for name, again in cases.items():
            with self.subTest(name):
                ServiceRequest.objects.all().delete()
                self._pick()
                again()
                self.assertEqual(ServiceRequest.objects.count(), 2)

    def test_two_customers_asking_for_the_same_service_stay_separate(self):
        self._pick()
        other = User.objects.create_user(username="omar@example.com", password="pw")
        Customer.objects.create(user=other, name="Omar")
        self.api.force_authenticate(other)
        self._pick()
        self.assertEqual(ServiceRequest.objects.count(), 2)

    def test_admin_sees_the_app_and_can_find_and_save_the_request(self):
        Customer.objects.filter(pk=self.customer.pk).update(phone="")
        self.user.refresh_from_db()
        wanted = self._pick("messenger").json()["id"]
        self._pick("whatsapp", title="Hall Office")
        self.client.force_login(User.objects.create_superuser(username="admin@example.com", password="pw"))
        url = "/admin/tasks/servicerequest/"

        self.assertContains(self.client.get(url), "Requested via")
        for query in (f"?q={wanted}", "?channel=messenger", "?q=Pick"):
            found = [r.pk for r in self.client.get(url + query).context["cl"].result_list]
            self.assertEqual(found, [wanted], query)

        form = self.client.get(f"{url}{wanted}/change/").context["adminform"].form
        data = {name: form[name].value() or "" for name in form.fields if name != "is_custom"}
        data |= {"details": "From the chat", "dismissals-TOTAL_FORMS": 0, "dismissals-INITIAL_FORMS": 0}
        self.assertEqual(self.client.post(f"{url}{wanted}/change/", data).status_code, 302)
        self.assertEqual(ServiceRequest.objects.get(pk=wanted).details, "From the chat")
