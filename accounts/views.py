import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.models import User
from django.core.mail import send_mail
from django.utils import timezone
from rest_framework import status
from rest_framework.generics import CreateAPIView
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken

from . import logins
from .google_auth import verify_google_id_token
from .models import Customer, EmailVerificationCode, PasswordResetCode
from .serializers import (
    CustomerLoginSerializer, LegacyLoginSerializer, PasswordResetConfirmSerializer, PasswordResetRequestSerializer, RegisterSerializer,
    RepresentativeApplicationSerializer, RepresentativeSkillSerializer, SignUpCodeRequestSerializer,
    UpdatePhoneSerializer,
)

logger = logging.getLogger(__name__)

PASSWORD_RESET_CODE_TTL = timedelta(minutes=15)
SIGNUP_CODE_TTL = timedelta(minutes=15)

# Generic responses that don't reveal whether an email/code is valid.
_RESET_REQUESTED_RESPONSE = Response(
    {"detail": "If an account exists for this email, a reset code has been sent."},
    status=status.HTTP_200_OK,
)
_RESET_INVALID_RESPONSE = Response(
    {"detail": "That code is invalid or has expired."}, status=status.HTTP_400_BAD_REQUEST,
)


def _email_from_request(request):
    email = request.data.get("email")
    return email.strip().lower() if isinstance(email, str) else ""


class PasswordResetRequestThrottle(SimpleRateThrottle):
    """Keyed on the requested email (falling back to IP) so one address
    can't be hammered with reset emails regardless of source IP, while a
    single IP can't fan out requests across many addresses either."""

    scope = "password_reset_request"

    def get_cache_key(self, request, view):
        ident = _email_from_request(request) or self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class PasswordResetConfirmThrottle(SimpleRateThrottle):
    scope = "password_reset_confirm"

    def get_cache_key(self, request, view):
        ident = _email_from_request(request) or self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class SignUpCodeRequestThrottle(SimpleRateThrottle):
    """Keyed like the password-reset throttle: one address can't be flooded
    with codes, and one IP can't spray many addresses."""

    scope = "signup_code_request"

    def get_cache_key(self, request, view):
        ident = _email_from_request(request) or self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class RegisterThrottle(SimpleRateThrottle):
    """Limits guesses at the sign-up code (on top of its 5-attempt cap)."""

    scope = "register"

    def get_cache_key(self, request, view):
        ident = _email_from_request(request) or self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class CustomerLoginThrottle(SimpleRateThrottle):
    """Limits password guesses per email."""

    scope = "customer_login"

    def get_cache_key(self, request, view):
        ident = _email_from_request(request) or self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class RepresentativeLoginThrottle(CustomerLoginThrottle):
    scope = "representative_login"


class LegacyLoginThrottle(SimpleRateThrottle):
    scope = "login"

    def get_cache_key(self, request, view):
        username = request.data.get("username")
        ident = username.strip().lower() if isinstance(username, str) else self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


def _tokens_for(user):
    refresh = RefreshToken.for_user(user)
    profile = getattr(user, "customer", None) or getattr(user, "representative", None)
    return {
        "access": str(refresh.access_token),
        "refresh": str(refresh),
        "user": {
            "id": user.id,
            "email": user.email,
            "name": profile.name if profile else "",
        },
    }


_WRONG_LOGIN = {"detail": "No active account found with the given credentials"}  # SimpleJWT's wording


def _sign_in(request, email, password, role):
    """The login for this email and role, if the password is right."""
    return authenticate(request, username=logins.username_for(email, role), password=password)


