from django.db import models
from accounts.models import Customer, Representative
from django.db.models.signals import pre_save, post_save
from django.dispatch import receiver

class ServiceCategory(models.TextChoices):
    ELECTRICAL = "electrical", "Electrical"
    PLUMBING = "plumbing", "Plumbing"
    CLEANING = "cleaning", "Cleaning"
    OTHER = "other", "Other"

class TaskStatus(models.TextChoices):
    """Listed in the order admin sees them. A request starts at PENDING and moves down.
    ON_HOLD is not a step: admin parks a request there when the customer wants it
    later, and it then starts again from the beginning."""

    ON_HOLD = "on_hold", "On Hold"  # set by admin only
    PENDING = "pending", "Pending"
    CONFIRMED = "confirmed", "Confirmed"
    IN_PROGRESS = "in_progress", "In Progress"
    COMPLETED = "completed", "Completed"
    DISMISSED = "dismissed", "Dismissed"

class RequestChannel(models.TextChoices):
    """The chat app a customer sent the request in from the website."""

    WHATSAPP = "whatsapp", "WhatsApp"
    MESSENGER = "messenger", "Messenger"

class DismissReason(models.TextChoices):
    CUSTOMER_CANCELLED = "customer_cancelled", "Customer Cancelled"
    OUT_OF_AREA = "out_of_area", "Out of Area"
    DUPLICATE = "duplicate", "Duplicate"
    OTHER = "other", "Other"

class Service(models.Model):
    title = models.CharField(max_length=150, unique=True)
    description = models.CharField(
        max_length=200, blank=True,
        help_text="Shown as a one-line subtitle under the title in the app. Keep it short.",
    )
    color_hex = models.CharField(max_length=9, default="#2352CC")
    icon_slug = models.SlugField(
        max_length=50, blank=True,
        help_text=(
            "Filename (without extension) of an SVG in tasks/static/service_icons/, "
            "e.g. 'building-bank' for building-bank.svg. Pick one from "
            "tabler.io/icons — see the README in that folder. Left blank, the app "
            "falls back to a colored initial-letter avatar."
        ),
    )
    order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["order"]

    def __str__(self):
        return self.title

class HomeBanner(models.Model):
    """
    Promotional images shown in the carousel between "Services" and "My
    requests" on the customer app's home screen. Admin-managed only —
    there's no per-image limit; the app renders every active row, in
    `order`.
    """
    image = models.ImageField(upload_to="home_banners/")
    caption = models.CharField(
        max_length=150, blank=True,
        help_text="Optional one-line caption overlaid on the image. Leave blank for none.",
    )
    order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return self.caption or f"Banner #{self.pk}"

class ServiceRequest(models.Model):
    requested_by = models.ForeignKey(
        Customer, on_delete=models.CASCADE, related_name="requests"
    )
    service_title = models.CharField(max_length=255)
    is_custom = models.BooleanField(default=False)
    details = models.TextField(blank=True)
    # Blank when a customer asked in a chat and has no number in their profile.
    contact_number = models.CharField(max_length=20, blank=True)
    preferred_date = models.DateField(null=True, blank=True)
    location = models.CharField(max_length=255, blank=True)
    channel = models.CharField(
        "requested via", max_length=20, choices=RequestChannel.choices, blank=True,
        help_text="The chat app the customer chose on the website. Look there for the details. Blank if the request came another way.",
    )

    status = models.CharField(
        max_length=30, choices=TaskStatus.choices, default=TaskStatus.PENDING
    )
    assigned_representative = models.ForeignKey(
        Representative,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_requests",
    )

    dismiss_reason = models.CharField(max_length=30, choices=DismissReason.choices, blank=True)
    dismiss_note = models.TextField(blank=True)

    confirmed_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When the representative confirmed this task — used to compute response time. Cleared if the confirmation is undone.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"#{self.id} {self.service_title} — {self.requested_by}"

class TaskDismissal(models.Model):
    service_request = models.ForeignKey(ServiceRequest, on_delete=models.CASCADE, related_name="dismissals")
    representative = models.ForeignKey(Representative, on_delete=models.CASCADE, related_name="dismissals")
    reason = models.CharField(max_length=30, choices=DismissReason.choices)
    note = models.TextField(blank=True)
    dismissed_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.representative} dismissed #{self.service_request_id}"

@receiver(pre_save, sender=ServiceRequest)
def reset_status_on_reassignment(sender, instance, **kwargs):
    instance._notify_new_assignment = False
    if not instance.pk:
        return
    try:
        previous = ServiceRequest.objects.get(pk=instance.pk)
    except ServiceRequest.DoesNotExist:
        return
    # Whenever admin assigns/replaces to a *new* rep, treat it as a fresh assignment,
    # unless admin also picked a status in the same save: then that choice stands.
    if (instance.assigned_representative_id != previous.assigned_representative_id
            and instance.assigned_representative_id is not None):
        if instance.status == previous.status:
            instance.status = TaskStatus.PENDING
        instance._notify_new_assignment = True


@receiver(post_save, sender=ServiceRequest)
def notify_on_new_assignment(sender, instance, created, **kwargs):
    # Covers both a reassignment flagged by the pre_save signal above, and
    # the rare case of a brand-new row saved with a rep already set (e.g.
    # via the admin "Add" form), which that signal's `if not instance.pk`
    # guard would otherwise miss.
    should_notify = getattr(instance, "_notify_new_assignment", False) or (
        created and instance.assigned_representative_id
    )
    instance._notify_new_assignment = False  # never re-fire on a later save()
    if should_notify:
        from tasks.notifications import notify_task_assigned
        notify_task_assigned(instance)
