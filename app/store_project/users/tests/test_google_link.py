"""Google sign-in when the address already has an account (users.google_link).

Everything goes through allauth's real views. Only the call that trades the code
for tokens at Google is replaced; the ID token it returns is decoded for real.
"""

import re
import time
from datetime import timedelta

import jwt
import pytest
from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.oauth2.client import OAuth2Client
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from oauth2_provider.models import get_access_token_model
from oauth2_provider.models import get_application_model
from oauth2_provider.models import get_grant_model
from oauth2_provider.models import get_refresh_token_model

from store_project.meso.models import PushSubscription
from store_project.users.factories import UserFactory

User = get_user_model()
pytestmark = pytest.mark.django_db

ADDRESS = "ann.lee@gmail.com"
OLD = "testpass123"  # UserFactory's password
NEW = "a-Quite-New-one-42"
PAGE = "/accounts/3rdparty/existing/"


@pytest.fixture(autouse=True)
def _clean_cache():
    # Sessions and allauth's rate limits both live in the cache.
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def linking(settings):
    settings.GOOGLE_AUTO_LINK_EXISTING_ACCOUNTS = True


@pytest.fixture
def google(monkeypatch, settings):
    """Go through Google sign-in; returns the callback's response."""

    def go(
        client, email=ADDRESS, *, verified=True, hd=None, sub="g-1", process="login"
    ):
        now = int(time.time())
        claims = {
            "iss": "https://accounts.google.com",
            "aud": settings.SOCIALACCOUNT_PROVIDERS["google"]["APP"]["client_id"],
            "sub": sub,
            "email": email,
            "email_verified": verified,
            "given_name": "Ann",
            "family_name": "Lee",
            "iat": now,
            "exp": now + 600,
        }
        if hd:
            claims["hd"] = hd
        id_token = jwt.encode(claims, "k" * 32, algorithm="HS256")
        monkeypatch.setattr(
            OAuth2Client,
            "get_access_token",
            lambda *a, **k: {"access_token": "t", "id_token": id_token},
        )
        start = client.post(f"{reverse('google_login')}?process={process}")
        state = re.search(r"[?&]state=([^&]+)", start.url).group(1)
        return client.get(reverse("google_callback"), {"code": "c", "state": state})

    return go


def account(email=ADDRESS, *, password=None, address_row=False, **fields):
    """An existing account; with no usable password unless one is given."""
    user = UserFactory(**fields)
    user.email = email  # Exactly as given; the factory may normalise it.
    if password:
        user.set_password(password)
    else:
        user.set_unusable_password()
    user.save()
    if address_row:
        EmailAddress.objects.create(user=user, email=email.lower(), primary=True)
    return user


def signed_in_as(client):
    return client.session.get("_auth_user_id")


def still_in(client):
    return client.get(reverse("users:profile")).status_code == 200


def reset_link():
    return re.search(r"https?://[^/]+(/\S+)", mail.outbox[-1].body).group(1)


def assert_page(client, response, *, inactive=False):
    """The visitor got the page, is not signed in, and nothing was created."""
    assert response.url == PAGE
    assert signed_in_as(client) is None
    html = client.get(PAGE).content.decode()
    assert ("Email me a reset link" in html) is not inactive
    assert ("isn&#x27;t active" in html or "isn't active" in html) is inactive
    return html


# --- the page (the default, and the answer whenever linking is refused) --------

EXISTING = {
    "no address row": {},
    "address row": {"address_row": True},
    "has a password": {"password": OLD, "address_row": True},
    "stored in mixed case": {"email": "Ann.Lee@Gmail.com"},
    "other dots": {"email": "annl.ee@gmail.com", "address_row": True},
    "googlemail": {"email": "annlee@googlemail.com"},
    "plus tag": {"email": "annlee+shop@gmail.com"},
    "staff": {"is_staff": True, "password": OLD, "address_row": True},
    "superuser": {"is_staff": True, "is_superuser": True, "address_row": True},
}


@pytest.mark.parametrize("fields", EXISTING.values(), ids=EXISTING)
def test_an_existing_account_gets_the_page_and_nothing_changes(client, google, fields):
    account(**fields)
    before = list(User.objects.values()), list(EmailAddress.objects.values())

    response = google(client)

    html = assert_page(client, response)
    assert ADDRESS in html
    assert (
        list(User.objects.values()),
        list(EmailAddress.objects.values()),
    ) == before
    assert not SocialAccount.objects.exists()
    assert not mail.outbox


