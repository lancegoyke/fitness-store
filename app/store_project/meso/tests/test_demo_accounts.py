"""Demo accounts: what starts one, how long it lasts and what it may not do."""

from unittest import mock

import pytest
from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.models import SocialLogin
from allauth.socialaccount.providers.base.constants import AuthProcess
from django.contrib.messages.middleware import MessageMiddleware
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.cache import cache
from django.test import Client
from django.urls import URLPattern
from django.urls import get_resolver
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from store_project.challenges.models import Challenge
from store_project.meso import sandbox
from store_project.meso.demo_accounts import NEEDS_ACCOUNT
from store_project.meso.demo_accounts import OPEN_ACCOUNT_VIEWS
from store_project.meso.models import SandboxSession
from store_project.products.factories import ProgramFactory
from store_project.users.factories import UserFactory
from store_project.users.models import User

pytestmark = pytest.mark.django_db

ENTER = "/meso/demo/"
PASSWORD = "a-long-new-passphrase-42"
CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)


@pytest.fixture(autouse=True)
def _fresh_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def demo_user(client):
    client.get(ENTER)
    return User.objects.get(pk=client.session["_auth_user_id"])


@pytest.fixture
def real_client():
    client = Client()
    client.force_login(UserFactory())
    return client


# --- Starting a demo ----------------------------------------------------------


@pytest.mark.parametrize(
    "agent",
    [
        "Mozilla/5.0 (compatible; ExampleBot/2.1; +http://example.com/bot.html)",
        "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; "
        "examplebot/1.0) Chrome/140.0.0.0 Safari/537.36",
        "ExampleSpider/1.0",
        "facebookexternalhit/1.1",
        "WhatsApp/2.23",
        "python-requests/2.32",
        "curl/8.7.1",
        CHROME.replace("Chrome/", "HeadlessChrome/"),
    ],
)
def test_a_client_that_says_it_is_automated_gets_the_landing_page(client, agent):
    response = client.get(ENTER, headers={"user-agent": agent}, follow=True)

    assert response.redirect_chain == [(reverse("meso:roster"), 302)]
    assert response.status_code == 200
    assert not response.wsgi_request.user.is_authenticated
    assert not User.objects.exists()


@pytest.mark.parametrize(
    "agent",
    [
        CHROME,
        "",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1",
        # In-app browsers, and a phone whose name ends in "bot".
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Mobile/15E148 [FBAN/FBIOS;FBAV/500.0]",
        "Mozilla/5.0 (Linux; Android 13; CUBOT_X70) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/140.0.0.0 Mobile Safari/537.36",
    ],
)
def test_a_browser_starts_a_demo(client, agent):
    client.get(ENTER, headers={"user-agent": agent})
    assert SandboxSession.objects.count() == 1


@pytest.mark.parametrize(
    "headers",
    [
        {"sec-purpose": "prefetch"},
        {"sec-purpose": "prefetch;prerender", "sec-fetch-mode": "navigate"},
        {"purpose": "prefetch"},
        {"sec-fetch-mode": "no-cors", "sec-fetch-dest": "image"},
        {"sec-fetch-mode": "cors", "sec-fetch-dest": "empty"},
        {"sec-fetch-mode": "navigate", "sec-fetch-dest": "iframe"},
    ],
)
def test_a_prefetch_or_embedded_request_starts_nothing(client, headers):
    response = client.get(ENTER, headers=headers)
    assert response.status_code == 403
    assert response["X-Robots-Tag"] == "noindex"
    assert not User.objects.exists()

    # The real click that follows is unaffected.
    client.get(ENTER, headers={"sec-fetch-mode": "navigate"})
    assert SandboxSession.objects.count() == 1


@pytest.mark.parametrize("dest", ["document", "empty"])
def test_a_page_visit_starts_a_demo_with_or_without_a_service_worker(client, dest):
    client.get(ENTER, headers={"sec-fetch-mode": "navigate", "sec-fetch-dest": dest})
    assert SandboxSession.objects.count() == 1


@pytest.mark.parametrize("name", ["meso:roster", "meso:become_coach"])
def test_every_link_to_the_demo_is_nofollow(client, name):
    body = client.get(reverse(name)).content.decode()
    assert body.count(f'href="{ENTER}"') == body.count(f'href="{ENTER}" rel="nofollow"')
    assert f'href="{ENTER}"' in body


# --- How long it lasts --------------------------------------------------------


def _hours_left(user):
    left = SandboxSession.objects.get(user=user).expires_at - timezone.now()
    return round(left.total_seconds() / 3600)


def test_the_first_page_reports_in_and_later_ones_do_not(client, demo_user):
    opened = reverse("meso:demo_opened")
    assert opened in client.get(reverse("meso:roster")).content.decode()
    assert _hours_left(demo_user) == 2

    assert client.post(opened).status_code == 204

    assert _hours_left(demo_user) == 48
    assert opened not in client.get(reverse("meso:roster")).content.decode()


def test_the_report_passes_csrf_checks():
    client = Client(enforce_csrf_checks=True)
    client.get(ENTER, follow=True)
    token = client.cookies["csrftoken"].value
    response = client.post(reverse("meso:demo_opened"), headers={"x-csrftoken": token})
    assert response.status_code == 204


def test_without_javascript_the_next_page_counts(client, demo_user):
    client.get(reverse("meso:roster"))
    client.get(reverse("meso:designer"))
    assert _hours_left(demo_user) == 48


def test_reloading_the_first_page_counts(client, demo_user):
    client.get(reverse("meso:roster"))
    client.get(reverse("meso:roster"))
    assert _hours_left(demo_user) == 48


