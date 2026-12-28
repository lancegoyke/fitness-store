"""Requiring new passwords: the command, the sign-in notice, the way back in."""

import re
from datetime import timedelta
from io import StringIO

import pytest
from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from allauth.socialaccount.models import SocialAccount
from django.contrib.admin.models import LogEntry
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.forms.models import model_to_dict
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from oauth2_provider.models import AccessToken
from oauth2_provider.models import get_application_model

from store_project.challenges.models import Challenge
from store_project.users.factories import UserFactory
from store_project.users.models import User

pytestmark = pytest.mark.django_db

OLD = "testpass123"  # UserFactory's password
NEW = "a-Quite-New-one-42"
NOTICE = "We've reset passwords for all accounts."


@pytest.fixture(autouse=True)
def _clean_cache():
    # Sessions and allauth's rate limits both live in the cache.
    cache.clear()
    yield
    cache.clear()


def run(*args):
    out = StringIO()
    call_command("require_new_passwords", *args, stdout=out)
    return out.getvalue()


def snapshot():
    return {u["id"]: u for u in User.objects.values()}


def sign_in(client, email, password):
    return client.post(reverse("account_login"), {"login": email, "password": password})


def signed_in(client):
    return client.get(reverse("users:profile")).status_code == 200


def connect_google(user):
    return SocialAccount.objects.create(
        user=user, provider="google", uid=f"g-{user.pk}", extra_data={"a": 1}
    )


# --- the command ---------------------------------------------------------------


def test_dry_run_is_the_default_and_changes_nothing():
    UserFactory.create_batch(2)
    UserFactory(is_staff=True)
    before = snapshot()

    out = run()

    assert snapshot() == before
    assert not LogEntry.objects.exists()
    assert "Would clear: 2" in out
    assert "Dry run" in out


def test_apply_clears_only_accounts_that_are_not_staff():
    regular = UserFactory()
    inactive = UserFactory(is_active=False)
    staff = UserFactory(is_staff=True)
    superuser = UserFactory(is_superuser=True)
    passwordless = UserFactory()
    passwordless.set_unusable_password()
    passwordless.save()
    before = snapshot()

    out = run("--apply")

    after = snapshot()
    for user in (staff, superuser, passwordless):
        assert after[user.pk] == before[user.pk]
    for user in (regular, inactive):
        changed = {k for k, v in after[user.pk].items() if v != before[user.pk][k]}
        assert changed == {"password"}
        assert not User.objects.get(pk=user.pk).has_usable_password()
    assert "Accounts: 5" in out
    assert "Skipped, no usable password already: 1" in out
    assert "Skipped, staff or superuser: 2" in out
    assert "Cleared: 2" in out


def test_output_and_history_hold_no_addresses():
    UserFactory()
    UserFactory(is_staff=True)

    out = run() + run("--apply") + run("--apply")

    assert "@" not in out
    assert "@" not in LogEntry.objects.get().object_repr


def test_second_run_keeps_passwords_set_since_the_first():
    returning = UserFactory()
    run("--apply")
    returning.refresh_from_db()
    returning.set_password(NEW)
    returning.save()
    UserFactory()  # signed up after the first run
    before = snapshot()

    out = run("--apply")

    assert snapshot() == before
    assert "Skipped, password set since the earlier run: 2" in out
    assert "Already applied" in out
    assert LogEntry.objects.count() == 1


def test_apply_is_all_or_nothing(monkeypatch):
    UserFactory.create_batch(2)
    before = snapshot()

    def fail(*args, **kwargs):
        raise RuntimeError

    monkeypatch.setattr(LogEntry.objects, "bulk_create", fail)
    with pytest.raises(RuntimeError):
        run("--apply")

    assert snapshot() == before


def test_apply_leaves_the_rest_of_the_account_alone():
    user = UserFactory()
    rows = [
        EmailAddress.objects.create(
            user=user, email=user.email, verified=True, primary=True
        ),
        connect_google(user),
        Authenticator.objects.create(user=user, type="webauthn", data={"k": 1}),
        Authenticator.objects.create(user=user, type="recovery_codes", data={"k": 2}),
    ]
    before = [model_to_dict(row) for row in rows]

    run("--apply")

    for row in rows:
        row.refresh_from_db()
    assert [model_to_dict(row) for row in rows] == before


# --- sessions ------------------------------------------------------------------


def test_apply_ends_the_sessions_of_a_cleared_account():
    user = UserFactory()
    client = Client()
    sign_in(client, user.email, OLD)
    assert signed_in(client)

    run("--apply")

    assert not signed_in(client)


def test_apply_keeps_a_google_only_accounts_session():
    user = UserFactory()
    user.set_unusable_password()
    user.save()
    client = Client()
    client.force_login(user)

    run("--apply")

    assert signed_in(client)


