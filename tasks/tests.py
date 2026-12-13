from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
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