def test_the_page_never_shows_the_address_on_file(client, google):
    account("annlee+shop@gmail.com")

    html = assert_page(client, google(client))

    assert "shop" not in html


@pytest.mark.parametrize("auto_link", [False, True])
def test_an_inactive_account_is_told_to_make_contact(
    client, google, settings, auto_link
):
    settings.GOOGLE_AUTO_LINK_EXISTING_ACCOUNTS = auto_link
    account(is_active=False, address_row=True)

    html = assert_page(client, google(client), inactive=True)

    assert reverse("pages:contact") in html
    assert not SocialAccount.objects.exists()


def test_inactive_is_not_said_when_google_has_not_verified_the_address(client, google):
    account(is_active=False)

    assert_page(client, google(client, verified=False))


def test_the_page_without_a_google_login_goes_to_sign_in(client):
    assert client.get(PAGE).url == reverse("account_login")


@pytest.mark.parametrize("stored", [ADDRESS, "annlee+shop@gmail.com"])
def test_the_whole_way_back_in(google, stored):
    """Page, reset mail, new password, connect Google, and Google works."""
    user = account(stored)
    client = Client()
    html = assert_page(client, google(client))
    action = re.search(r'<form[^>]*action="([^"]+)"', html).group(1)
    typed = re.search(r'name="email" value="([^"]+)"', html).group(1)

    client.post(action, {"email": typed})
    assert [m.to for m in mail.outbox] == [[stored]]
    form_url = client.get(reset_link()).url
    client.post(form_url, {"password1": NEW, "password2": NEW})
    connections = reverse("socialaccount_connections")
    assert f"{reverse('account_login')}?next={connections}" in html
    response = client.post(
        f"{reverse('account_login')}?next={connections}",
        {"login": stored, "password": NEW, "next": connections},
    )
    assert response.url == connections
    google(client, process="connect")
    assert SocialAccount.objects.get().user == user

    later = Client()
    google(later)
    assert signed_in_as(later) == str(user.pk)
    assert User.objects.count() == 1


# --- cases this leaves alone ----------------------------------------------------


@pytest.mark.parametrize("auto_link", [False, True])
def test_a_new_address_still_signs_up(client, google, settings, auto_link):
    settings.GOOGLE_AUTO_LINK_EXISTING_ACCOUNTS = auto_link
    account("somebody.else@gmail.com")

    google(client)

    user = User.objects.get(email=ADDRESS)
    assert signed_in_as(client) == str(user.pk)
    assert EmailAddress.objects.get(user=user).verified


def test_a_linked_account_signs_in_whatever_other_accounts_exist(client, google):
    user = account("annlee@gmail.com", password=OLD)
    SocialAccount.objects.create(user=user, provider="google", uid="g-1")
    account(ADDRESS)

    google(client)

    assert signed_in_as(client) == str(user.pk)


# --- linking ---------------------------------------------------------------------


@pytest.mark.usefixtures("linking")
@pytest.mark.parametrize("verified_row", [None, False, True])
@pytest.mark.parametrize(
    "email,hd", [(ADDRESS, None), ("ann@studio.example.com", "studio.example.com")]
)
def test_links_an_account_only_its_mailbox_can_open(
    client, google, email, hd, verified_row
):
    user = account(email)
    if verified_row is not None:
        EmailAddress.objects.create(
            user=user, email=email, verified=verified_row, primary=True
        )

    response = google(client, email, hd=hd)

    assert response.url == reverse("users:profile")
    assert signed_in_as(client) == str(user.pk)
    assert still_in(client)
    assert SocialAccount.objects.get().user == user
    row = EmailAddress.objects.get()
    assert (row.user, row.email, row.verified, row.primary) == (user, email, True, True)
    user.refresh_from_db()
    assert not user.has_usable_password()
    assert User.objects.count() == 1
    assert not mail.outbox

    later = Client()
    google(later, email, hd=hd)
    assert signed_in_as(later) == str(user.pk)


@pytest.mark.usefixtures("linking")
def test_links_an_account_stored_in_mixed_case(client, google):
    user = account("Ann.Lee@Gmail.com")

    google(client)

    assert signed_in_as(client) == str(user.pk)