class SignUpCodeRequestView(APIView):
    """Step 1 of creating an account with email and password: emails a
    6-digit code proving the address belongs to the person signing up.
    Step 2 is RegisterView, which only creates the account with that code.
    (Google sign-in doesn't need this: Google has already checked the email.)"""

    permission_classes = [AllowAny]
    throttle_classes = [SignUpCodeRequestThrottle]

    def post(self, request):
        serializer = SignUpCodeRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"]

        code = f"{secrets.randbelow(1_000_000):06d}"
        # A fresh request supersedes any still-pending code for this email.
        EmailVerificationCode.objects.filter(email=email, consumed_at__isnull=True).delete()
        EmailVerificationCode.objects.create(
            email=email, code_hash=make_password(code), expires_at=timezone.now() + SIGNUP_CODE_TTL,
        )
        try:
            send_mail(
                subject="Your Sorolikoron verification code",
                message=(
                    f"Your verification code is {code}.\n\n"
                    "Enter it to finish creating your Sorolikoron account. It expires in 15 minutes.\n"
                    "If you didn't try to sign up, you can ignore this email."
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[email],
            )
        except Exception:
            logger.exception("Failed to send sign-up verification email")
            return Response(
                {"detail": "We couldn't send the email. Please try again."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response({"detail": "We've sent a 6-digit code to your email."}, status=status.HTTP_200_OK)


class RegisterView(CreateAPIView):
    serializer_class = RegisterSerializer
    permission_classes = [AllowAny]
    throttle_classes = [RegisterThrottle]

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        return Response(_tokens_for(user), status=status.HTTP_201_CREATED)


class CustomerLoginView(APIView):
    """Email + password sign-in to a customer account (the website and the
    customer app). A representative account with the same email is a separate
    login and can't be used here: see accounts/logins.py."""

    permission_classes = [AllowAny]
    throttle_classes = [CustomerLoginThrottle]

    def post(self, request):
        serializer = CustomerLoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        user = _sign_in(request, data["email"], data["password"], logins.CUSTOMER)
        if user is None:
            return Response(_WRONG_LOGIN, status=status.HTTP_401_UNAUTHORIZED)
        if not hasattr(user, "customer"):
            # An older login with this email as its username, such as a staff one.
            Customer.objects.create(user=user)
        return Response(_tokens_for(user), status=status.HTTP_200_OK)


class RepresentativeLoginView(APIView):
    """Email + password sign-in to a representative account (the representative app)."""

    permission_classes = [AllowAny]
    throttle_classes = [RepresentativeLoginThrottle]

    def post(self, request):
        serializer = CustomerLoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        user = _sign_in(request, data["email"], data["password"], logins.REPRESENTATIVE)
        if user is None or not hasattr(user, "representative"):
            return Response(_WRONG_LOGIN, status=status.HTTP_401_UNAUTHORIZED)
        return Response(_tokens_for(user), status=status.HTTP_200_OK)


class LegacyLoginView(APIView):
    """`/api/auth/login/`, which both apps used before the logins were separated:
    `username` (the email) + `password`, answering `{access, refresh}`. It can't tell
    which app is asking, so it signs in to whichever account the password opens,
    the customer one first. Kept so that app versions people already have go on
    working; current apps use customer-login and representative-login."""

    permission_classes = [AllowAny]
    throttle_classes = [LegacyLoginThrottle]

    def post(self, request):
        serializer = LegacyLoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        username, password = serializer.validated_data["username"], serializer.validated_data["password"]
        user = authenticate(request, username=username, password=password)
        if user is None:
            user = _sign_in(request, username, password, logins.REPRESENTATIVE)
            if user is not None and not hasattr(user, "representative"):
                user = None  # left behind by a deleted representative
        if user is None:
            return Response(_WRONG_LOGIN, status=status.HTTP_401_UNAUTHORIZED)
        refresh = RefreshToken.for_user(user)
        return Response({"access": str(refresh.access_token), "refresh": str(refresh)}, status=status.HTTP_200_OK)


class GoogleLoginView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        id_token = request.data.get("id_token")
        if not id_token:
            return Response({"id_token": ["This field is required."]}, status=status.HTTP_400_BAD_REQUEST)

        try:
            idinfo = verify_google_id_token(id_token)
        except ValueError:
            return Response({"detail": "Invalid Google token."}, status=status.HTTP_401_UNAUTHORIZED)

        email = idinfo.get("email")
        if not email:
            return Response({"detail": "Google account has no email."}, status=status.HTTP_400_BAD_REQUEST)
        name = idinfo.get("name", "")

        user = logins.user_for(email, logins.CUSTOMER)
        if user is None:
            user = User(username=logins.username_for(email, logins.CUSTOMER), email=email)
            user.set_unusable_password()
            user.save()
        if not hasattr(user, "customer"):
            Customer.objects.create(user=user, name=name)

        return Response(_tokens_for(user), status=status.HTTP_200_OK)


def _profile_for(request):
    """The signed-in account's profile. Each login has one (accounts/logins.py).
    `?as=` from older clients is ignored."""
    return getattr(request.user, "representative", None) or getattr(request.user, "customer", None)


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        profile = _profile_for(request)
        is_rep = profile is not None and profile == getattr(request.user, "representative", None)
        skills = RepresentativeSkillSerializer(profile.skills.all(), many=True).data if hasattr(profile, "skills") else []
        return Response({
            "id": request.user.id,
            "email": request.user.email,
            "name": profile.name if profile else "",
            "phone": profile.phone if profile else "",
            "role": "representative" if is_rep else "customer",
            "is_available": getattr(profile, "is_available", None),
            "coverage_area": getattr(profile, "coverage_area", None),
            "skills": skills,
        })


    def patch(self, request):
        profile = _profile_for(request)
        if profile is None:
            return Response({"detail": "No profile for this user."}, status=status.HTTP_404_NOT_FOUND)
        serializer = UpdatePhoneSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        profile.phone = serializer.validated_data["phone"]
        profile.save(update_fields=["phone"])
        return self.get(request)


def _reset_account(email, role):
    """Whose password a reset is for. Current clients say which side they are
    (`role`); older ones don't, and then it is the customer account if there is
    one."""
    if role:
        return logins.user_for(email, role)
    return logins.user_for(email, logins.CUSTOMER) or logins.user_for(email, logins.REPRESENTATIVE)


class PasswordResetRequestView(APIView):
    """Starts a password reset: emails a 6-digit code if the address has
    an account. Always responds the same way either way, so the response
    never reveals whether the email exists."""

    permission_classes = [AllowAny]
    throttle_classes = [PasswordResetRequestThrottle]

    def post(self, request):
        serializer = PasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"]

        user = _reset_account(email, serializer.validated_data.get("role"))
        if user is not None:
            code = f"{secrets.randbelow(1_000_000):06d}"
            # A fresh request supersedes any still-pending code for this user.
            PasswordResetCode.objects.filter(user=user, consumed_at__isnull=True).delete()
            PasswordResetCode.objects.create(
                user=user,
                code_hash=make_password(code),
                expires_at=timezone.now() + PASSWORD_RESET_CODE_TTL,
            )
            try:
                which = "representative" if hasattr(user, "representative") else "customer"
                send_mail(
                    subject=f"Your Sorolikoron {which} password reset code",
                    message=(
                        f"Your password reset code for your Sorolikoron {which} account is {code}.\n\n"
                        "It expires in 15 minutes. If you didn't request this, you can ignore this email."
                    ),
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[user.email],
                )
            except Exception:
                # Swallowed on purpose: failing only for registered emails
                # would reveal which emails have accounts.
                logger.exception("Failed to send password reset email to user %s", user.pk)

        return _RESET_REQUESTED_RESPONSE


class PasswordResetConfirmView(APIView):
    """Verifies the emailed code and sets the new password. Also never
    reveals whether the email exists — an unknown email and a wrong/expired
    code both get the same generic error."""

    permission_classes = [AllowAny]
    throttle_classes = [PasswordResetConfirmThrottle]

    def post(self, request):
        serializer = PasswordResetConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"]
        code = serializer.validated_data["code"]
        new_password = serializer.validated_data["new_password"]

        role = serializer.validated_data.get("role")
        accounts = [logins.user_for(email, r) for r in ([role] if role else logins.ROLES)]
        reset_code = PasswordResetCode.objects.filter(
            user__in=[user for user in accounts if user is not None], consumed_at__isnull=True,
        ).select_related("user").first()  # newest first
        if reset_code is None or not reset_code.is_usable:
            return _RESET_INVALID_RESPONSE

        if not check_password(code, reset_code.code_hash):
            reset_code.attempts += 1
            reset_code.save(update_fields=["attempts"])
            return _RESET_INVALID_RESPONSE

        user = reset_code.user
        user.set_password(new_password)
        user.save(update_fields=["password"])
        reset_code.consumed_at = timezone.now()
        reset_code.save(update_fields=["consumed_at"])

        return Response({"detail": "Password updated successfully."}, status=status.HTTP_200_OK)


class RepresentativeApplicationCreateView(CreateAPIView):
    serializer_class = RepresentativeApplicationSerializer
    permission_classes = [AllowAny]

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        application = serializer.save()
        return Response(
            {"id": application.id, "status": application.status},
            status=status.HTTP_201_CREATED,
        )
