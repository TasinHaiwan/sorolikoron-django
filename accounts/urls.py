from django.urls import path

from .views import (
    CustomerLoginView, GoogleLoginView, LegacyLoginView, MeView, PasswordResetConfirmView, PasswordResetRequestView,
    RegisterView, RepresentativeApplicationCreateView, RepresentativeLoginView, SignUpCodeRequestView,
)

urlpatterns = [
    path("register/send-code/", SignUpCodeRequestView.as_view(), name="register-send-code"),
    path("register/", RegisterView.as_view(), name="register"),
    path("google/", GoogleLoginView.as_view(), name="google-login"),
    path("customer-login/", CustomerLoginView.as_view(), name="customer-login"),
    path("representative-login/", RepresentativeLoginView.as_view(), name="representative-login"),
    path("login/", LegacyLoginView.as_view(), name="token_obtain_pair"),
    path("me/", MeView.as_view(), name="me"),
    path("password-reset/", PasswordResetRequestView.as_view(), name="password-reset-request"),
    path(
        "password-reset/confirm/",
        PasswordResetConfirmView.as_view(),
        name="password-reset-confirm",
    ),
    path(
        "representative-applications/",
        RepresentativeApplicationCreateView.as_view(),
        name="representative-application",
    ),
]