@pytest.mark.usefixtures("linking")
@pytest.mark.parametrize(
    "fields",
    [
        {"is_staff": True},
        {"is_superuser": True},
        {"is_staff": True, "is_superuser": True, "address_row": True},
        {"email": "annlee@gmail.com"},
        {"email": "annlee+shop@gmail.com"},
    ],
    ids=["staff", "superuser", "both", "other dots", "plus tag"],
)
def test_never_links_staff_or_another_spelling(client, google, fields):
    account(**fields)

    assert_page(client, google(client))

    assert not SocialAccount.objects.exists()


@pytest.mark.usefixtures("linking")
@pytest.mark.parametrize(
    "email,verified,hd",
    [
        ("ann@example.com", True, None),
        (ADDRESS, False, None),
        ("ann@example.com", False, "example.com"),
    ],
    ids=["not hosted by Google", "unverified Gmail", "unverified Workspace"],
)
def test_links_only_when_google_is_the_authority(client, google, email, verified, hd):
    account(email)

    assert_page(client, google(client, email, verified=verified, hd=hd))

    assert not SocialAccount.objects.exists()


@pytest.mark.usefixtures("linking")
def test_does_not_choose_between_two_accounts(client, google):
    account(ADDRESS)
    account("annlee@gmail.com")

    assert_page(client, google(client))

    assert not SocialAccount.objects.exists()


# --- somebody else opened the account first ---------------------------------------


@pytest.mark.usefixtures("linking")
@pytest.mark.parametrize("verified", [False, True])
def test_squatter_who_knows_the_password_is_not_joined(client, google, verified):
    user = account(password=OLD)
    EmailAddress.objects.create(
        user=user, email=ADDRESS, verified=verified, primary=True
    )

    assert_page(client, google(client))

    assert not SocialAccount.objects.exists()


def _passkey(user):
    Authenticator.objects.create(user=user, type="webauthn", data={"k": 1})


def _own_google(user):
    SocialAccount.objects.create(user=user, provider="google", uid="squatter")


def _second_address(user):
    EmailAddress.objects.create(user=user, email=ADDRESS, primary=True)
    EmailAddress.objects.create(user=user, email="other@example.com", verified=True)


def _token(model):
    def plant(user):
        application = get_application_model().objects.create(
            name="Connector",
            client_type="public",
            authorization_grant_type="authorization-code",
            redirect_uris="https://client.example.com/callback",
        )
        expires = timezone.now() + timedelta(days=1)
        extra = {
            "grant": {"code": "c", "expires": expires},
            "access": {"token": "t", "expires": expires},
            "refresh": {"token": "t"},
        }[model]
        {
            "grant": get_grant_model(),
            "access": get_access_token_model(),
            "refresh": get_refresh_token_model(),
        }[model].objects.create(user=user, application=application, **extra)

    return plant


@pytest.mark.usefixtures("linking")
@pytest.mark.parametrize(
    "plant",
    [
        _passkey,
        _own_google,
        _second_address,
        _token("grant"),
        _token("access"),
        _token("refresh"),
    ],
    ids=["passkey", "own Google", "second address", "grant", "access", "refresh"],
)
def test_squatter_who_left_another_way_in_is_not_joined(client, google, plant):
    plant(account())
    before = SocialAccount.objects.count()

    assert_page(client, google(client))

    assert SocialAccount.objects.count() == before


@pytest.mark.usefixtures("linking")
def test_an_address_added_to_somebody_elses_account_is_not_joined(client, google):
    squatter = account("squatter@example.com")
    EmailAddress.objects.create(user=squatter, email=ADDRESS)

    assert_page(client, google(client))

    assert not SocialAccount.objects.exists()


@pytest.mark.usefixtures("linking")
def test_linking_ends_everything_the_squatter_still_had_open(client, google):
    user = account()
    squatter = Client()
    squatter.force_login(user)
    assert still_in(squatter)
    PushSubscription.objects.create(
        athlete=user, endpoint="https://push.example.com/1", p256dh="p", auth="a"
    )
    client.post(reverse("account_reset_password"), {"email": ADDRESS})
    old_link = reset_link()
    assert Client().get(old_link).status_code == 302  # On to the form.

    google(client)

    assert signed_in_as(client) == str(user.pk)
    assert not still_in(squatter)
    assert not PushSubscription.objects.exists()
    assert Client().get(old_link).context["token_fail"]
