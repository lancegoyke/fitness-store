"""Per-visitor limits as production applies them: behind Caddy, via X-Real-IP."""

from datetime import timedelta
from unittest import mock

import pytest
from allauth.account.adapter import get_adapter
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.test import Client
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone
from oauth2_provider.models import get_access_token_model
from store_project.admin_honeypot.models import LoginAttempt
from store_project.meso.models import CoachInvite
from store_project.meso.models import SandboxSession
from store_project.meso.tests.test_connector_oauth import mint
from store_project.meso.tests.test_connector_oauth import register
from store_project.ratelimit import address_over_limit
from store_project.ratelimit import client_ip
from store_project.users.factories import UserFactory

pytestmark = pytest.mark.django_db

CADDY = "172.18.0.2"
VISITOR = "203.0.113.7"
OTHER = "203.0.113.8"


@pytest.fixture(autouse=True)
def behind_caddy(settings):
    settings.ALLAUTH_TRUSTED_CLIENT_IP_HEADER = "X-Real-IP"
    cache.clear()
    yield
    cache.clear()


def headers(visitor=None, spoof=None):
    """What reaches the app: Caddy's peer address plus the header it sets."""
    out = {"REMOTE_ADDR": CADDY}
    if visitor:
        out["HTTP_X_REAL_IP"] = visitor
    if spoof:
        for name in ("X_FORWARDED_FOR", "FORWARDED", "CF_CONNECTING_IP"):
            out[f"HTTP_{name}"] = spoof
    return out


def post(url, data, visitor=None, spoof=None, client=None):
    client = client or Client()
    return client.post(url, data, **headers(visitor, spoof))


# --- the address ---------------------------------------------------------------


def request_with(**meta):
    return RequestFactory().get("/", **{"REMOTE_ADDR": CADDY, **meta})


def test_only_the_trusted_header_is_read():
    request = RequestFactory().get("/", **headers(VISITOR, spoof="198.51.100.1"))
    assert client_ip(request) == VISITOR


UNUSABLE = [None, "", "junk", "203.0.113.7, 203.0.113.8"]


@pytest.mark.parametrize(
    "value", [*UNUSABLE, VISITOR, f"{VISITOR}:4711", f" {VISITOR} ", "[2001:db8::1]:80"]
)
def test_the_address_is_the_one_allauth_counts(value):
    meta = {} if value is None else {"HTTP_X_REAL_IP": value}
    request = request_with(HTTP_X_FORWARDED_FOR="198.51.100.1", **meta)
    try:
        expected = get_adapter().get_client_ip(request)
    except PermissionDenied:
        expected = None
    assert client_ip(request) == expected
    assert (expected is None) == (value in UNUSABLE)


def test_the_header_is_ignored_where_no_proxy_is_trusted(settings):
    del settings.ALLAUTH_TRUSTED_CLIENT_IP_HEADER
    assert client_ip(request_with(HTTP_X_REAL_IP=VISITOR)) == CADDY


def test_ipv6_counts_per_64_and_mapped_ipv4_counts_per_address():
    def over(ip):
        return address_over_limit(
            request_with(HTTP_X_REAL_IP=ip), "t", 1, 60, fail_closed=True
        )

    assert [over("2001:db8:1:1::1"), over("2001:db8:1:1::2")] == [False, True]
    assert over("2001:db8:1:2::1") is False
    assert [over("::ffff:192.0.2.1"), over("::ffff:192.0.2.2")] == [False, False]
    assert over("192.0.2.1") is True


# --- allauth: each form counts the visitor, not Caddy and not spoofed headers ----

LOGIN = {"login": "nobody@example.com", "password": "wrong"}


@pytest.mark.parametrize(
    "action, name, data, accepted",
    [
        ("login", "account_login", LOGIN, 200),
        ("signup", "account_signup", {"email": "bad"}, 200),
        ("reset_password", "account_reset_password", {"email": "a@example.com"}, 302),
    ],
)
def test_allauth_forms_count_each_visitor(settings, action, name, data, accepted):
    settings.ACCOUNT_RATE_LIMITS = {action: "2/m/ip"}
    url = reverse(name)
    codes = [post(url, data, VISITOR, spoof=f"198.51.100.{n}") for n in range(3)]
    assert [r.status_code for r in codes] == [accepted, accepted, 429]
    assert post(url, data, OTHER).status_code == accepted


def test_passkey_login_counts_each_visitor(settings):
    settings.MFA_RATE_LIMITS = {"webauthn_login": "2/m/ip"}
    url = reverse("mfa_login_webauthn")
    codes = [
        post(url, {}, VISITOR, spoof=f"198.51.100.{n}").status_code for n in range(3)
    ]
    assert codes == [302, 302, 429]
    assert post(url, {}, OTHER).status_code == 302