def test_a_demo_nobody_opened_is_removed_early_with_its_athletes(client, demo_user):
    client.get(reverse("meso:roster"))
    now = timezone.now() + timezone.timedelta(hours=3)
    assert sandbox.expire_sandboxes(now=now) == 1
    assert not User.objects.exists()


def test_an_opened_demo_outlives_the_early_sweep(client, demo_user):
    client.get(reverse("meso:roster"))
    client.post(reverse("meso:demo_opened"))
    now = timezone.now() + timezone.timedelta(hours=3)
    assert sandbox.expire_sandboxes(now=now) == 0


def test_a_lapsed_demo_is_not_revived(demo_user):
    lapsed = timezone.now() - timezone.timedelta(minutes=1)
    SandboxSession.objects.update(expires_at=lapsed)
    sandbox.mark_opened(demo_user)
    assert SandboxSession.objects.get().expires_at == lapsed


# --- What it may not do -------------------------------------------------------


def test_a_demo_cannot_become_an_ordinary_account(client, demo_user, mailoutbox):
    address = demo_user.email
    client.post(
        reverse("account_email"), {"action_add": "", "email": "person@example.com"}
    )
    client.post(
        reverse("account_set_password"),
        {"password1": PASSWORD, "password2": PASSWORD},
    )

    demo_user.refresh_from_db()
    assert mailoutbox == []
    assert not EmailAddress.objects.exists()
    assert demo_user.email == address
    assert not demo_user.has_usable_password()


def _account_views():
    """Every named, argument-free page under /accounts/."""

    def walk(patterns):
        for item in patterns:
            if isinstance(item, URLPattern):
                if item.name and not item.pattern.converters:
                    yield item.name
            elif not item.namespace:
                yield from walk(item.url_patterns)

    names = set()
    for name in walk(get_resolver().url_patterns):
        try:
            if reverse(name).startswith("/accounts/"):
                names.add(name)
        except Exception:  # noqa: BLE001, S112 - takes arguments
            continue
    return names


def test_every_other_account_page_is_refused(client, demo_user):
    refused = _account_views() - OPEN_ACCOUNT_VIEWS
    assert {
        "account_email",
        "account_change_password",
        "account_set_password",
        "account_reauthenticate",
        "mfa_index",
        "mfa_add_webauthn",
        "mfa_generate_recovery_codes",
        "socialaccount_connections",
    } <= refused
    for name in sorted(refused):
        for method in (client.get, client.post):
            response = method(reverse(name))
            assert response.status_code == 302, name
            assert response.url == reverse("meso:roster"), name
    page = client.get(reverse("meso:roster")).content.decode()
    assert escape(NEEDS_ACCOUNT) in page


def test_a_real_account_still_reaches_its_settings(real_client):
    for name in ("account_email", "mfa_index", "socialaccount_connections"):
        assert real_client.get(reverse(name)).status_code == 200


def test_a_demo_visitor_can_leave_and_sign_up(client, demo_user):
    response = client.get(reverse("meso:sandbox_signup"), follow=True)
    assert response.status_code == 200
    assert response.redirect_chain[-1][0].startswith(reverse("account_signup"))


def _social_callback(rf, user, process):
    request = rf.get("/accounts/google/login/callback/")
    SessionMiddleware(lambda r: None).process_request(request)
    MessageMiddleware(lambda r: None).process_request(request)
    request.user = user
    login = SocialLogin(
        user=User(email="person@example.com"),
        account=SocialAccount(provider="google", uid="1"),
    )
    login.state = {"process": process}
    from allauth.socialaccount.internal.flows.login import complete_login

    with (
        mock.patch("store_project.users.google_link.handle_existing_account"),
        mock.patch("allauth.socialaccount.internal.flows.login.connect") as connect,
        mock.patch(
            "allauth.socialaccount.internal.flows.login._authenticate"
        ) as authenticate,
    ):
        response = complete_login(request, login)
    return response, connect.called, authenticate.called


def test_a_demo_cannot_connect_a_google_login(rf, demo_user):
    response, connected, _ = _social_callback(rf, demo_user, AuthProcess.CONNECT)
    assert not connected
    assert response.url == reverse("meso:roster")


def test_google_sign_in_from_a_demo_and_connecting_a_real_account_still_work(
    rf, demo_user
):
    assert _social_callback(rf, demo_user, AuthProcess.LOGIN)[2]
    assert _social_callback(rf, UserFactory(), AuthProcess.CONNECT)[1]


def test_a_demo_cannot_start_a_checkout(client, demo_user):
    program = ProgramFactory()
    with (
        mock.patch("store_project.payments.views.stripe") as stripe,
        mock.patch(
            "store_project.payments.views.stripe_customer_get_or_create"
        ) as customer,
    ):
        response = client.get(
            reverse("payments:stripe_create_checkout_session"),
            {"productType": "program", "productSlug": program.slug},
        )
    assert response.status_code == 403
    assert response.json() == {"error": NEEDS_ACCOUNT}
    assert not customer.called
    assert not stripe.checkout.Session.create.called


def test_a_demo_cannot_post_a_public_score(client, demo_user, real_client):
    challenge = Challenge.objects.create(name="Row", slug="row", description="Row.")
    url = reverse("challenges:challenge_detail", kwargs={"slug": challenge.slug})
    score = {"time_score": "00:05:00", "notes": ""}

    assert client.get(url).status_code == 200
    assert client.post(url, score).status_code == 403
    assert not challenge.records.exists()

    assert real_client.post(url, score).status_code != 403
