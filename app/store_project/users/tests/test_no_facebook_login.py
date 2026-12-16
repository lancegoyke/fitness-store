"""Facebook login is removed; Google and email login keep working.

The Facebook app is dead and its secret leaked, so the provider is gone rather
than rotated. These guards pin the auth pages to Google + email only, and pin
the way back in for the one account that only ever signed in with Facebook: it
has an unusable password, so a password reset is its only route.
"""

import importlib
import re
import secrets
from urllib.parse import parse_qs
from urllib.parse import urlparse

import pytest
from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from django.apps import apps as django_apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.urls import NoReverseMatch
from django.urls import reverse

from store_project.users.factories import UserFactory

User = get_user_model()
pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("url_name", ["account_login", "account_signup"])
def test_auth_page_has_no_facebook_option(client, url_name):
    resp = client.get(reverse(url_name))

    assert resp.status_code == 200
    html = resp.content.decode().lower()
    assert "facebook" not in html
    assert "connect.facebook.net" not in html


@pytest.mark.parametrize("url_name", ["account_login", "account_signup"])
def test_auth_page_still_offers_google(client, url_name):
    resp = client.get(reverse(url_name) + "?next=/meso/")

    assert resp.status_code == 200
    html = resp.content.decode()
    google_login = reverse("google_login")
    assert f'id="google" href="{google_login}?next=%2Fmeso%2F"' in html


def test_google_login_still_redirects_to_google(client):
    resp = client.post(reverse("google_login"))

    assert resp.status_code == 302
    location = urlparse(resp["Location"])
    assert location.netloc == "accounts.google.com"
    google_app = settings.SOCIALACCOUNT_PROVIDERS["google"]["APP"]
    assert parse_qs(location.query)["client_id"] == [google_app["client_id"]]


def test_facebook_login_url_is_gone(client):
    with pytest.raises(NoReverseMatch):
        reverse("facebook_login")
    assert client.get("/accounts/facebook/login/").status_code == 404


def test_connections_page_offers_only_google(client):
    client.force_login(UserFactory())

    resp = client.get(reverse("socialaccount_connections"))

    assert resp.status_code == 200
    html = resp.content.decode()
    assert "facebook" not in html.lower()
    assert reverse("google_login") in html


@pytest.mark.parametrize("verified", [True, False], ids=["verified", "unverified"])
def test_facebook_only_user_can_get_back_in_by_password_reset(client, verified):
    """A Facebook-only account has no usable password; a reset gives it one.

    allauth's reset form (unlike Django's) does not skip users with an unusable
    password, and it falls back to an unverified address when no verified one
    exists, so the reset email goes out either way.
    """
    user = UserFactory(email="fb-only@example.com")
    user.set_unusable_password()
    user.save()
    EmailAddress.objects.create(
        user=user, email=user.email, primary=True, verified=verified
    )

    client.post(reverse("account_reset_password"), {"email": user.email})

    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == [user.email]
    key_path = re.search(
        r"https?://testserver(/accounts/password/reset/key/\S+/)", mail.outbox[0].body
    ).group(1)

    form = client.get(key_path, follow=True)
    set_password_url = form.redirect_chain[-1][0]
    new_password = secrets.token_urlsafe(16)
    client.post(
        set_password_url, {"password1": new_password, "password2": new_password}
    )

    user.refresh_from_db()
    assert user.has_usable_password()
    resp = client.post(
        reverse("account_login"), {"login": user.email, "password": new_password}
    )
    assert resp.status_code == 302
    assert client.session["_auth_user_id"] == str(user.pk)


def test_migration_deletes_facebook_social_accounts_only(client):
    """Orphaned Facebook links are dropped; users and Google links stay.

    With the provider uninstalled, a leftover ``SocialAccount(provider=
    "facebook")`` renders as a blank radio on the connections page, and its
    Remove button 500s (allauth can't find a Facebook app to disconnect).
    """
    fb_user = UserFactory(email="fb-only@example.com")
    EmailAddress.objects.create(
        user=fb_user, email=fb_user.email, primary=True, verified=True
    )
    SocialAccount.objects.create(user=fb_user, provider="facebook", uid="fb-1")
    google_user = UserFactory()
    SocialAccount.objects.create(user=google_user, provider="google", uid="g-1")

    migration = importlib.import_module(
        "store_project.users.migrations.0005_delete_facebook_socialaccounts"
    )
    migration.delete_facebook_social_accounts(django_apps, None)

    assert list(SocialAccount.objects.values_list("provider", "uid")) == [
        ("google", "g-1")
    ]
    assert User.objects.filter(pk=fb_user.pk).exists()
    assert EmailAddress.objects.filter(user=fb_user, verified=True).exists()
    client.force_login(fb_user)
    resp = client.get(reverse("socialaccount_connections"))
    assert "no social network accounts connected" in resp.content.decode()
