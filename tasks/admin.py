from django import forms
from django.contrib import admin
from django.utils.html import format_html
from .models import HomeBanner, Service, ServiceRequest, TaskDismissal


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


class ServiceRequestListForm(forms.ModelForm):
    """A row of the task list, where status and representative are editable.

    Saving the list submits every row, and Django compares them with the database
    as it is *now*: a representative's change made while the page was open would
    look like an admin edit and be undone. So each row also carries the value it was
    loaded with, and only what the admin really changed is saved."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ServiceRequestAdmin.list_editable:
            self.fields[name].show_hidden_initial = True

    def clean(self):
        super().clean()
        for name in ServiceRequestAdmin.list_editable:
            if name not in self.changed_data:
                self.cleaned_data[name] = getattr(self.instance, name)
        return self.cleaned_data


@admin.register(ServiceRequest)
class ServiceRequestAdmin(admin.ModelAdmin):
    list_display = ("id", "service_title", "requested_by", "channel", "status", "assigned_representative", "created_at")
    list_editable = ("status", "assigned_representative")  # any status, from the list or the task's page
    list_filter = ("status", "channel")  # filter to "Dismissed" = instant visibility, satisfies req 2
    # The website's chat messages quote the request number ("#51"), so it can be searched too.
    search_fields = ("=id", "service_title", "requested_by__name", "requested_by__phone", "location", "details")
    autocomplete_fields = ("assigned_representative", "requested_by")
    ordering = ("status", "-created_at")  # dismissed/pending surface near the top by default
    inlines = [TaskDismissalInline]  # full dismissal history per task, satisfies req 3

    def get_changelist_form(self, request, **kwargs):
        return super().get_changelist_form(request, **{"form": ServiceRequestListForm, **kwargs})
