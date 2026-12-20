"""Customer and representative logins are separate (decided 2026-12-20).

One email can have a customer account and a representative account, but they are
two logins with their own passwords: two `User` rows, each with one profile. The
customer's username is the email itself; the representative's is the email behind
REP_PREFIX. An email has exactly one "@", so the two can never clash, and a
representative can't sign in on the customer side or the other way round.
"""

from django.contrib.auth.models import User

REP_PREFIX = "rep@"

CUSTOMER = "customer"
REPRESENTATIVE = "representative"
ROLES = (CUSTOMER, REPRESENTATIVE)


def normalize(email):
    return email.strip().lower()


def username_for(email, role):
    email = normalize(email)
    return REP_PREFIX + email if role == REPRESENTATIVE else email


def user_for(email, role):
    """The login an email has for this role, if any."""
    return User.objects.filter(username__iexact=username_for(email, role)).first()


def representative_for(email):
    """The email's representative login, if it still has its representative profile.
    Deleting a representative in admin leaves its login behind, which doesn't count."""
    user = user_for(email, REPRESENTATIVE)
    return user if user is not None and hasattr(user, "representative") else None


def email_of(user):
    """A representative's username without its prefix: the email they sign in with."""
    name = user.username
    return name[len(REP_PREFIX):] if name.lower().startswith(REP_PREFIX) else name
