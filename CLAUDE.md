# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Django 6.1 + Django REST Framework backend for the Shorolikoron platform. Serves two independent Flutter clients over one JWT-authenticated REST API — there is no server-rendered frontend beyond the Django admin.

Related sibling repos (`../shorolikoron-flutter/`, not in this working tree):
- `shorolikoron` — the customer-facing app: browse the service catalog, submit service requests, track them. Its own `CLAUDE.md` documents the client side of the same API described here.
- `shorolikoron-representative` — the representative-facing app: view assigned tasks, confirm/dismiss them, manage availability, view profile (skills/coverage). Auth, task list, availability, and profile are all wired to this backend's JWT API — see that repo's `CLAUDE.md`.

## Commands

```bash
python manage.py runserver 127.0.0.1:8000   # dev server (ALLOWED_HOSTS assumes this + the Android emulator alias)
python manage.py makemigrations             # after model changes
python manage.py migrate
python manage.py seed_services              # upserts the Service catalog by title — safe to re-run
python manage.py createsuperuser            # for /admin/ access
```

Virtualenv lives at `venv/` in the repo root — activate it before running any of the above.

## Architecture

**Three real apps, one empty scaffold:**
- **`accounts`** — identity. Wraps Django's built-in `auth.User` with two optional one-to-one profiles: `Customer` and `Representative` (`accounts/models.py`). There is no explicit role field — "what a user is" is purely determined by *which profile row exists* (`hasattr(request.user, "customer")` / `"representative")`). **Customer and representative logins are separate** (decided 2026-12-20, replacing the shared login of 2026-12-11): one email can have a customer account and a representative account, but they are two `User` rows with their own passwords, each with one profile. A customer's `username` is the email; a representative's is the email behind `rep@` (`accounts/logins.py`, which also finds an email's login for a role). Migration `accounts/0008` split the logins that had both profiles.  `Representative` also carries `is_available`/`availability_updated_at` and a free-text `coverage_area` (admin-editable, e.g. "Dhaka campus routes"), plus a related `RepresentativeSkill` set (`name`, `level` — a `SkillLevel` TextChoices of beginner/intermediate/advanced — and an optional `note`), all admin-assigned via a `RepresentativeSkillInline` on `RepresentativeAdmin`; there is no representative-facing write path for skills or coverage, by design. Representative onboarding is request-based: `RepresentativeApplication` (name/email/password_hash/status) is submitted by the app, and only an admin action (`approve_applications`/`reject_applications` on `RepresentativeApplicationAdmin`) provisions the actual `User`+`Representative` row, a new login even when the email has a customer account — there is no representative self-registration endpoint. Password reset takes `role` (`customer`/`representative`) to say whose password; without it (older apps) it is the customer account's if the email has one.
- **`tasks`** — the domain: `Service` (the catalog customers browse) and `ServiceRequest` (what a customer submits against a service, or a custom request), `TaskOffer` (one per representative a request was sent to, with their answer), and `TaskDismissal` (an audit row created every time a representative gives back a request that was theirs). `tasks/permissions.py` has `IsCustomer`/`IsRepresentative`, which just check for the corresponding profile.
- **`feedback`** — `Feedback` (`user` FK, `SET_NULL` so it survives account deletion; `category` suggestion/problem/praise/other; `message` ≤ 2000 chars; `source` website/customer_app/representative_app; `is_read`). Sent from "Write a Feedback" via `POST /api/feedback/` by any signed-in user, throttled to 10/hour per user (`feedback` scope). Staff read it in the admin (read-only except `is_read`, with mark read/unread actions; no add). There is no reply path.
- **`core`** — an empty `startapp` scaffold, never given models/views/urls. Not wired into `config/urls.py`. Dead weight; safe to remove if you notice it's still empty.

