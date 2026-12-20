from django.contrib.auth.hashers import check_password, make_password
from django.utils import timezone
from django.contrib.auth.models import User
from rest_framework import serializers

from . import logins
from .models import (
    Customer, EmailVerificationCode, RepresentativeApplication, RepresentativeApplicationStatus, RepresentativeSkill,
)


class RepresentativeSkillSerializer(serializers.ModelSerializer):
    class Meta:
        model = RepresentativeSkill
        fields = ["id", "name", "level", "note"]
        read_only_fields = fields


SIGNUP_CODE_INVALID = "That code is invalid or has expired."


def _new_account_email(value):
    value = logins.normalize(value)
    if logins.user_for(value, logins.CUSTOMER) is not None:
        raise serializers.ValidationError("An account already exists for this email.")
    return value


class SignUpCodeRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        return _new_account_email(value)


class RegisterSerializer(serializers.Serializer):
    """Step 2 of email sign-up: the account is only created with the code
    that SignUpCodeRequestView emailed to this address."""

    name = serializers.CharField(max_length=150)
    email = serializers.EmailField()
    password = serializers.CharField(min_length=6, write_only=True)
    code = serializers.RegexField(r"^\d{6}$", write_only=True, error_messages={"invalid": "Enter the 6-digit code."})

    def validate_email(self, value):
        return _new_account_email(value)

    def validate(self, attrs):
        pending = EmailVerificationCode.objects.filter(email=attrs["email"], consumed_at__isnull=True).first()
        if pending is None or not pending.is_usable:
            raise serializers.ValidationError({"code": [SIGNUP_CODE_INVALID]})
        if not check_password(attrs["code"], pending.code_hash):
            pending.attempts += 1
            pending.save(update_fields=["attempts"])
            raise serializers.ValidationError({"code": [SIGNUP_CODE_INVALID]})
        attrs["verification"] = pending
        return attrs

    def create(self, validated_data):
        user = User.objects.create_user(
            username=logins.username_for(validated_data["email"], logins.CUSTOMER),
            email=validated_data["email"],
            password=validated_data["password"],
        )
        Customer.objects.create(user=user, name=validated_data["name"])
        verification = validated_data["verification"]
        verification.consumed_at = timezone.now()
        verification.save(update_fields=["consumed_at"])
        return user


class CustomerLoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)

    def validate_email(self, value):
        return value.strip().lower()


class LegacyLoginSerializer(serializers.Serializer):
    username = serializers.CharField()
    password = serializers.CharField(write_only=True)

    def validate_username(self, value):
        return value.strip()


class RepresentativeApplicationSerializer(serializers.Serializer):
    """Asks for a representative account. A customer may apply with the same email:
    the representative account is a separate login, with the password given here."""

    name = serializers.CharField(max_length=150)
    email = serializers.EmailField()
    password = serializers.CharField(min_length=6, write_only=True)

    def validate_email(self, value):
        value = value.strip().lower()
        if RepresentativeApplication.objects.filter(
            email__iexact=value, status=RepresentativeApplicationStatus.PENDING
        ).exists():
            raise serializers.ValidationError("A request for this email is already pending review.")
        return value

    def validate(self, attrs):
        if logins.user_for(attrs["email"], logins.REPRESENTATIVE) is not None:
            raise serializers.ValidationError({"email": ["A representative account already exists for this email."]})
        return attrs

    def create(self, validated_data):
        return RepresentativeApplication.objects.create(
            name=validated_data["name"],
            email=validated_data["email"],
            password_hash=make_password(validated_data["password"]),
        )


class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()
    # Which account: the website and apps say; older app versions don't.
    role = serializers.ChoiceField(choices=logins.ROLES, required=False)

    def validate_email(self, value):
        return value.strip().lower()


class PasswordResetConfirmSerializer(serializers.Serializer):
    email = serializers.EmailField()
    role = serializers.ChoiceField(choices=logins.ROLES, required=False)
    code = serializers.RegexField(r"^\d{6}$", error_messages={"invalid": "Enter the 6-digit code."})
    new_password = serializers.CharField(min_length=6, write_only=True)

    def validate_email(self, value):
        return value.strip().lower()


class UpdatePhoneSerializer(serializers.Serializer):
    phone = serializers.RegexField(r"^[\d+\-\s]{6,20}$", max_length=20)

    def validate_phone(self, value):
        return value.strip()