def test_failed_logins_from_one_visitor_do_not_lock_out_another():
    """Production's own numbers: 9 failures per address in 10 minutes."""
    user = UserFactory(email="real@example.com")
    user.set_password("correct-horse")
    user.save()
    good = {"login": "real@example.com", "password": "correct-horse"}
    url = reverse("account_login")
    for n in range(9):
        post(url, {"login": f"guess{n}@example.com", "password": "x"}, VISITOR)
    blocked = post(url, good, VISITOR)
    assert blocked.status_code == 200
    assert "Too many failed login attempts" in blocked.content.decode()
    assert post(url, good, OTHER).status_code == 302


def test_without_the_header_forms_are_refused_but_pages_load():
    assert post(reverse("account_login"), LOGIN).status_code == 403
    for path in ("/", reverse("account_login"), reverse("account_signup")):
        assert Client().get(path, REMOTE_ADDR="127.0.0.1").status_code == 200


def test_the_admin_login_never_checks_a_password():
    data = {"username": "admin", "password": "x"}
    response = post("/backside/login/", data, VISITOR)
    assert response.status_code == 302
    assert response["Location"].startswith(reverse("account_login"))


def test_the_honeypot_records_the_visitor():
    data = {"username": "admin", "password": "x"}
    post(reverse("admin_honeypot:login"), data, VISITOR, spoof="198.51.100.1")
    assert LoginAttempt.objects.get().ip_address == VISITOR


# --- connector: refusals are counted and logged, never blocked ------------------------


@pytest.fixture
def warnings(settings):
    settings.MESO_MCP_ENABLED = True
    settings.MESO_MCP_ALLOWED_EMAILS = ["*"]
    settings.MESO_MCP_REFUSALS_LOGGED_PER_MINUTE = 2
    with mock.patch("store_project.ratelimit.logger.warning") as warning:
        yield warning


def from_address(visitor):
    return Client(**headers(visitor))


def refuse(what, visitor, times):
    """Send ``times`` requests with a bad credential; return the statuses."""
    client = from_address(visitor)
    if what == "bearer":
        bad = {"HTTP_AUTHORIZATION": "Bearer nope"}
        return [client.post("/meso/mcp", **bad).status_code for _ in range(times)]
    url = reverse(
        "oauth2_provider:" + {"token": "token", "revoke": "revoke-token"}[what]
    )
    data = {"grant_type": "refresh_token", "refresh_token": "x", "token": "x"}
    return [client.post(url, data).status_code for _ in range(times)]


def ping(client, access_token):
    return client.post(
        "/meso/mcp",
        '{"jsonrpc": "2.0", "id": 1, "method": "ping"}',
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {access_token}",
    )


@pytest.mark.parametrize("what", ["token", "revoke", "bearer"])
def test_a_flood_of_refusals_is_logged_once_per_address(warnings, what):
    assert 429 not in refuse(what, VISITOR, 5)
    assert warnings.call_count == 1
    assert warnings.call_args.args[1] == f"meso:mcp:refused:{what}:{VISITOR}"
    refuse(what, OTHER, 2)
    assert warnings.call_count == 1


def test_a_flood_never_affects_a_real_coach_at_the_same_address(warnings):
    app = register(from_address(VISITOR)).json()
    app, tokens = mint(UserFactory(), app=app)
    for what in ("token", "revoke", "bearer"):
        refuse(what, VISITOR, 5)
    assert warnings.call_count == 3

    client = from_address(VISITOR)
    assert ping(client, tokens["access_token"]).status_code == 200
    refreshed = client.post(
        reverse("oauth2_provider:token"),
        {
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": app["client_id"],
        },
    )
    assert refreshed.status_code == 200
    fresh = refreshed.json()["access_token"]
    assert ping(client, fresh).status_code == 200

    # An expired token still gets the challenge that makes Claude refresh.
    get_access_token_model().objects.update(
        expires=timezone.now() - timedelta(minutes=1)
    )
    expired = ping(client, fresh)
    assert expired.status_code == 401
    assert 'error="invalid_token"' in expired["WWW-Authenticate"]

    revoked = client.post(
        reverse("oauth2_provider:revoke-token"),
        {"token": fresh, "client_id": app["client_id"]},
    )
    assert revoked.status_code == 200


def test_requests_without_a_token_are_not_counted(warnings):
    client = from_address(VISITOR)
    assert [client.post("/meso/mcp").status_code for _ in range(5)] == [401] * 5
    warnings.assert_not_called()


def test_a_broken_cache_does_not_fail_the_request(warnings):
    with mock.patch.object(cache, "add", side_effect=OSError("down")):
        assert refuse("bearer", VISITOR, 1) == [401]


# --- mail to other people ----------------------------------------------------------


