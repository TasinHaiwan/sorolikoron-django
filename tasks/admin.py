from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from accounts.models import Representative
from . import offers
from .models import (
    HomeBanner, OfferAnswer, Service, ServiceRequest, TaskDismissal, TaskOffer, TaskStatus,
)


@admin.register(Service)
class ServiceAdmin(admin.ModelAdmin):
    list_display = ("id", "title", "icon_slug", "color_hex", "order", "is_active")
    list_editable = ("order", "is_active")
    search_fields = ("title",)
    ordering = ("order",)


@admin.register(HomeBanner)
class HomeBannerAdmin(admin.ModelAdmin):
    list_display = ("id", "thumbnail", "caption", "order", "is_active", "created_at")
    list_editable = ("order", "is_active")
    ordering = ("order", "id")

    @admin.display(description="Preview")
    def thumbnail(self, obj):
        if not obj.image:
            return "(no image)"
        return format_html(
            '<img src="{}" style="height: 48px; border-radius: 4px;" />', obj.image.url
        )


class TaskDismissalInline(admin.TabularInline):
    model = TaskDismissal
    extra = 0
    readonly_fields = ("representative", "reason", "note", "dismissed_at")
    can_delete = False


class TaskOfferInline(admin.TabularInline):
    """Who it was sent to and what they said. Sending happens on its own page."""
    model = TaskOffer
    verbose_name_plural = "sent to"
    extra = 0
    fields = readonly_fields = ("representative", "result", "reason", "note", "sent_at", "answered_at")
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    @admin.display(description="Answer")
    def result(self, obj):
        return offer_result(obj.service_request, obj)


def offer_result(task, offer):
    """What an offer's state means to admin."""
    if offer.answer == OfferAnswer.WAITING and task.assigned_representative_id is not None:
        return "Someone else took it first"
    if offer.answer == OfferAnswer.CLOSED:
        return "No longer on offer"
    return offer.get_answer_display()


class ServiceRequestForm(forms.ModelForm):
    """The task list's rows and the task's own page.

    Saving submits every field, and Django compares them with the database as it is
    *now*: a representative's change made while the page was open (confirming it, say)
    would look like an admin edit and be undone. So the fields a representative can
    change also carry the value they were loaded with, and only what the admin really
    changed is saved."""

    REP_FIELDS = ("status", "assigned_representative", "dismiss_reason", "dismiss_note", "confirmed_at")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._guarded = [name for name in self.REP_FIELDS if name in self.fields]
        for name in self._guarded:
            self.fields[name].show_hidden_initial = True

    def clean(self):
        super().clean()
        for name in self._guarded:
            if name not in self.changed_data:
                self.cleaned_data[name] = getattr(self.instance, name)
        return self.cleaned_data


class SendForm(forms.Form):
    representatives = forms.ModelMultipleChoiceField(
        queryset=Representative.objects.filter(is_available=True),
        error_messages={
            "required": "Tick at least one representative.",
            "invalid_choice": "One of them is no longer available. Check the list and send again.",
        },
    )


class SentFilter(admin.SimpleListFilter):
    """Where a request that nobody has yet stands."""
    title = "representative"
    parameter_name = "sent"

    def lookups(self, request, model_admin):
        return [
            ("no", "Not sent to anyone"),
            ("waiting", "Waiting for an answer"),
            ("back", "Nobody took it, send again"),
        ]

    def queryset(self, request, queryset):
        if not self.value():
            return queryset
        free = queryset.filter(status=TaskStatus.PENDING, assigned_representative=None)
        waiting = TaskOffer.objects.filter(answer=OfferAnswer.WAITING).values("service_request")
        sent = TaskOffer.objects.values("service_request")
        if self.value() == "waiting":
            return free.filter(pk__in=waiting)
        if self.value() == "back":
            return free.filter(pk__in=sent).exclude(pk__in=waiting)
        return free.exclude(pk__in=sent)


