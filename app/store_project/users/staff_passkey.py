"""Passkey-only access for staff and superusers.

Incident 2026-12-16: the Django admin's own password form bypassed allauth's
rate limiting and was used to take over the superuser. Now any ``is_staff`` /
``is_superuser`` user may only use staff surfaces (everything under
``/backside/`` plus the superuser-gated Meso dashboards) when the *current
session* was authenticated with a WebAuthn credential: either a passwordless
passkey login or a password followed by WebAuthn as the second factor.

allauth records every authentication step in the session
(``allauth.account.internal.flows.login.record_authentication``). A WebAuthn
use is recorded by ``allauth.mfa.base.internal.flows.post_authentication`` as
``{"method": "mfa", "type": "webauthn", ...}`` (plus ``passwordless: True`` for
a passkey login). We read those through the public re-export
``allauth.core.internal.authentication.get_authentication_records`` — which
also ignores records stored for a different user.
"""

from django.conf import settings
from django.contrib.admin import AdminSite
from django.contrib.admin.apps import AdminConfig
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.http import urlencode

ADMIN_PREFIX = "/backside/"
ADMIN_LOGIN_PATH = ADMIN_PREFIX + "login/"


def is_staff_user(user) -> bool:
    return bool(user.is_authenticated and (user.is_staff or user.is_superuser))


def session_used_passkey(request) -> bool:
    """True when this session has a WebAuthn authentication for ``request.user``."""
    # Imported lazily: this module is loaded as an AppConfig (before the app
    # registry is ready), and allauth's flows import auth models.
    from allauth.account.internal.flows.login import get_authentication_records

    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return False
    return any(
        record.get("method") == "mfa" and record.get("type") == "webauthn"
        for record in get_authentication_records(request, user)
        if isinstance(record, dict)
    )


def staff_surface_allowed(request) -> bool:
    """May ``request.user`` use staff-only surfaces right now?"""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated or not user.is_active:
        return False
    if not (user.is_staff or user.is_superuser):
        return False
    if not getattr(settings, "STAFF_REQUIRE_PASSKEY", True):
        return True
    return session_used_passkey(request)


def safe_next(request, fallback: str = ADMIN_PREFIX) -> str:
    nxt = request.POST.get("next") or request.GET.get("next") or ""
    if nxt and url_has_allowed_host_and_scheme(
        nxt,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return nxt
    return fallback


def redirect_to_login(request) -> HttpResponseRedirect:
    return HttpResponseRedirect(
        f"{reverse('account_login')}?{urlencode({'next': safe_next(request)})}"
    )


class PasskeyAdminSite(AdminSite):
    """Admin site with no password form and a passkey-session requirement."""

    def has_permission(self, request):
        return staff_surface_allowed(request)

    def login(self, request, extra_context=None):
        # Never authenticate here; allauth's login is rate limited and does
        # the passkey / 2FA dance.
        return redirect_to_login(request)


class PasskeyAdminConfig(AdminConfig):
    default_site = "store_project.users.staff_passkey.PasskeyAdminSite"


class StaffPasskeyMiddleware:
    """Gate everything under ``/backside/`` behind passkey sessions.

    Covers the admin, email dashboard, clearcache and django-ses, whatever
    view serves them (see :func:`staff_surface_allowed`).
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path
        if path.startswith(ADMIN_PREFIX):
            user = request.user
            if path == ADMIN_LOGIN_PATH:
                if staff_surface_allowed(request):
                    return HttpResponseRedirect(safe_next(request))
                return redirect_to_login(request)
            if not user.is_authenticated:
                return redirect_to_login(request)
            if is_staff_user(user) and not staff_surface_allowed(request):
                return HttpResponseRedirect(reverse("passkey_required"))
        return self.get_response(request)


def passkey_required(request):
    """Explains the rule and links to allauth's passkey enrollment page."""
    if not request.user.is_authenticated:
        return redirect_to_login(request)
    return render(
        request,
        "users/passkey_required.html",
        {"has_passkey_session": session_used_passkey(request)},
        status=403,
    )
