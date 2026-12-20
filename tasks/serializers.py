from django.templatetags.static import static
from rest_framework import serializers
from .models import HomeBanner, Service, ServiceRequest


class ServiceSerializer(serializers.ModelSerializer):
    icon_url = serializers.SerializerMethodField()

    class Meta:
        model = Service
        fields = ["id", "title", "description", "color_hex", "icon_url", "order"]

    def get_icon_url(self, obj):
        if not obj.icon_slug:
            return None
        path = static(f"service_icons/{obj.icon_slug}.svg")
        request = self.context.get("request")
        return request.build_absolute_uri(path) if request else path


class HomeBannerSerializer(serializers.ModelSerializer):
    image_url = serializers.SerializerMethodField()

    class Meta:
        model = HomeBanner
        fields = ["id", "image_url", "caption", "order"]

    def get_image_url(self, obj):
        if not obj.image:
            return None
        request = self.context.get("request")
        return request.build_absolute_uri(obj.image.url) if request else obj.image.url


class ServiceRequestCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = ServiceRequest
        fields = [
            "id",
            "service_title",
            "is_custom",
            "details",
            "contact_number",
            "preferred_date",
            "location",
            "channel",
            "status",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "status", "created_at", "updated_at"]

    def validate(self, attrs):
        # Without a chat to answer in, a phone number is the only way to reach them.
        if not attrs.get("channel") and not attrs.get("contact_number"):
            raise serializers.ValidationError({"contact_number": ["This field is required."]})
        return attrs


class RepTaskSerializer(serializers.ModelSerializer):
    """A request as its representative sees it, or as one it was sent to does
    (`is_offer`): they get the customer's number only once it's theirs."""

    customer_name = serializers.CharField(source="requested_by.name", read_only=True)
    contact_number = serializers.SerializerMethodField()
    is_offer = serializers.SerializerMethodField()

    class Meta:
        model = ServiceRequest
        fields = [
            "id",
            "service_title",
            "is_custom",
            "details",
            "contact_number",
            "preferred_date",
            "location",
            "status",
            "is_offer",
            "dismiss_reason",
            "dismiss_note",
            "customer_name",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_is_offer(self, obj):
        return obj.assigned_representative_id is None

    def get_contact_number(self, obj):
        return "" if self.get_is_offer(obj) else obj.contact_number