**Auth is JWT (`djangorestframework-simplejwt`) — not Firebase, not session auth**, despite the project's name/history (see `git log`; it started as a Firebase-authenticated app on `main`/the initial commit and was fully converted on the `jwt-authentication` branch, now merged into `dev`). `REST_FRAMEWORK["DEFAULT_PERMISSION_CLASSES"]` is `IsAuthenticated` globally — every view needs `AllowAny` explicitly if it should be open. Three ways to get a token pair:
- Email sign-up takes two calls. `POST /api/auth/register/send-code/` (`SignUpCodeRequestView`) emails a 6-digit code, stored hashed in `EmailVerificationCode` (15 minutes, 5 tries, a new request replaces the old one). It refuses (400) an email that already has a customer account; a representative's email signs up like any other. `POST /api/auth/register/` (`accounts.views.RegisterView`, `AllowAny`) then takes name/email/password **plus that `code`**, and only then creates a `User` + **`Customer`** profile. This stops anyone signing up with someone else's email. Clients must send the code first: the mobile app's email sign-up needs this step too. There is no equivalent self-service path for representatives — see `RepresentativeApplication` above; a rep only gets a `User` once an admin approves their application.
- `POST /api/auth/google/` (`GoogleLoginView`, `AllowAny`) — verifies a Google ID token against `GOOGLE_OAUTH_CLIENT_ID` (`accounts/google_auth.py`), finds or creates the email's customer login and — like register — always provisions a **Customer** profile.
- `POST /api/auth/customer-login/` (`CustomerLoginView`, `AllowAny`, throttled 10/min per email) — `email`/`password` sign-in to a customer account (the website and the customer app).
- `POST /api/auth/representative-login/` (`RepresentativeLoginView`, same throttle) — the same, to a representative account (the representative app).
- `POST /api/auth/login/` (`LegacyLoginView`, throttled 10/min per username) — `username` (the email) + `password`, answering `{access, refresh}` like SimpleJWT's stock view did. Both apps used it before the split, so it stays for app versions people already have: it opens whichever account the password opens, the customer one first. A representative's login is created by admin approval of their application (or, for one-off testing, by hand: username `rep@<email>`).
- `POST /api/auth/refresh/` — stock `TokenRefreshView`.
- `GET /api/auth/me/` (`MeView`, `IsAuthenticated`) — describes the signed-in login's one profile (`?as=`, which older clients send, is ignored; `PATCH` changes its phone). Returns a unified shape: `{id, email, name, phone, role, is_available, coverage_area, skills}` — `is_available`/`coverage_area` are `null` and `skills` is `[]` for a customer. `role` is `"representative"` or `"customer"`: whichever profile was described.

**Full route table** (`config/urls.py` + `tasks/urls.py` + `accounts/urls.py`):

| Method | Path | View | Auth |
|---|---|---|---|
| POST | `/api/auth/register/send-code/` | `SignUpCodeRequestView` | `AllowAny` (throttled 3/min per email) |
| POST | `/api/auth/register/` | `RegisterView` | `AllowAny` (needs the emailed `code`; throttled 10/min) |
| POST | `/api/auth/google/` | `GoogleLoginView` | `AllowAny` |
| POST | `/api/auth/customer-login/` | `CustomerLoginView` | `AllowAny` (throttled 10/min per email) |
| POST | `/api/auth/representative-login/` | `RepresentativeLoginView` | `AllowAny` (throttled 10/min per email) |
| GET | `/api/auth/me/` | `MeView` | `IsAuthenticated` |
| POST | `/api/auth/login/` | `LegacyLoginView` (older app versions) | `AllowAny` (throttled 10/min per username) |
| POST | `/api/auth/refresh/` | `TokenRefreshView` | `AllowAny` |
| POST | `/api/auth/representative-applications/` | `RepresentativeApplicationCreateView` | `AllowAny` |
| GET | `/api/services/` | `ServiceListView` | `AllowAny` (public catalogue — the website shows it to visitors) |
| GET, POST | `/api/service-requests/` | `ServiceRequestListCreateView` | `IsAuthenticated, IsCustomer` |
| GET | `/api/rep/tasks/` | `RepAssignedTasksView` | `IsAuthenticated, IsRepresentative` |
| POST | `/api/rep/tasks/<id>/confirm/` | `RepConfirmTaskView` | `IsAuthenticated, IsRepresentative` |
| POST | `/api/rep/tasks/<id>/undo-confirm/` | `RepUndoConfirmTaskView` | `IsAuthenticated, IsRepresentative` |
| POST | `/api/rep/tasks/<id>/dismiss/` | `RepDismissTaskView` | `IsAuthenticated, IsRepresentative` |
| POST | `/api/rep/availability/` | `RepAvailabilityView` | `IsAuthenticated, IsRepresentative` |
| POST | `/api/feedback/` | `FeedbackCreateView` | `IsAuthenticated` (any profile) |

