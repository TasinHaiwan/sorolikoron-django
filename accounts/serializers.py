from django.contrib.auth.hashers import check_password, make_password
from django.utils import timezone
from django.contrib.auth.models import User
from rest_framework import exceptions, serializers

from .models import (
    Customer, EmailVerificationCode, RepresentativeApplication, RepresentativeApplicationStatus, RepresentativeSkill,
)


class RepresentativeSkillSerializer(serializers.ModelSerializer):
    class Meta:
        model = RepresentativeSkill
        fields = ["id", "name", "level", "note"]
        read_only_fields = fields


SIGNUP_CODE_INVALID = "That code is invalid or has expired."


class ExistingLoginWithoutCustomer(exceptions.APIException):
    """The email already has a login (a representative's, say) but no customer
    account. One email can have one customer and one representative account,
    sharing one password, so the person signs in with that password instead:
    CustomerLoginView then adds the customer account."""

    status_code = 409
    default_detail = "This email already has a Sorolikoron account. Sign in with its password to use it as a customer too."
    default_code = "existing_account"


def _new_account_email(value):
    value = value.strip().lower()
    user = User.objects.filter(username__iexact=value).first()
    if user is not None:
        if hasattr(user, "customer"):
            raise serializers.ValidationError("An account already exists for this email.")
        raise ExistingLoginWithoutCustomer()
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
            username=validated_data["email"],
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


class RepresentativeApplicationSerializer(serializers.Serializer):
    """A customer may apply with the same email: one email can have one customer
    and one representative account, sharing one password, so they must give
    that account's password. Approval then adds the representative account to
    the same login."""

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
        user = User.objects.filter(username__iexact=attrs["email"]).first()
        if user is not None:
            if hasattr(user, "representative"):
                raise serializers.ValidationError({"email": ["An account already exists for this email."]})
            if not user.check_password(attrs["password"]):
                raise serializers.ValidationError(
                    {"password": ["This email already has a Sorolikoron customer account. Enter that account's password."]}
                )
        return attrs

    def create(self, validated_data):
        return RepresentativeApplication.objects.create(
            name=validated_data["name"],
            email=validated_data["email"],
            password_hash=make_password(validated_data["password"]),
        )


class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        return value.strip().lower()


class PasswordResetConfirmSerializer(serializers.Serializer):
    email = serializers.EmailField()
    code = serializers.RegexField(r"^\d{6}$", error_messages={"invalid": "Enter the 6-digit code."})
    new_password = serializers.CharField(min_length=6, write_only=True)

    def validate_email(self, value):
        return value.strip().lower()


class UpdatePhoneSerializer(serializers.Serializer):
    phone = serializers.RegexField(r"^[\d+\-\s]{6,20}$", max_length=20)

    def validate_phone(self, value):
        return value.strip()
