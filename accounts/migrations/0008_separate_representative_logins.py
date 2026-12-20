"""Gives every representative a login of their own (accounts/logins.py).

Until now a person could use one login for both sides. Such a login keeps the
customer account, and the representative account moves to a new login with the
same email and, for a start, the same password; after that each has its own. A
representative-only login stays the same login, under its new username, so the
representative app stays signed in. A staff login stays as it is too, so admin
sign-in doesn't change.
"""

from django.db import migrations

REP_PREFIX = "rep@"  # accounts.logins.REP_PREFIX, as it was when this ran


def separate(apps, schema_editor):
    User = apps.get_model("auth", "User")
    Customer = apps.get_model("accounts", "Customer")
    Representative = apps.get_model("accounts", "Representative")
    for rep in Representative.objects.select_related("user"):
        user = rep.user
        if user.username.lower().startswith(REP_PREFIX):
            continue
        username = REP_PREFIX + (user.email or user.username).strip().lower()
        if Customer.objects.filter(user=user).exists() or user.is_staff or user.is_superuser:
            rep.user = User.objects.create(
                username=username, email=user.email, password=user.password, is_active=user.is_active,
                first_name=user.first_name, last_name=user.last_name, date_joined=user.date_joined,
            )
            rep.save(update_fields=["user"])
        else:
            user.username = username
            user.save(update_fields=["username"])


def join_again(apps, schema_editor):
    User = apps.get_model("auth", "User")
    Representative = apps.get_model("accounts", "Representative")
    for rep in Representative.objects.select_related("user").filter(user__username__istartswith=REP_PREFIX):
        own = rep.user
        email = own.username[len(REP_PREFIX):]
        other = User.objects.filter(username__iexact=email).first()
        if other is not None and not Representative.objects.filter(user=other).exists():
            rep.user = other  # its own password is lost: the customer one opens both again
            rep.save(update_fields=["user"])
            own.delete()
        elif other is None:
            own.username = email
            own.save(update_fields=["username"])


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0007_emailverificationcode"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [migrations.RunPython(separate, join_again)]
