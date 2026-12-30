"""Demo accounts: what starts one, how long it lasts and what it may not do."""

from unittest import mock

import pytest
from allauth.account.models import EmailAddress
from allauth.socialaccount.forms import SignupForm as SocialSignupForm
from allauth.socialaccount.internal.flows.login import complete_login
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
from store_project.meso.models import CoachSubscription
from store_project.meso.models import PushSubscription
from store_project.meso.models import SandboxSession
from store_project.products.factories import ProgramFactory
from store_project.users.adapters import RESERVED_ADDRESS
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
        CHROME + " ExampleBot/1.0",
        "Examplebot-Link 1.0 (+https://example.com/robots)",
        "Mozilla/5.0 (compatible; Bytespider; spider-feedback@example.com)",
    ],
)
def test_a_client_that_says_it_is_automated_gets_the_landing_page(client, agent):
    response = client.get(ENTER, headers={"user-agent": agent}, follow=True)

    assert response.redirect_chain == [
        (reverse("meso:roster") + "?demo=automated", 302)
    ]
    assert "Start the demo anyway" in response.content.decode()
    assert not response.wsgi_request.user.is_authenticated
    assert not User.objects.exists()


@pytest.mark.parametrize(
    "agent",
    [
        CHROME,
        "",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1",
        # In-app browsers, and phones with "bot" or "spider" in the name.
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Mobile/15E148 [FBAN/FBIOS;FBAV/500.0]",
        "Mozilla/5.0 (Linux; Android 13; CUBOT_X70) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/140.0.0.0 Mobile Safari/537.36",
        "Mozilla/5.0 (Linux; Android 13; CUBOT) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/140.0.0.0 Mobile Safari/537.36",
        "Mozilla/5.0 (Linux; Android 13; ROBOT Spider 5 Build/TP1A) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Linux; Android 13; Talbott X1) AppleWebKit/537.36 "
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
    assert response["Cache-Control"] == "no-store"
    assert not User.objects.exists()

    # The real click that follows is unaffected.
    client.get(ENTER, headers={"sec-fetch-mode": "navigate"})
    assert SandboxSession.objects.count() == 1


def test_a_person_taken_for_a_robot_can_still_start():
    client = Client(
        enforce_csrf_checks=True, headers={"user-agent": "ExampleBrowserBot/1.0"}
    )
    client.get(ENTER, follow=True)
    assert client.post(ENTER).status_code == 403  # needs the page's own form
    assert not User.objects.exists()

    token = client.cookies["csrftoken"].value
    response = client.post(ENTER, {"csrfmiddlewaretoken": token}, follow=True)

    assert response.status_code == 200
    assert SandboxSession.objects.count() == 1
    assert "Start the demo anyway" not in response.content.decode()


def _press_start_anyway():
    return Client(headers={"user-agent": "ExampleBot/1.0"}).post(ENTER, follow=True)


def test_starting_anyway_still_counts_against_the_address(settings):
    settings.MESO_SANDBOX_PER_IP_PER_HOUR = 2
    for _ in range(2):
        _press_start_anyway()
    response = _press_start_anyway()

    assert SandboxSession.objects.count() == 2
    assert "demo is busy" in response.content.decode()


def test_starting_anyway_still_respects_the_total(settings):
    settings.MESO_SANDBOX_MAX_CONCURRENT = 1
    _press_start_anyway()
    response = _press_start_anyway()

    assert SandboxSession.objects.count() == 1
    assert "demo is busy" in response.content.decode()


def test_only_the_marked_landing_page_is_noindex(client):
    url = reverse("meso:roster")
    assert client.get(f"{url}?demo=automated")["X-Robots-Tag"] == "noindex"
    assert "X-Robots-Tag" not in client.get(url)


ANDROID = (
    "Mozilla/5.0 (Linux; Android 13; %s) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Mobile Safari/537.36"
)


@pytest.mark.parametrize(
    ("agent", "automated"),
    [
        ("Mozilla/5.0 (compatible; Googlebot/2.1; +http://google.com/bot.html)", True),
        (
            "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; "
            "bingbot/2.0) Chrome/140.0.0.0 Safari/537.36",
            True,
        ),
        ("Mozilla/5.0 (compatible; YandexBot/3.0)", True),
        ("Mozilla/5.0 (compatible; Baiduspider/2.0)", True),
        ("Mozilla/5.0 (compatible; AhrefsBot/7.0)", True),
        ("Mozilla/5.0 (compatible; SemrushBot/7~bl)", True),
        ("Mozilla/5.0 (compatible; MJ12bot/v1.4.8)", True),
        ("Mozilla/5.0 (compatible; DotBot/1.2)", True),
        ("Mozilla/5.0 (compatible; Yahoo! Slurp)", True),
        ("Mozilla/5.0 AppleWebKit/537.36 (compatible; GPTBot/1.2)", True),
        ("Mozilla/5.0 AppleWebKit/537.36 (compatible; ClaudeBot/1.0)", True),
        ("CCBot/2.0 (https://commoncrawl.org/faq/)", True),
        ("Googlebot-Image/1.0", True),
        ("Twitterbot/1.0", True),
        ("TelegramBot (like TwitterBot)", True),
        ("Slackbot-LinkExpanding 1.0", True),
        ("Mozilla/5.0 (compatible; Discordbot/2.0)", True),
        ("LinkedInBot/1.0 (compatible; Mozilla/5.0)", True),
        (ANDROID % "Pixel 5" + " (compatible; Googlebot/2.1)", True),
        (ANDROID % "K" + " Applebot/0.1", True),
        ("meta-externalagent/1.1", True),
        (CHROME, False),
        (CHROME + " Edg/140.0.0.0", False),
        ("Mozilla/5.0 (Windows NT 10.0; rv:140.0) Gecko/20100101 Firefox/140.0", False),
        ("Mozilla/5.0 (compatible; MSIE 10.0; Windows NT 6.2)", False),
        (ANDROID % "SM-S931B", False),
        (ANDROID % "Pixel 9 Build/AP3A", False),
        (ANDROID % "CUBOT", False),
        (ANDROID % "CUBOT X70 Build/TP1A", False),
        (ANDROID % "TALBOT/1", False),
        (ANDROID % "TALBOT/1 Build/TP1A; wv", False),
    ],
)
def test_which_agents_count_as_automated(rf, agent, automated):
    request = rf.get(ENTER, headers={"user-agent": agent})
    assert sandbox.is_automated(request) is automated


def test_the_landing_page_normally_says_nothing_about_robots(client):
    page = client.get(reverse("meso:roster")).content.decode()
    assert "Start the demo anyway" not in page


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
    assert client.post(url, score).url == reverse("meso:roster")
    assert not challenge.records.exists()

    real_client.post(url, score)
    assert challenge.records.count() == 1


def test_a_demo_cannot_ask_for_a_password_reset(client, demo_user, mailoutbox):
    url = reverse("account_reset_password")
    assert client.post(url, {"email": demo_user.email}).url == reverse("meso:roster")
    assert mailoutbox == []


def _refused_address(response):
    assert response.status_code == 200
    assert RESERVED_ADDRESS in response.context["form"].errors["email"]
    return True


def test_nobody_can_have_a_reset_mailed_to_a_demo_address(demo_user, mailoutbox):
    athlete = User.objects.get(name__startswith="Maya")
    for email in (demo_user.email, athlete.email, "nobody@sandbox.invalid"):
        response = Client().post(reverse("account_reset_password"), {"email": email})
        assert _refused_address(response)
    assert mailoutbox == []


def test_nobody_can_sign_up_with_a_demo_address(client, mailoutbox):
    with mock.patch(
        "store_project.users.signup.turnstile.verify",
        return_value=mock.Mock(success=True),
    ):
        response = client.post(
            reverse("account_signup"),
            {"email": "person@sandbox.invalid", "password1": PASSWORD, "name": "P"},
        )
    assert _refused_address(response)
    assert not User.objects.exists()
    assert mailoutbox == []


@pytest.mark.parametrize(
    "email",
    ["me@sandbox.invalid", "ME@Sandbox.Invalid", "maya@abc123.demo.invalid"],
)
def test_a_real_account_cannot_switch_to_a_demo_address(client, mailoutbox, email):
    user = UserFactory()
    client.force_login(user)
    before = user.email

    response = client.post(reverse("account_email"), {"action_add": "", "email": email})

    assert _refused_address(response)
    assert not EmailAddress.objects.filter(email__iexact=email).exists()
    assert mailoutbox == []
    user.refresh_from_db()
    assert user.email == before
    assert not sandbox.is_sandbox(user)


def test_a_real_account_can_still_add_an_ordinary_address(real_client, mailoutbox):
    real_client.post(
        reverse("account_email"), {"action_add": "", "email": "new@example.com"}
    )
    assert EmailAddress.objects.filter(email="new@example.com").exists()
    assert len(mailoutbox) == 1


def test_profile_edits_do_not_take_an_address(client):
    user = UserFactory()
    client.force_login(user)
    for name in ("users:update", "meso:settings"):
        client.post(reverse(name), {"name": "New", "email": "me@sandbox.invalid"})
    before = user.email
    user.refresh_from_db()
    assert user.email == before


def test_the_google_sign_up_form_refuses_a_demo_address():
    login = SocialLogin(user=User(), account=SocialAccount(provider="google", uid="1"))
    form = SocialSignupForm(
        {"email": "me@sandbox.invalid", "name": ""}, sociallogin=login
    )
    assert not form.is_valid()
    assert RESERVED_ADDRESS in form.errors["email"]


def test_a_demo_cannot_use_a_google_token(client, demo_user):
    with mock.patch(
        "allauth.socialaccount.providers.google.views.LoginByTokenView.post"
    ) as post:
        response = client.post(reverse("google_login_by_token"), {"credential": "x"})
    assert response.url == reverse("meso:roster")
    assert not post.called


def test_a_demo_cannot_store_a_push_subscription(client, demo_user, settings):
    settings.MESO_VAPID_PUBLIC_KEY = "public"
    settings.MESO_VAPID_PRIVATE_KEY = "private"
    body = {
        "endpoint": "https://fcm.googleapis.com/fcm/send/x",
        "keys": {"p256dh": "p", "auth": "a"},
    }
    url = reverse("meso:push_subscribe")

    response = client.post(url, body, content_type="application/json")

    assert response.status_code == 403
    assert response.json() == {"error": NEEDS_ACCOUNT}
    assert not PushSubscription.objects.exists()
    page = client.get(reverse("meso:athlete_home")).content.decode()
    assert 'data-push-enabled="0"' in page
    assert "meso-vapid-key" not in page


def test_a_real_account_can_store_a_push_subscription(real_client):
    body = {
        "endpoint": "https://fcm.googleapis.com/fcm/send/x",
        "keys": {"p256dh": "p", "auth": "a"},
    }
    real_client.post(
        reverse("meso:push_subscribe"), body, content_type="application/json"
    )
    assert PushSubscription.objects.count() == 1


@pytest.fixture
def connector(settings):
    settings.MESO_MCP_ENABLED = True
    settings.MESO_MCP_ALLOWED_EMAILS = ["*"]


def test_a_demo_cannot_use_the_connector_pages(client, demo_user, connector):
    assert client.get(reverse("oauth2_provider:authorize")).status_code == 403
    assert client.post(reverse("oauth2_provider:authorize")).status_code == 403
    apps = reverse("meso_connector:connected_apps")
    assert client.get(apps).url == reverse("meso:roster")
    revoke = reverse("meso_connector:connected_app_revoke", args=["x"])
    assert client.post(revoke).url == reverse("meso:roster")
    assert apps not in client.get(reverse("meso:settings")).content.decode()


def test_a_real_account_can_use_the_connector_pages(real_client, connector):
    assert real_client.get(reverse("meso_connector:connected_apps")).status_code == 200
    page = real_client.get(reverse("oauth2_provider:authorize"))
    assert "not enabled for your account" not in page.content.decode().lower()


def test_connector_pages_stay_not_found_while_it_is_off(client, demo_user, settings):
    settings.MESO_MCP_ENABLED = False
    assert client.get(reverse("meso_connector:connected_apps")).status_code == 404


def test_a_demo_visitor_can_use_the_contact_form(client, demo_user):
    url = reverse("pages:contact")
    assert client.get(url).status_code == 200
    with (
        mock.patch(
            "store_project.pages.views.turnstile.verify",
            return_value=mock.Mock(success=True),
        ),
        mock.patch("store_project.pages.views.send_contact_emails") as send,
    ):
        response = client.post(
            url,
            {"subject": "Hi", "message": "A question", "user_email": "p@example.com"},
        )
    assert response.status_code == 200
    assert send.called


def test_a_demo_cannot_start_a_trial_by_becoming_a_coach_again(client, demo_user):
    client.post(reverse("meso:start_coaching"), {"plan": "trial"})
    assert not CoachSubscription.objects.exists()


def test_a_demo_can_still_search_exercises(client, demo_user):
    assert client.post(reverse("exercises:search")).status_code == 200


def test_a_session_that_outlives_its_marker_row_is_still_a_demo(client, demo_user):
    SandboxSession.objects.all().delete()

    assert sandbox.is_sandbox(demo_user)
    assert client.get(reverse("account_email")).url == reverse("meso:roster")
    assert client.get(reverse("meso:roster")).context["is_sandbox"]
