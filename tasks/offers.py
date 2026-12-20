"""Sending one request to several representatives: the first to confirm gets it.

Admin picks who it goes to, and each of them gets a `TaskOffer`. Until someone
confirms, the request stays Pending with nobody assigned, so that is all the customer
sees. An offer is open while it's unanswered and its request is still like that. So
the moment one representative gets the request it closes for the others, and undoing
that confirmation opens it for them again.
"""

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import OfferAnswer, ServiceRequest, TaskOffer, TaskStatus
from .notifications import notify_task_offered

# On hold or dismissed, sending it starts it again from Pending.
SENDABLE_STATUSES = [TaskStatus.PENDING, TaskStatus.ON_HOLD, TaskStatus.DISMISSED]

TAKEN_MESSAGE = "Another representative already took this task"
NOT_OPEN_MESSAGE = "This task is no longer available"


def can_send(task):
    return task.assigned_representative_id is None and task.status in SENDABLE_STATUSES


def tasks_for(representative):
    """The requests a representative can see: their own, and those open to them."""
    open_to_them = TaskOffer.objects.filter(
        representative=representative,
        answer=OfferAnswer.WAITING,
        service_request__assigned_representative=None,
        service_request__status=TaskStatus.PENDING,
    )
    return ServiceRequest.objects.filter(
        Q(assigned_representative=representative) | Q(pk__in=open_to_them.values("service_request"))
    )


def send(task_id, representatives):
    """Sends a request to these representatives and returns the ones it went to, or
    None if it can't be sent any more. Someone who has it waiting isn't asked twice;
    someone who declined earlier is asked again."""
    with transaction.atomic():
        task = ServiceRequest.objects.select_for_update().get(pk=task_id)
        if not can_send(task):
            return None
        if task.status != TaskStatus.PENDING:
            task.status = TaskStatus.PENDING
            task.dismiss_reason = task.dismiss_note = ""  # kept in its TaskDismissal
            task.save()
        waiting = set(
            task.offers.filter(answer=OfferAnswer.WAITING).values_list("representative_id", flat=True)
        )
        sent_to = [rep for rep in representatives if rep.pk not in waiting]
        for rep in sent_to:
            TaskOffer.objects.update_or_create(
                service_request=task,
                representative=rep,
                defaults={
                    "answer": OfferAnswer.WAITING, "reason": "", "note": "",
                    "sent_at": timezone.now(), "answered_at": None,
                },
            )
    for rep in sent_to:
        notify_task_offered(task, rep)
    return sent_to


def lock_task(task_id, representative):
    """The request and this representative's offer for it (None if it was assigned to
    them directly), or (None, None) if it never went to them. Must run in a
    transaction: the lock makes confirmations wait for each other, so only the first
    one finds the request still free."""
    task = ServiceRequest.objects.select_for_update().filter(pk=task_id).first()
    if task is None:
        return None, None
    offer = task.offers.filter(representative=representative).first()
    if offer is None and task.assigned_representative_id != representative.pk:
        return None, None
    return task, offer


def why_not_open(task, offer):
    """Why this offer can't be confirmed, or None if it can."""
    if task.assigned_representative_id is not None:
        return TAKEN_MESSAGE
    if offer.answer != OfferAnswer.WAITING or task.status != TaskStatus.PENDING:
        return NOT_OPEN_MESSAGE
    return None


def accept(task, offer):
    now = timezone.now()
    _answer(offer, OfferAnswer.ACCEPTED, now)
    _set(
        task, assigned_representative=offer.representative, status=TaskStatus.CONFIRMED,
        confirmed_at=now, updated_at=now,
    )


def undo_accept(task, offer):
    """Back to how it was before they confirmed, for the others it was sent to as well."""
    _answer(offer, OfferAnswer.WAITING, None)
    _set(
        task, assigned_representative=None, status=TaskStatus.PENDING,
        confirmed_at=None, updated_at=timezone.now(),
    )


def decline(offer, reason, note):
    offer.reason, offer.note = reason, note
    _answer(offer, OfferAnswer.DECLINED, timezone.now())


def _answer(offer, answer, answered_at):
    offer.answer, offer.answered_at = answer, answered_at
    offer.save()


def _set(task, **fields):
    """Saves without the signals in models.py: they treat a change of representative as
    admin's doing, so they would close the other offers and announce a "new task"."""
    ServiceRequest.objects.filter(pk=task.pk).update(**fields)
    for name, value in fields.items():
        setattr(task, name, value)
