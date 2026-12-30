"""Google sign-in when the address already has an account (users.google_link).

Everything goes through allauth's real views. Only the call that trades the code
for tokens at Google is replaced; the ID token it returns is decoded for real.
"""

import contextlib
import re
import threading
import time
from datetime import timedelta

import jwt
import pytest
from allauth.account.models import EmailAddress
from allauth.account.models import EmailConfirmationHMAC
from allauth.mfa.models import Authenticator
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.models import SocialLogin
from allauth.socialaccount.providers.oauth2.client import OAuth2Client
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.db import transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from oauth2_provider.models import get_access_token_model
from oauth2_provider.models import get_application_model
from oauth2_provider.models import get_grant_model
from oauth2_provider.models import get_refresh_token_model

from store_project.meso.models import PushSubscription
from store_project.notifications.emails import SES_MESSAGE_TAGS_HEADER
from store_project.notifications.models import EmailKind
from store_project.users import google_link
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


@pytest.fixture(autouse=True)
def _linking_off(settings):
    # The default, whatever the environment says.
    settings.GOOGLE_AUTO_LINK_EXISTING_ACCOUNTS = False


@pytest.fixture
def linking(settings, _linking_off):
    settings.GOOGLE_AUTO_LINK_EXISTING_ACCOUNTS = True


@pytest.fixture
def google(monkeypatch, settings):
    """Go through Google sign-in; returns the callback's response."""

    def go(
        client,
        email=ADDRESS,
        *,
        verified=True,
        hd=None,
        sub="g-1",
        process="login",
        next_url="",
    ):
        now = int(time.time())
        claims = {
            "iss": "https://accounts.google.com",
            "aud": settings.SOCIALACCOUNT_PROVIDERS["google"]["APP"]["client_id"],
            "sub": sub,
            "given_name": "Ann",
            "family_name": "Lee",
            "iat": now,
            "exp": now + 600,
        }
        if email is not None:
            claims |= {"email": email, "email_verified": verified}
        if hd:
            claims["hd"] = hd
        id_token = jwt.encode(claims, "k" * 32, algorithm="HS256")
        monkeypatch.setattr(
            OAuth2Client,
            "get_access_token",
            lambda *a, **k: {"access_token": "t", "id_token": id_token},
        )
        start = client.post(
            f"{reverse('google_login')}?process={process}&next={next_url}"
        )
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


def test_the_page_with_nothing_to_show(client):
    assert client.get(PAGE).url == reverse("account_login")

    client.force_login(account())
    assert client.get(PAGE).url == reverse("socialaccount_connections")


def test_the_page_is_shown_once(client, google):
    account()

    assert_page(client, google(client))

    assert client.get(PAGE).url == reverse("account_login")


def test_the_page_never_shows_the_last_visitors_address(client, google):
    """The first visitor leaves before the page loads; another signs in."""
    account()
    assert google(client).url == PAGE
    other = account("other@example.com", password=OLD)

    client.post(reverse("account_login"), {"login": other.email, "password": OLD})

    assert signed_in_as(client) == str(other.pk)
    response = client.get(PAGE, follow=True)
    assert response.redirect_chain[0][0] == reverse("socialaccount_connections")
    assert ADDRESS not in response.content.decode()


# --- already signed in -----------------------------------------------------------


@pytest.mark.parametrize("auto_link", [False, True])
@pytest.mark.parametrize("stored", [ADDRESS, "annlee+shop@gmail.com"])
def test_signed_in_to_the_account_goes_to_connect(
    client, google, settings, auto_link, stored
):
    settings.GOOGLE_AUTO_LINK_EXISTING_ACCOUNTS = auto_link
    user = account(stored)
    client.force_login(user)

    response = google(client)

    assert response.url == reverse("socialaccount_connections")
    html = client.get(response.url).content.decode()
    assert "already signed in" in html
    assert "process=connect" in html
    assert signed_in_as(client) == str(user.pk)
    assert not SocialAccount.objects.exists()

    google(client, process="connect")
    assert SocialAccount.objects.get().user == user