def test_superuser_keeps_session_passkeys_tokens_and_password():
    owner = UserFactory(is_staff=True, is_superuser=True)
    application = get_application_model().objects.create(
        name="Connector",
        client_type="public",
        authorization_grant_type="authorization-code",
        redirect_uris="https://client.example.com/callback",
    )
    token = AccessToken.objects.create(
        user=owner,
        application=application,
        token="token-for-test",
        expires=timezone.now() + timedelta(days=1),
        scope="read",
    )
    client = Client()
    sign_in(client, owner.email, OLD)
    assert signed_in(client)
    for kind in ("webauthn", "webauthn", "recovery_codes"):
        Authenticator.objects.create(user=owner, type=kind, data={"k": kind})
    keys = list(Authenticator.objects.order_by("pk").values())
    tokens = list(AccessToken.objects.values())

    run("--apply")

    assert signed_in(client)
    assert list(Authenticator.objects.order_by("pk").values()) == keys
    assert list(AccessToken.objects.values()) == tokens
    token.refresh_from_db()
    assert token.is_valid(["read"])
    owner.refresh_from_db()
    assert owner.check_password(OLD)


# --- the sign-in notice --------------------------------------------------------


def error_box(html):
    """What the failed sign-in's error box shows."""
    return re.search(r'<div class="messages">(.*?)</div>', html, re.S).group(1)


def test_sign_in_page_shows_the_notice_with_a_reset_link(client):
    html = client.get(reverse("account_login")).content.decode()

    assert html.count(NOTICE) == 1
    assert f'<a href="{reverse("account_reset_password")}">Forgot password</a>' in html


def test_challenge_page_sign_in_box_shows_the_notice(client):
    challenge = Challenge.objects.create(name="Demo", slug="demo", description="x")

    html = client.get(challenge.get_absolute_url()).content.decode()

    assert html.count(NOTICE) == 1


def test_failed_sign_in_reads_the_same_for_every_address(client):
    cleared, untouched = UserFactory(), UserFactory(is_staff=True)
    run("--apply")

    boxes = set()
    for email in (cleared.email, untouched.email, "nobody@example.com"):
        html = sign_in(client, email, "wrong").content.decode()
        assert html.count(NOTICE) == 1
        boxes.add(error_box(html))

    assert len(boxes) == 1
    box = boxes.pop()
    assert NOTICE in box
    assert "not correct" in box
    assert reverse("account_reset_password") in box


def test_notice_can_be_switched_off(client, settings):
    settings.NEW_PASSWORD_NOTICE = False

    assert NOTICE not in client.get(reverse("account_login")).content.decode()
    html = sign_in(client, "nobody@example.com", "wrong").content.decode()
    assert NOTICE not in html
    assert "not correct" in html


# --- the way back in -----------------------------------------------------------


@pytest.mark.parametrize("address_row", [True, False])
def test_cleared_account_sets_a_new_password_through_the_site(client, address_row):
    user = UserFactory()
    if address_row:
        EmailAddress.objects.create(
            user=user, email=user.email, verified=True, primary=True
        )
    run("--apply")

    sign_in(client, user.email, OLD)
    assert not signed_in(client)

    response = client.post(reverse("account_reset_password"), {"email": user.email})
    assert response.url == reverse("account_reset_password_done")
    assert [m.to for m in mail.outbox] == [[user.email]]
    link = re.search(r"https?://[^/]+(/\S+)", mail.outbox[0].body).group(1)

    form_url = client.get(link).url
    response = client.post(form_url, {"password1": NEW, "password2": NEW}, follow=True)
    assert f'href="{reverse("account_login")}"' in response.content.decode()

    sign_in(client, user.email, NEW)
    assert signed_in(client)


def test_google_sign_in_still_works_after_the_password_is_cleared(client, monkeypatch):
    from allauth.socialaccount.providers.google.provider import GoogleProvider
    from allauth.socialaccount.providers.google.views import GoogleOAuth2Adapter
    from allauth.socialaccount.providers.oauth2.client import OAuth2Client

    user = UserFactory()
    account = connect_google(user)
    run("--apply")

    # Only the two calls to Google are replaced.
    monkeypatch.setattr(
        OAuth2Client, "get_access_token", lambda *a, **k: {"access_token": "t"}
    )

    def complete_login(self, request, app, token, **kwargs):
        provider = self.get_provider()
        assert isinstance(provider, GoogleProvider)
        return provider.sociallogin_from_response(
            request,
            {"sub": account.uid, "email": user.email, "email_verified": True},
        )

    monkeypatch.setattr(GoogleOAuth2Adapter, "complete_login", complete_login)

    start = client.post(reverse("google_login"))
    state = re.search(r"[?&]state=([^&]+)", start.url).group(1)
    client.get(reverse("google_callback"), {"code": "c", "state": state})

    assert client.session["_auth_user_id"] == str(user.pk)
    assert signed_in(client)
