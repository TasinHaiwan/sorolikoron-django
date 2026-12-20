from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Customer, Representative
from . import offers
from .models import OfferAnswer, Service, ServiceRequest, TaskDismissal, TaskOffer, TaskStatus

# What a request's admin page posts for its read-only tables.
NO_INLINES = {f"{name}-{key}_FORMS": 0 for name in ("offers", "dismissals") for key in ("TOTAL", "INITIAL")}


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
        data |= {"status": "on_hold", **NO_INLINES}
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
        data |= {"details": "From the chat", **NO_INLINES}
        self.assertEqual(self.client.post(f"{url}{wanted}/change/", data).status_code, 302)
        self.assertEqual(ServiceRequest.objects.get(pk=wanted).details, "From the chat")


class OfferTestMixin:
    """One customer's request and three representatives to send it to."""

    def setUp(self):
        patcher = patch("tasks.notifications.dispatch_push")
        self.dispatch = patcher.start()
        self.addCleanup(patcher.stop)

        self.customer_user = User.objects.create_user(username="jane@example.com", password="pw")
        self.customer = Customer.objects.create(user=self.customer_user, name="Jane")
        self.a, self.b, self.c = (self._rep(name) for name in ("Asha", "Babul", "Chandan"))
        self.task = ServiceRequest.objects.create(
            requested_by=self.customer, service_title="Pick & Drop", contact_number="01711111111",
            details="One parcel", location="Mirpur",
        )

    def _rep(self, name, **kwargs):
        user = User.objects.create_user(username=f"{name.lower()}@example.com", password="pw")
        return Representative.objects.create(user=user, name=name, **{"is_available": True, **kwargs})

    def _api(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def _act(self, rep, action, **body):
        return self._api(rep.user).post(f"/api/rep/tasks/{self.task.pk}/{action}/", body, format="json")

    def _seen_by(self, rep):
        return self._api(rep.user).get("/api/rep/tasks/").json()

    def _state(self):
        self.task.refresh_from_db()
        return self.task.status, self.task.assigned_representative

    def _answers(self):
        return dict(self.task.offers.values_list("representative__name", "answer"))


class OfferTests(OfferTestMixin, TestCase):
    """A request sent to several representatives goes to the first one to confirm."""

    def test_sending_notifies_exactly_the_chosen_ones(self):
        offers.send(self.task.pk, [self.a, self.b])
        self.assertEqual([call.args[0] for call in self.dispatch.call_args_list], [self.a.user, self.b.user])
        # The representative app only opens the task from this type of notification.
        self.assertEqual(self.dispatch.call_args.kwargs["data"], {"type": "task_assigned", "task_id": self.task.pk})
        self.assertEqual([len(self._seen_by(rep)) for rep in (self.a, self.b, self.c)], [1, 1, 0])

    def test_the_customer_sees_pending_until_someone_confirms(self):
        mine = lambda: self._api(self.customer_user).get("/api/service-requests/").json()[0]["status"]
        offers.send(self.task.pk, [self.a, self.b])
        self.assertEqual(mine(), "pending")
        self._act(self.b, "confirm")
        self.assertEqual(mine(), "confirmed")

    def test_the_phone_number_is_hidden_until_they_confirm(self):
        offers.send(self.task.pk, [self.a, self.b])
        url = f"/api/rep/tasks/{self.task.pk}/"
        for seen in (self._seen_by(self.a)[0], self._api(self.a.user).get(url).json()):
            self.assertEqual((seen["is_offer"], seen["contact_number"], seen["details"]), (True, "", "One parcel"))
            self.assertNotIn("01711111111", str(seen))
        self._act(self.a, "confirm")
        seen = self._api(self.a.user).get(url).json()
        self.assertEqual((seen["is_offer"], seen["contact_number"]), (False, "01711111111"))

    def test_the_first_to_confirm_gets_it_and_the_others_lose_it(self):
        offers.send(self.task.pk, [self.a, self.b, self.c])
        self.dispatch.reset_mock()

        self.assertEqual(self._act(self.b, "confirm").status_code, 200)
        self.assertEqual(self._state(), (TaskStatus.CONFIRMED, self.b))
        self.assertIsNotNone(self.task.confirmed_at)
        # Only the customer hears about it, and Babul isn't told of a "new task".
        self.assertEqual([call.args[0] for call in self.dispatch.call_args_list], [self.customer_user])

        late = self._act(self.a, "confirm")
        self.assertEqual((late.status_code, late.json()["detail"]), (400, offers.TAKEN_MESSAGE))
        self.assertEqual(self._state(), (TaskStatus.CONFIRMED, self.b))
        self.assertEqual([len(self._seen_by(rep)) for rep in (self.a, self.b, self.c)], [0, 1, 0])
        self.assertEqual(self._api(self.a.user).get(f"/api/rep/tasks/{self.task.pk}/").status_code, 404)

    def test_the_one_who_got_it_can_finish_it(self):
        offers.send(self.task.pk, [self.a, self.b])
        for action, status in (("confirm", "confirmed"), ("start", "in_progress"), ("complete", "completed")):
            self.assertEqual(self._act(self.a, action).json(), {"status": status})

    def test_someone_it_was_not_sent_to_cannot_touch_it(self):
        offers.send(self.task.pk, [self.a])
        for action in ("confirm", "undo-confirm", "start", "complete", "dismiss"):
            self.assertEqual(self._act(self.c, action, reason="other").status_code, 404, action)
        self.assertEqual(self._state(), (TaskStatus.PENDING, None))

    def test_those_who_have_not_confirmed_cannot_start_complete_or_undo(self):
        offers.send(self.task.pk, [self.a, self.b])
        self._act(self.a, "confirm")
        for action in ("undo-confirm", "start", "complete"):
            self.assertEqual(self._act(self.b, action).status_code, 404, action)
        self.assertEqual(self._state(), (TaskStatus.CONFIRMED, self.a))

    def test_declining_removes_only_that_representative(self):
        offers.send(self.task.pk, [self.a, self.b])
        self.assertEqual(self._act(self.a, "dismiss").status_code, 400)  # a reason is needed
        self.assertEqual(self._act(self.a, "dismiss", reason="out_of_area", note="Too far").status_code, 200)

        self.assertEqual(self._state(), (TaskStatus.PENDING, None))
        self.assertEqual([len(self._seen_by(rep)) for rep in (self.a, self.b)], [0, 1])
        offer = self.task.offers.get(representative=self.a)
        self.assertEqual((offer.answer, offer.reason, offer.note), (OfferAnswer.DECLINED, "out_of_area", "Too far"))
        self.assertEqual(self._act(self.a, "confirm").status_code, 400)
        self.assertEqual(self._act(self.b, "confirm").status_code, 200)

    def test_declining_does_not_count_against_them(self):
        offers.send(self.task.pk, [self.a])
        self._act(self.a, "dismiss", reason="other")
        today = timezone.now().date().isoformat()
        report = self._api(self.a.user).get(f"/api/rep/report/?date_from={today}&date_to={today}").json()
        self.assertEqual(report["tasks"]["dismissed"], 0)

    def test_declining_one_that_was_just_taken_changes_nothing_for_the_winner(self):
        offers.send(self.task.pk, [self.a, self.b])
        self._act(self.a, "confirm")
        self.assertEqual(self._act(self.b, "dismiss", reason="other").status_code, 200)
        self.assertEqual(self._state(), (TaskStatus.CONFIRMED, self.a))

    def test_undoing_a_confirmation_opens_it_to_everyone_again(self):
        offers.send(self.task.pk, [self.a, self.b, self.c])
        self._act(self.c, "dismiss", reason="other")
        self._act(self.a, "confirm")
        self.assertEqual(self._act(self.a, "undo-confirm").json(), {"status": "pending"})
        self.assertEqual(self._state(), (TaskStatus.PENDING, None))
        self.assertIsNone(self.task.confirmed_at)
        self.assertEqual([len(self._seen_by(rep)) for rep in (self.a, self.b, self.c)], [1, 1, 0])
        self.assertEqual(self._act(self.b, "confirm").status_code, 200)

    def test_cancelling_after_confirming_returns_it_to_admin(self):
        offers.send(self.task.pk, [self.a, self.b])
        self._act(self.a, "confirm")
        self.assertEqual(self._act(self.a, "dismiss", reason="other", note="Ill").status_code, 200)

        # The customer isn't told it was dismissed, because admin will find someone else.
        self.assertEqual(self._state(), (TaskStatus.PENDING, None))
        self.assertIsNone(self.task.confirmed_at)
        self.assertEqual(self._answers(), {"Asha": "declined", "Babul": "closed"})
        self.assertEqual(TaskDismissal.objects.get().representative, self.a)
        # Nobody can take it until admin sends it again.
        self.assertEqual(self._seen_by(self.b), [])
        res = self._act(self.b, "confirm")
        self.assertEqual((res.status_code, res.json()["detail"]), (400, offers.NOT_OPEN_MESSAGE))

        self.assertEqual(offers.send(self.task.pk, [self.b]), [self.b])
        self.assertEqual(self._act(self.b, "confirm").status_code, 200)

    def test_sending_again_asks_those_who_declined_but_not_those_still_waiting(self):
        offers.send(self.task.pk, [self.a, self.b])
        self._act(self.a, "dismiss", reason="out_of_area", note="Too far")
        self.dispatch.reset_mock()
        self.assertEqual(offers.send(self.task.pk, [self.a, self.b, self.c]), [self.a, self.c])
        self.assertEqual(self.dispatch.call_count, 2)
        self.assertEqual(set(self._answers().values()), {"waiting"})
        self.assertEqual(self.task.offers.get(representative=self.a).reason, "")

    def test_a_direct_assignment_still_works_and_ends_the_offers(self):
        offers.send(self.task.pk, [self.a, self.b])
        self.task.assigned_representative = self.c
        self.task.save()
        self.assertEqual([len(self._seen_by(rep)) for rep in (self.a, self.b, self.c)], [0, 0, 1])
        self.assertEqual(self._act(self.a, "confirm").json()["detail"], offers.TAKEN_MESSAGE)

        self._act(self.c, "confirm")
        self._act(self.c, "undo-confirm")  # assigned by admin, so it stays theirs
        self.assertEqual(self._state(), (TaskStatus.PENDING, self.c))
        self._act(self.c, "dismiss", reason="other")
        self.assertEqual(self._state(), (TaskStatus.DISMISSED, None))
        self.assertEqual([self._seen_by(rep) for rep in (self.a, self.b, self.c)], [[], [], []])

    def test_admin_taking_it_back_does_not_open_it_to_the_others(self):
        offers.send(self.task.pk, [self.a, self.b])
        self._act(self.a, "confirm")
        self.task.refresh_from_db()
        self.task.assigned_representative = None
        self.task.status = TaskStatus.PENDING
        self.task.save()
        self.assertEqual([self._seen_by(rep) for rep in (self.a, self.b)], [[], []])

    def test_putting_it_on_hold_ends_the_offers_until_admin_sends_it_again(self):
        offers.send(self.task.pk, [self.a, self.b])
        for status in (TaskStatus.ON_HOLD, TaskStatus.PENDING):
            self.task.refresh_from_db()
            self.task.status = status
            self.task.save()
            self.assertEqual(self._seen_by(self.a), [])
            self.assertEqual(self._act(self.a, "confirm").status_code, 400)
        self.assertEqual(offers.send(self.task.pk, [self.a]), [self.a])
        self.assertEqual(len(self._seen_by(self.a)), 1)

    def test_sending_a_parked_or_dismissed_request_starts_it_again(self):
        for status in (TaskStatus.ON_HOLD, TaskStatus.DISMISSED):
            with self.subTest(status):
                ServiceRequest.objects.update(status=status, dismiss_reason="other", dismiss_note="Ill")
                TaskOffer.objects.all().delete()
                offers.send(self.task.pk, [self.a])
                self.assertEqual(self._state(), (TaskStatus.PENDING, None))
                self.assertEqual(self.task.dismiss_note, "")
                self.assertEqual(len(self._seen_by(self.a)), 1)

    def test_a_request_someone_has_or_that_is_over_cannot_be_sent(self):
        for fields in (
            {"assigned_representative": self.b, "status": TaskStatus.PENDING},
            {"assigned_representative": self.b, "status": TaskStatus.IN_PROGRESS},
            {"assigned_representative": None, "status": TaskStatus.COMPLETED},
        ):
            with self.subTest(fields):
                ServiceRequest.objects.update(**fields)
                self.assertIsNone(offers.send(self.task.pk, [self.a]))
        self.assertFalse(TaskOffer.objects.exists())


class OfferRaceTests(OfferTestMixin, TransactionTestCase):
    """Uses real, separate database connections, as the live server does."""

    def test_only_one_of_several_confirming_at_the_same_moment_gets_it(self):
        reps = [self.a, self.b, self.c, *(self._rep(f"Rep{i}") for i in range(3))]
        offers.send(self.task.pk, reps)
        for attempt in range(5):
            together = Barrier(len(reps))

            def confirm(rep):
                try:
                    client = self._api(rep.user)
                    together.wait()
                    return client.post(f"/api/rep/tasks/{self.task.pk}/confirm/").status_code
                finally:
                    connection.close()

            with ThreadPoolExecutor(len(reps)) as pool:
                codes = list(pool.map(confirm, reps))
            self.assertEqual(sorted(codes), [200] + [400] * (len(reps) - 1))
            winner = reps[codes.index(200)]
            self.assertEqual(self._state(), (TaskStatus.CONFIRMED, winner))
            self.assertEqual(self._act(winner, "undo-confirm").status_code, 200)


class SendFromAdminTests(OfferTestMixin, TestCase):
    """The admin pages for sending a request and following what happened to it."""

    LIST_URL = "/admin/tasks/servicerequest/"

    def setUp(self):
        super().setUp()
        self.away = self._rep("Dipu", is_available=False)
        self.client.force_login(User.objects.create_superuser(username="admin@example.com", password="pw"))
        self.page = f"{self.LIST_URL}{self.task.pk}/change/"
        self.send_page = f"{self.LIST_URL}{self.task.pk}/send/"

    def _send(self, *reps):
        return self.client.post(self.send_page, {"representatives": [rep.pk for rep in reps]}, follow=True)

    def _tickable(self):
        return [row["rep"].name for row in self.client.get(self.send_page).context["rows"] if row["can_tick"]]

    def test_admin_ticks_some_and_sends(self):
        self.assertContains(self.client.get(self.page), self.send_page)
        self.assertEqual(self._tickable(), ["Asha", "Babul", "Chandan"])
        self.assertContains(self._send(self.a, self.b), "Sent to Asha, Babul.")
        self.assertEqual(self._answers(), {"Asha": "waiting", "Babul": "waiting"})
        self.assertEqual(self._tickable(), ["Chandan"])

    def test_the_list_shows_where_each_request_stands(self):
        shown = lambda: self.client.get(self.LIST_URL).content.decode()
        found = lambda value: len(self.client.get(f"{self.LIST_URL}?sent={value}").context["cl"].result_list)
        self.assertEqual([found(v) for v in ("no", "waiting", "back")], [1, 0, 0])
        self._send(self.a, self.b)
        self.assertIn("Waiting for 2 of 2", shown())
        self.assertEqual([found(v) for v in ("no", "waiting", "back")], [0, 1, 0])
        self._act(self.a, "dismiss", reason="other")
        self._act(self.b, "dismiss", reason="other")
        self.assertIn("Nobody took it", shown())
        self.assertEqual([found(v) for v in ("no", "waiting", "back")], [0, 0, 1])
        self._send(self.c)
        self._act(self.c, "confirm")
        self.assertIn("3 sent, 1 accepted", shown())
        self.assertEqual([found(v) for v in ("no", "waiting", "back")], [0, 0, 0])

    def test_the_requests_page_lists_every_answer(self):
        self._send(self.a, self.b, self.c)
        self._act(self.a, "dismiss", reason="out_of_area", note="Too far")
        self._act(self.b, "confirm")
        html = self.client.get(self.page).content.decode()
        for text in ("Declined", "Out of Area", "Too far", "Accepted", "Someone else took it first"):
            self.assertIn(text, html)
        self.assertNotIn(self.send_page, html)

    def test_sending_needs_at_least_one_who_is_available(self):
        self.assertContains(self._send(), "Tick at least one representative.")
        self.assertContains(self._send(self.away), "no longer available")
        self.assertFalse(TaskOffer.objects.exists())

    def test_a_request_someone_has_explains_why_it_cannot_be_sent(self):
        self.task.assigned_representative = self.c
        self.task.save()
        self.assertContains(self.client.get(self.send_page, follow=True), "Chandan already has this request")
        self.assertContains(self._send(self.a), "Chandan already has this request")
        ServiceRequest.objects.update(assigned_representative=None, status=TaskStatus.COMPLETED)
        self.assertContains(self.client.get(self.send_page, follow=True), "This request is Completed")
        self.assertFalse(TaskOffer.objects.exists())

    def test_admin_is_told_when_the_details_are_missing(self):
        self.assertNotContains(self.client.get(self.send_page), "Add them from the chat")
        ServiceRequest.objects.update(details="", location="")
        self.assertContains(self.client.get(self.send_page), "The details and location are empty.")

    def test_staff_without_permission_cannot_send(self):
        staff = User.objects.create_user(username="staff@example.com", password="pw", is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.get(self.send_page).status_code, 403)
        self.assertEqual(self._send(self.a).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(self.send_page).status_code, 302)
        self.assertFalse(TaskOffer.objects.exists())

    def _open_page(self):
        """What the admin's browser would send back if Save were pressed untouched."""
        html = self.client.get(self.page).content.decode()
        form = self.client.get(self.page).context["adminform"].form
        data = dict(NO_INLINES)
        for name in form.fields:
            if name == "is_custom":
                continue
            field, value = form[name], form[name].value()
            if name == "confirmed_at":
                parts = field.field.widget.decompress(value)
                for i, part in enumerate(parts):
                    text = "" if part is None else str(part)
                    data[f"{name}_{i}"] = data[f"initial-{name}_{i}"] = text
                self.assertIn(f'name="initial-{name}_0"', html)
                continue
            data[name] = "" if value is None else value
            if field.field.show_hidden_initial:
                self.assertIn(f'name="{field.html_initial_name}"', html)
                data[field.html_initial_name] = data[name]
        return data

    def test_saving_a_page_opened_before_someone_confirmed_keeps_their_confirmation(self):
        self._send(self.a, self.b)
        data = self._open_page()
        self._act(self.b, "confirm")
        self.task.refresh_from_db()
        confirmed_at = self.task.confirmed_at

        res = self.client.post(self.page, {**data, "details": "Two parcels"})
        self.assertEqual(res.status_code, 302)
        self.assertEqual(self._state(), (TaskStatus.CONFIRMED, self.b))
        self.assertEqual((self.task.details, self.task.confirmed_at), ("Two parcels", confirmed_at))
        self.assertEqual(self._answers(), {"Asha": "waiting", "Babul": "accepted"})

    def test_admin_can_still_change_those_fields_on_the_page(self):
        data = self._open_page()
        self.client.post(self.page, {**data, "assigned_representative": self.c.pk})
        self.assertEqual(self._state(), (TaskStatus.PENDING, self.c))
        data = self._open_page()
        self.client.post(self.page, {**data, "status": "completed"})
        self.assertEqual(self._state(), (TaskStatus.COMPLETED, self.c))