def test_signed_in_as_somebody_else_is_signed_out_as_before(client, google):
    account()
    client.force_login(account("other@example.com"))

    assert_page(client, google(client))


# --- other ways into the callback ---------------------------------------------------


def test_connecting_while_signed_out_changes_nothing(client, google):
    account()

    response = google(client, process="connect")

    assert response.url == reverse("socialaccount_connections")
    assert signed_in_as(client) is None
    assert client.get(response.url).url.startswith(reverse("account_login"))
    assert not SocialAccount.objects.exists()


@pytest.mark.usefixtures("linking")
def test_the_redirect_process_changes_nothing(client, google):
    account()

    response = google(client, process="redirect", next_url="/contact/")

    assert response.url == "/contact/"
    assert signed_in_as(client) is None
    assert not SocialAccount.objects.exists()
    assert User.objects.count() == 1


@pytest.mark.parametrize("auto_link", [False, True])
@pytest.mark.parametrize(
    "email", [None, "", "not-an-address", "ann@", f"{'a' * 300}@gmail.com"]
)
def test_no_usable_address_opens_no_account(client, google, settings, auto_link, email):
    settings.GOOGLE_AUTO_LINK_EXISTING_ACCOUNTS = auto_link

    response = google(client, email)

    assert response.url == reverse("account_login")
    assert "email address" in client.get(response.url).content.decode()
    # Nor is allauth's own form, which takes any address, left open.
    form = client.post(
        reverse("socialaccount_signup"), {"email": "stranger@example.com"}
    )
    assert form.url == reverse("account_login")
    assert not User.objects.exists()
    assert not mail.outbox


def test_a_linked_account_signs_in_without_an_address(client, google):
    user = account()
    SocialAccount.objects.create(user=user, provider="google", uid="g-1")

    google(client, None)

    assert signed_in_as(client) == str(user.pk)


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
    notice = mail.outbox.pop()
    assert notice.to == [email]
    assert "Google" in notice.subject
    assert email in notice.body
    assert EmailKind.ACCOUNT_NOTICE in notice.extra_headers[SES_MESSAGE_TAGS_HEADER]

    later = Client()
    google(later, email, hd=hd)
    assert signed_in_as(later) == str(user.pk)
    assert not mail.outbox


@pytest.mark.usefixtures("linking")
def test_a_failed_notice_does_not_stop_the_sign_in(client, google, monkeypatch):
    user = account()

    def fail(*args, **kwargs):
        raise OSError

    monkeypatch.setattr("django.core.mail.EmailMessage.send", fail)

    google(client)

    assert signed_in_as(client) == str(user.pk)
    assert SocialAccount.objects.get().user == user


def test_only_google_is_an_authority():
    def login(provider):
        return SocialLogin(
            account=SocialAccount(provider=provider, uid="1", extra_data={"hd": "x"}),
            email_addresses=[EmailAddress(email=ADDRESS, verified=True)],
        )

    assert google_link.google_is_authority(login("google"))
    assert not google_link.google_is_authority(login("github"))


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


@pytest.mark.usefixtures("linking")
def test_an_old_confirmation_link_does_nothing_after_linking(client, google):
    user = account(address_row=True)
    key = EmailConfirmationHMAC(EmailAddress.objects.get()).key
    url = reverse("account_confirm_email", args=[key])
    assert EmailConfirmationHMAC.from_key(key)

    google(client)
    before = list(EmailAddress.objects.values())

    stranger = Client()
    assert stranger.get(url).status_code == 200
    assert EmailConfirmationHMAC.from_key(key) is None
    stranger.post(url)
    assert signed_in_as(stranger) is None
    assert list(EmailAddress.objects.values()) == before
    assert before[0]["user_id"] == user.pk


# --- a request already running when the account is linked ----------------------------


def _late_rows(user):
    return {
        "passkey": lambda: _passkey(user),
        "social login": lambda: _own_google(user),
        "address": lambda: EmailAddress.objects.create(
            user=user, email="other@example.com", verified=True
        ),
        "grant": lambda: _token("grant")(user),
        "access": lambda: _token("access")(user),
        "refresh": lambda: _token("refresh")(user),
    }