@admin.register(ServiceRequest)
class ServiceRequestAdmin(admin.ModelAdmin):
    form = ServiceRequestForm
    list_display = (
        "id", "service_title", "requested_by", "channel", "status", "sent_to", "assigned_representative", "created_at",
    )
    list_editable = ("status", "assigned_representative")  # any status, from the list or the task's page
    list_filter = ("status", SentFilter, "channel")  # filter to "Dismissed" = instant visibility, satisfies req 2
    # The website's chat messages quote the request number ("#51"), so it can be searched too.
    search_fields = ("=id", "service_title", "requested_by__name", "requested_by__phone", "location", "details")
    autocomplete_fields = ("assigned_representative", "requested_by")
    ordering = ("status", "-created_at")  # dismissed/pending surface near the top by default
    inlines = [TaskOfferInline, TaskDismissalInline]  # full dismissal history per task, satisfies req 3

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("offers__representative")

    def get_changelist_form(self, request, **kwargs):
        return super().get_changelist_form(request, **{"form": ServiceRequestForm, **kwargs})

    @admin.display(description="Sent to")
    def sent_to(self, task):
        answers = [offer.answer for offer in task.offers.all()]
        count = len(answers)
        if OfferAnswer.ACCEPTED in answers:
            return f"{count} sent, 1 accepted"
        if not offers.can_send(task):
            return f"{count} sent" if count else "—"
        link = reverse("admin:tasks_servicerequest_send", args=[task.pk])
        waiting = answers.count(OfferAnswer.WAITING)
        if waiting:
            return format_html('Waiting for {} of {}<br><a href="{}">Send to more</a>', waiting, count, link)
        if count:
            return format_html('Nobody took it<br><a href="{}">Send again</a>', link)
        return format_html('<a href="{}">Send</a>', link)

    def get_urls(self):
        send = path(
            "<int:pk>/send/", self.admin_site.admin_view(self.send_view), name="tasks_servicerequest_send",
        )
        return [send, *super().get_urls()]

    def change_view(self, request, object_id, form_url="", extra_context=None):
        task = self.get_object(request, object_id)
        can_send = task is not None and self.has_change_permission(request, task) and offers.can_send(task)
        return super().change_view(request, object_id, form_url, {**(extra_context or {}), "can_send": can_send})

    def send_view(self, request, pk):
        """Pick the representatives a request goes to. The first to confirm gets it."""
        task = get_object_or_404(ServiceRequest, pk=pk)
        if not self.has_change_permission(request, task):
            raise PermissionDenied
        back = redirect("admin:tasks_servicerequest_change", pk)

        form = SendForm(request.POST if request.method == "POST" else None)
        sent_to = None
        if offers.can_send(task) and form.is_valid():
            sent_to = offers.send(pk, form.cleaned_data["representatives"])
            if sent_to is not None:
                names = ", ".join(rep.name for rep in sent_to) or "nobody new: they all have it already"
                self.message_user(request, f"Sent to {names}.", messages.SUCCESS)
                return back
            task.refresh_from_db()  # someone got it in the meantime
        if not offers.can_send(task):
            self.message_user(request, self._why_not_sendable(task), messages.WARNING)
            return back

        ticked = set(request.POST.getlist("representatives"))
        sent = {offer.representative_id: offer for offer in task.offers.all()}
        rows = []
        for rep in Representative.objects.prefetch_related("skills").order_by("-is_available", "name"):
            offer = sent.get(rep.pk)
            has_it = offer is not None and offer.answer == OfferAnswer.WAITING and task.status == TaskStatus.PENDING
            rows.append({
                "rep": rep,
                "skills": ", ".join(f"{skill.name} ({skill.get_level_display()})" for skill in rep.skills.all()),
                "can_tick": rep.is_available and not has_it,
                "ticked": str(rep.pk) in ticked,
                "result": offer and offer_result(task, offer),
                "reason": offer and offer.answer == OfferAnswer.DECLINED and offer.get_reason_display(),
            })
        return TemplateResponse(request, "admin/tasks/servicerequest/send.html", {
            **self.admin_site.each_context(request),
            "title": "Send to representatives",
            "opts": self.opts,
            "task": task,
            "rows": rows,
            "form": form,
            "restarts": task.status != TaskStatus.PENDING,
        })

    def _why_not_sendable(self, task):
        if task.assigned_representative is not None:
            return (
                f"{task.assigned_representative.name} already has this request. To send it to others, "
                "clear “Assigned representative” and save first."
            )
        return f"This request is {task.get_status_display()}. To send it, set its status to Pending and save first."