`GET /api/service-requests/` returns only the authenticated customer's own requests (`requested_by=request.user.customer`, newest first) — there is no way for a customer to see anyone else's. The website POSTs here when a signed-in customer picks WhatsApp or Messenger, sending only `service_title`, `is_custom` and `channel` (`whatsapp`/`messenger`, "Requested via" in the admin): the details are typed in the chat, `contact_number` is filled from the profile and may stay blank, and the same pick within 5 minutes updates that request instead of adding one (`REPEAT_WINDOW`). Without a `channel` (the mobile app's form) `contact_number` is still required. The representative app shows only what is in the request, so admin copies the details over from the chat before sending or assigning it. `Service` also carries a short admin-editable `description` (blank by default) rendered as a one-line subtitle in the customer app; most of the 40+ seeded services don't have one set yet.

**Task lifecycle:** a `ServiceRequest` starts `pending`. **Only admin decides who can get a task**, in one of two ways. *Sending it* (decided 2026-12-16) is the usual one: the "Send to representatives" page (`ServiceRequestAdmin.send_view`) gives each ticked, available rep a `TaskOffer`, the task stays `pending` with nobody assigned, and the first rep to `confirm` gets it — see `tasks/offers.py`, which locks the task so two can't both win. *Assigning it* directly (`assigned_representative`, editable in the list and on the task's page) still works, and ends any offers. A `pre_save` signal (`tasks/models.py`) resets status back to `PENDING` whenever admin reassigns an existing request to a *different* rep, unless the same save also changes the status (admin's pick stands). **Admin can set any status**, from the list or the task's page; `ON_HOLD` is only ever set (and lifted) there, for a customer who wants the service later. It is listed first because it is not a step: the request starts again from `PENDING`. On hold, it counts as ongoing for the customer, stays in the rep's task list, and blocks every rep action. The website shows customers a sentence per status ("We've received your request.", …) that must stay literally true, so check `sorolikoron-web/lib/strings.ts` when a status changes meaning. `ServiceRequestForm` keeps a stale admin page (the list or a task's own) from undoing a rep's change. A rep can then `confirm` (→ `CONFIRMED`, undoable via `undo-confirm`) or `dismiss` (a directly assigned task → `DISMISSED`, requires a `reason` from the `DismissReason` choices + optional free-text `note`, writes a `TaskDismissal` row, and clears `assigned_representative` so admin can reassign it). For a sent task: declining only removes that rep and isn't a `TaskDismissal` (those lower the completion rate); undoing a confirmation opens it to the others again; dismissing after confirming returns it to admin as `PENDING`, not `DISMISSED`, so the customer isn't told it's over. Any admin change of rep, or of an unassigned task's status, closes its offers until admin sends it again. `RepTaskSerializer.is_offer` marks a task nobody has yet, and `contact_number` is empty in it: reps get the customer's number only once the task is theirs.

**Error handling convention:** DRF's default validation-error shapes are used as-is rather than a custom envelope — `{"field": ["message"]}` for serializer validation, `{"detail": "message"}` for permission/auth failures. Both client apps' repositories are written to handle both shapes (see their own `CLAUDE.md`s). Follow this for new endpoints rather than inventing a new error shape.

## Known rough edges (real, not hypothetical — check before assuming otherwise)

- **DB password is a hardcoded literal in `config/settings.py`** (`REPLACE_WITH_YOUR_PASSWORD`), not read from `.env`, even though `django-environ` is set up and used for `DEBUG`, `SECRET_KEY`, `ALLOWED_HOSTS`, CORS/CSRF origins and the email settings. If you rotate the local Postgres password, you're editing a tracked file — worth moving to `env()` properly at some point.
- **`SIMPLE_JWT["BLACKLIST_AFTER_ROTATION"] = True` but `rest_framework_simplejwt.token_blacklist` is not in `INSTALLED_APPS`/migrated** — this setting is likely a silent no-op (or will error) as configured.
- **There is deliberately no representative self-registration endpoint.** `RegisterView`/`GoogleLoginView`/`CustomerLoginView` can only ever produce a `Customer` — a representative's `User`+`Representative` row is only ever created by an admin approving a `RepresentativeApplication`. Don't bolt rep account creation onto `RegisterSerializer`, which is customer-specific by design.
- `accounts/authentication.py` is an empty, unreferenced file — leftover from the pre-JWT Firebase auth backend. Dead.
- `tasks.models.ServiceCategory` (a `TextChoices`) is defined but no field references it anymore (removed by migration `0002_rename_description_servicerequest_details_and_more`, which replaced fixed categories with free-text `service_title`). Dead.
- `rest_framework.authtoken` is installed but unused — JWT is the only active `DEFAULT_AUTHENTICATION_CLASSES` entry.
- `ServiceRequestCreateSerializer` is reused as the rep task-list serializer even though it omits fields a rep UI would plausibly want (`assigned_representative`, `dismiss_reason`, `dismiss_note`, `updated_at`) — a source comment already flags this (`# or a dedicated RepTaskSerializer`).
- `core` app is empty and unwired — see above.
- Tests exist in `accounts`, `tasks` and `notifications` (`python manage.py test`; the DB user needs `CREATEDB` to create the test database). There's still no CI/lint config and no README in the repo.

### Password reset — deferred past v1 (accepted for launch)

- **A password reset doesn't sign out existing sessions.** `PasswordResetConfirmView` sets the new password but leaves outstanding refresh tokens valid, so whoever was already logged in (e.g. an attacker on a stolen account) stays in until the token expires (`REFRESH_TOKEN_LIFETIME`, 7 days). Fixing it needs the `token_blacklist` app installed (see the `BLACKLIST_AFTER_ROTATION` entry above) or a per-user token-version check.
- **Reset throttles live in per-process memory.** `PasswordResetRequestThrottle`/`PasswordResetConfirmThrottle` use the default cache (no `CACHES` configured → `LocMemCache`), so counters reset on restart and aren't shared between server processes — the 3/min and 10/min limits are weaker under a multi-worker deployment. Configure a shared cache (database or Redis) to make them hold.
- **Brand name mismatch in the reset email.** The subject and body say "Shorolikoron", while the customer app and the domain use "Sorolikoron". Cosmetic; pick one spelling.

## Git branches

`main` is behind `dev` (stale). `dev` is the active mainline — `jwt-authentication` (the Firebase→JWT rewrite) and the services-in-Postgres work have both been merged into it. Branch off `dev` for new work; don't push directly to it.