def test_contact_form_counts_each_visitor(settings):
    settings.CONTACT_PER_IP_PER_HOUR = 2
    data = {"subject": "Hi", "message": "Hello", "user_email": "a@example.com"}
    data["cf-turnstile-response"] = "token"
    url = reverse("pages:contact")
    codes = [
        post(url, data, VISITOR, spoof=f"198.51.100.{n}").status_code for n in range(3)
    ]
    assert codes == [200, 200, 429]
    sent = len(mail.outbox)
    assert sent == 4
    assert post(url, data, OTHER).status_code == 200


def test_invites_and_resends_share_one_budget_per_account(
    settings, django_capture_on_commit_callbacks
):
    settings.MESO_INVITE_EMAILS_PER_USER_PER_HOUR = 2

    def sends(coach, url, data=None):
        client = Client()
        client.force_login(coach)
        before = len(mail.outbox)
        with django_capture_on_commit_callbacks(execute=True):
            assert post(url, data or {}, VISITOR, client=client).status_code == 302
        return len(mail.outbox) - before

    coach, other = UserFactory(), UserFactory()
    invite = reverse("meso:coach_invite")
    assert sends(coach, invite, {"email": "one@example.com"}) == 1
    token = CoachInvite.objects.get().token
    resend = reverse("meso:coach_invite_resend", kwargs={"token": token})
    assert sends(coach, resend) == 1
    token = CoachInvite.objects.get().token
    resend = reverse("meso:coach_invite_resend", kwargs={"token": token})
    assert sends(coach, resend) == 0
    assert sends(coach, invite, {"email": "two@example.com"}) == 0
    assert not CoachInvite.objects.filter(email="two@example.com").exists()
    assert sends(other, invite, {"email": "two@example.com"}) == 1


def test_coach_requests_are_limited(settings):
    settings.MESO_INVITE_EMAILS_PER_USER_PER_HOUR = 0
    client = Client()
    client.force_login(UserFactory())
    url = reverse("meso:athlete_request_coach")
    page = client.post(
        url, {"email": "coach@example.com"}, follow=True, **headers(VISITOR)
    )
    assert "sent a lot of invites" in page.content.decode()


# --- when a limiter cannot count: no usable address, or a failing cache ---------------

CONTACT = {
    "subject": "Hi",
    "message": "Hello",
    "user_email": "a@example.com",
    "cf-turnstile-response": "token",
}


@pytest.fixture(params=["empty header", "no header", "junk header", "cache down"])
def uncountable(request, settings):
    """Request headers for a visitor nobody can count."""
    settings.MESO_MCP_ENABLED = True
    if request.param == "cache down":
        down = mock.Mock(side_effect=OSError("OOM command not allowed"))
        with mock.patch.multiple(cache, add=down, incr=down):
            yield headers(VISITOR)
        return
    value = {"empty header": "", "no header": None, "junk header": "junk"}
    extra = value[request.param]
    yield headers() if extra is None else {**headers(), "HTTP_X_REAL_IP": extra}


def test_contact_form_still_sends(uncountable, settings):
    settings.CONTACT_PER_IP_PER_HOUR = 1
    url = reverse("pages:contact")
    codes = [Client().post(url, CONTACT, **uncountable).status_code for _ in range(3)]
    assert codes == [200] * 3
    assert len(mail.outbox) == 6


def test_demo_is_busy(uncountable):
    response = Client().get(reverse("meso:sandbox_enter"), **uncountable)
    assert response.status_code == 302
    assert not SandboxSession.objects.exists()


def test_client_registration_is_refused_not_an_error(uncountable):
    assert register(Client(**uncountable)).status_code == 429


def test_uncountable_requests_do_not_use_up_a_shared_budget(settings):
    settings.MESO_MCP_ENABLED = True
    settings.MESO_MCP_DCR_PER_IP_PER_HOUR = 1
    for _ in range(3):
        register(Client(**headers()))
    assert register(Client(**headers(CADDY))).status_code == 201


def test_invites_still_send_when_the_cache_is_down(django_capture_on_commit_callbacks):
    client = Client()
    client.force_login(UserFactory())
    down = mock.Mock(side_effect=OSError("OOM command not allowed"))
    with (
        mock.patch.multiple(cache, add=down, incr=down),
        django_capture_on_commit_callbacks(execute=True),
    ):
        url = reverse("meso:coach_invite")
        response = post(url, {"email": "one@example.com"}, VISITOR, client=client)
    assert response.status_code == 302
    assert len(mail.outbox) == 1


# --- client registration ---------------------------------------------------------------


def test_malformed_registrations_do_not_use_up_the_budget(settings):
    settings.MESO_MCP_ENABLED = True
    settings.MESO_MCP_DCR_PER_IP_PER_HOUR = 1
    client = from_address(VISITOR)
    bad = [register(client, redirect_uris=["https://evil.example/cb"]) for _ in "123"]
    assert [r.status_code for r in bad] == [400] * 3
    assert register(client).status_code == 201
    assert register(client).status_code == 429