@pytest.mark.usefixtures("linking")
@pytest.mark.parametrize(
    "kind", ["passkey", "social login", "address", "grant", "access", "refresh"]
)
def test_a_request_from_before_the_link_cannot_add_a_way_in(client, google, kind):
    user = account()
    stale = User.objects.get(pk=user.pk)  # As that request loaded it.
    google(client)

    with pytest.raises(PermissionDenied):
        _late_rows(stale)[kind]()

    assert not Authenticator.objects.exists()
    assert SocialAccount.objects.get().uid == "g-1"
    assert EmailAddress.objects.get().email == ADDRESS
    assert not get_grant_model().objects.exists()
    assert not get_access_token_model().objects.exists()
    assert not get_refresh_token_model().objects.exists()


@pytest.mark.usefixtures("linking")
def test_the_owner_can_add_a_passkey_after_the_link(client, google):
    user = account()
    google(client)

    _passkey(User.objects.get(pk=user.pk))

    assert Authenticator.objects.exists()


on_postgres = pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="SQLite has no row locks, and threads don't share its test database.",
)


@contextlib.contextmanager
def _in_thread(function):
    """Run ``function`` on its own connection; yields its outcome."""
    outcome = {}

    def run():
        try:
            outcome["result"] = function()
        except Exception as error:
            outcome["error"] = error
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    thread.start()
    try:
        yield outcome
    finally:
        thread.join(timeout=10)
        assert not thread.is_alive()


def _wait_until_blocked():
    """Until another connection to this database is waiting for a lock."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            # Inside a transaction the view is otherwise read only once.
            cursor.execute("SELECT pg_stat_clear_snapshot()")
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
            if cursor.fetchone()[0]:
                return
        time.sleep(0.02)
    raise AssertionError("nothing blocked")


@on_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("linking")
def test_a_passkey_added_during_the_link_waits_and_is_removed(google, monkeypatch):
    """The insert arrives after the link's checks, before its commit."""
    user = account()
    stale = User.objects.get(pk=user.pk)
    checked, carry_on = threading.Event(), threading.Event()
    real_check = google_link._only_the_mailbox_opens

    def check_then_pause(*args):
        result = real_check(*args)
        checked.set()
        assert carry_on.wait(10)
        return result

    monkeypatch.setattr(google_link, "_only_the_mailbox_opens", check_then_pause)
    client = Client()

    with _in_thread(lambda: google(client)) as link:
        assert checked.wait(10)
        with _in_thread(lambda: _passkey(stale)) as passkey:
            try:
                _wait_until_blocked()
                assert not passkey
            finally:
                carry_on.set()

    assert "error" not in link
    assert isinstance(passkey["error"], PermissionDenied)
    assert not Authenticator.objects.exists()
    assert SocialAccount.objects.get().user == user
    # The passkey may have been there for the instant in which this sign-in
    # looked for a second factor. The next one is not asked.
    monkeypatch.undo()
    later = Client()
    google(later)
    assert signed_in_as(later) == str(user.pk)


@on_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("linking")
def test_the_link_waits_for_a_passkey_being_added_and_refuses(google):
    """The insert is not committed yet when the link starts."""
    user = account()
    client = Client()
    added = threading.Event()

    def link_once_added():
        assert added.wait(10)
        return google(client)

    with _in_thread(link_once_added) as link, transaction.atomic():
        _passkey(User.objects.get(pk=user.pk))
        added.set()
        _wait_until_blocked()
        assert not link

    assert link["result"].url == PAGE
    assert Authenticator.objects.filter(user=user).exists()
    assert not SocialAccount.objects.exists()


@pytest.mark.parametrize("email", ["me@sandbox.invalid", "me@x.demo.invalid"])
def test_google_cannot_open_an_account_at_an_address_reserved_for_the_demo(
    client, google, email
):
    response = google(client, email)

    assert response.status_code == 302
    assert signed_in_as(client) is None
    assert not User.objects.exists()
    assert mail.outbox == []
