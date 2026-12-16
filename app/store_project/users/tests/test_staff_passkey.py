"""Staff/superusers may only use staff surfaces with a passkey-authenticated session."""

import secrets
import time

import pytest
from allauth.account.internal.flows.login import (
    _AUTHENTICATION_METHODS_USER_SESSION_KEY,
)
from allauth.account.internal.flows.login import AUTHENTICATION_METHODS_SESSION_KEY
from django.test import Client
from django.test import override_settings
from django.urls import reverse

from store_project.users.models import User

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("_enforce_passkeys"),
]


@pytest.fixture
def _enforce_passkeys():
    with override_settings(STAFF_REQUIRE_PASSKEY=True):
        yield


def _user(**kw):
    kw.setdefault("is_staff", True)
    kw.setdefault("is_superuser", True)
    n = User.objects.count()
    return User.objects.create_user(
        username=f"u{n}",
        email=f"u{n}@example.com",
        password=secrets.token_urlsafe(16),
        **kw,
    )


def _record(client, user, method, **extra):
    session = client.session
    records = session.get(AUTHENTICATION_METHODS_SESSION_KEY, [])
    records.append({"method": method, "at": time.time(), **extra})
    session[AUTHENTICATION_METHODS_SESSION_KEY] = records
    session[_AUTHENTICATION_METHODS_USER_SESSION_KEY] = str(user.pk)
    session.save()


def _password_session(user):
    c = Client()
    c.force_login(user)
    _record(c, user, "password")
    return c


def _passkey_session(user, passwordless=False):
    c = _password_session(user)
    extra = {"type": "webauthn", "id": 1}
    if passwordless:
        extra["passwordless"] = True
    _record(c, user, "mfa", **extra)
    return c


def test_admin_login_does_not_authenticate():
    secret = secrets.token_urlsafe(16)
    User.objects.create_user(
        username="pw", email="pw@example.com", password=secret, is_staff=True
    )
    c = Client()
    r = c.post("/backside/login/", {"username": "pw", "password": secret})
    assert r.status_code == 302
    assert r.url.startswith(reverse("account_login"))
    assert "_auth_user_id" not in c.session


def test_admin_login_get_redirects_with_safe_next():
    c = Client()
    r = c.get("/backside/login/?next=/backside/email/")
    assert r.url == reverse("account_login") + "?next=%2Fbackside%2Femail%2F"
    r = c.get("/backside/login/?next=https://evil.example/")
    assert "evil" not in r.url


@pytest.mark.parametrize("path", ["/backside/", "/backside/email/"])
def test_password_only_staff_is_sent_to_enrollment_page(path):
    c = _password_session(_user())
    r = c.get(path)
    assert r.status_code == 302
    assert r.url == reverse("passkey_required")


def test_staff_without_any_auth_record_denied():
    c = Client()
    c.force_login(_user())
    assert c.get("/backside/").status_code == 302
    assert c.get("/backside/").url == reverse("passkey_required")


def test_anonymous_goes_to_allauth_login():
    r = Client().get("/backside/email/")
    assert r.status_code == 302
    assert r.url.startswith(reverse("account_login"))


@pytest.mark.parametrize("path", ["/backside/", "/backside/email/"])
@pytest.mark.parametrize("passwordless", [True, False])
def test_passkey_session_allowed(path, passwordless):
    c = _passkey_session(_user(), passwordless=passwordless)
    assert c.get(path).status_code == 200


def test_non_webauthn_mfa_record_not_enough():
    user = _user()
    c = _password_session(user)
    _record(c, user, "mfa", type="recovery_codes", id=2)
    assert c.get("/backside/").status_code == 302


def test_records_for_another_user_not_enough():
    user, other = _user(), _user()
    c = _passkey_session(other)
    c.force_login(user)  # new login flushes session; forge a stale record
    _record(c, other, "mfa", type="webauthn")
    assert c.get("/backside/").status_code == 302


def test_staff_not_superuser_also_gated():
    user = _user(is_superuser=False)
    assert _password_session(user).get("/backside/").status_code == 302
    assert _passkey_session(user).get("/backside/").status_code == 200


def test_non_staff_unaffected():
    user = _user(is_staff=False, is_superuser=False)
    c = _password_session(user)
    assert c.get("/").status_code == 200
    assert c.get(reverse("passkey_required")).status_code == 403
    assert c.get(reverse("users:profile")).status_code == 200


def test_enrollment_page_reachable_by_password_only_staff():
    c = _password_session(_user())
    r = c.get(reverse("passkey_required"))
    assert r.status_code == 403
    assert reverse("mfa_add_webauthn").encode() in r.content
    for name in ("mfa_add_webauthn", "mfa_list_webauthn", "mfa_index"):
        r = c.get(reverse(name))
        # May ask for password re-authentication, but never bounces to the gate.
        assert r.status_code == 200 or "passkey-required" not in r.url


def test_login_page_offers_passkey():
    r = Client().get(reverse("account_login"))
    assert b"Sign in with a passkey" in r.content


def test_honeypot_still_works():
    r = Client().get("/admin/")
    assert r.status_code in (200, 302)
    assert "backside" not in getattr(r, "url", "")
