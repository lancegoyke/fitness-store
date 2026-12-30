"""The email-and-password sign-up form's checks (store_project.users.signup)."""

from datetime import timedelta
from unittest import mock

import pytest
import requests
from allauth.account.adapter import get_adapter as get_account_adapter
from allauth.account.models import EmailAddress
from allauth.core import context
from allauth.socialaccount.adapter import get_adapter as get_social_adapter
from allauth.socialaccount.helpers import complete_social_login
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.core import mail
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from store_project.pages import turnstile
from store_project.users import signup
from store_project.users.factories import UserFactory

User = get_user_model()
pytestmark = pytest.mark.django_db

PASSWORD = "safe password 123"
TOKEN = "a-token"
EMAIL_TAKEN = str(get_account_adapter().error_messages["email_taken"])


def _siteverify(payload):
    response = mock.Mock()
    response.json.return_value = payload
    return mock.patch.object(turnstile.requests, "post", return_value=response)


def _pass(action="signup"):
    return _siteverify({"success": True, "hostname": "testserver", "action": action})


def _signup(email, *, token=TOKEN, client=None, **extra):
    data = {"email": email, "password1": PASSWORD, **extra}
    if token is not None:
        data[turnstile.TOKEN_FIELD] = token
    return (client or Client()).post(reverse("account_signup"), data)


def _errors(response):
    form = response.context["form"]
    return [str(e) for errors in form.errors.values() for e in errors]


@pytest.fixture(autouse=True)
def _clear_rate_limits():
    cache.clear()
    yield
    cache.clear()


# --- the ordinary path ---------------------------------------------------------


def test_an_ordinary_address_signs_up():
    with _pass() as post:
        response = _signup("Maya@Example.com")

    assert response.status_code == 302
    assert User.objects.filter(email="maya@example.com").exists()
    assert post.call_args.kwargs["data"]["response"] == TOKEN


def test_a_plus_address_that_is_new_signs_up_and_is_stored_as_typed():
    UserFactory(email="anna@example.com")  # a different mailbox: "anna", not "ann"
    with _pass():
        response = _signup("ann+shop@example.com")

    assert response.status_code == 302
    assert User.objects.filter(email="ann+shop@example.com").exists()


def test_the_page_carries_the_sign_up_widget(settings):
    settings.TURNSTILE_SITE_KEY = "site-key-123"
    body = Client().get(reverse("account_signup")).content.decode()

    assert 'class="cf-turnstile"' in body
    assert 'data-sitekey="site-key-123"' in body
    assert 'data-action="signup"' in body
    assert "https://challenges.cloudflare.com/turnstile/v0/api.js" in body


# --- Turnstile -----------------------------------------------------------------


def _assert_refused(response, message_part):
    assert response.status_code == 200
    assert not User.objects.exists()
    assert not EmailAddress.objects.exists()
    assert mail.outbox == []
    assert any(message_part in e for e in response.context["form"].non_field_errors())


def test_a_missing_token_creates_nothing_and_sends_nothing():
    with _pass() as post:
        response = _signup("maya@example.com", token=None)

    _assert_refused(response, "The bot check didn't pass")
    post.assert_not_called()


def test_a_failed_check_creates_nothing_and_sends_nothing():
    with _siteverify({"success": False, "error-codes": ["invalid-input-response"]}):
        response = _signup("maya@example.com")

    _assert_refused(response, "The bot check didn't pass")


def test_an_unreachable_cloudflare_fails_closed_with_a_way_forward():
    with mock.patch.object(
        turnstile.requests, "post", side_effect=requests.ConnectionError
    ):
        response = _signup("maya@example.com")

    _assert_refused(response, "temporarily unavailable")
    assert "sign up with Google" in response.content.decode()


def test_no_configured_secret_fails_closed_without_calling_out(settings):
    settings.TURNSTILE_SECRET_KEY = ""
    with _pass() as post:
        response = _signup("maya@example.com")

    _assert_refused(response, "isn't working right now")
    post.assert_not_called()


def test_a_token_solved_on_the_contact_form_is_refused():
    with _pass(action="contact"):
        response = _signup("maya@example.com")

    _assert_refused(response, "The bot check didn't pass")


def test_a_token_solved_on_the_sign_up_form_is_refused_by_the_contact_form():
    with _pass(action="signup"):
        result = turnstile.verify(TOKEN)

    assert result.error_codes == [turnstile.ACTION_MISMATCH]


def test_a_token_solved_on_another_site_is_refused():
    with _siteverify({"success": True, "hostname": "evil.example", "action": "signup"}):
        response = _signup("maya@example.com")

    _assert_refused(response, "The bot check didn't pass")


def test_the_visitor_address_is_sent_to_cloudflare(settings):
    settings.ALLAUTH_TRUSTED_CLIENT_IP_HEADER = "X-Real-IP"
    with _pass() as post:
        Client().post(
            reverse("account_signup"),
            {
                "email": "maya@example.com",
                "password1": PASSWORD,
                turnstile.TOKEN_FIELD: TOKEN,
            },
            REMOTE_ADDR="172.18.0.2",
            HTTP_X_REAL_IP="203.0.113.7",
        )

    assert post.call_args.kwargs["data"]["remoteip"] == "203.0.113.7"


# --- one mailbox, one account --------------------------------------------------


@pytest.mark.parametrize(
    "existing, typed",
    [
        ("annlee@gmail.com", "ann.lee@gmail.com"),
        ("ann.lee@gmail.com", "a.n.n.l.e.e@gmail.com"),
        ("annlee@gmail.com", "annlee@googlemail.com"),
        ("ann.lee@googlemail.com", "AnnLee@Gmail.com"),
        ("annlee@gmail.com", "ann.lee+promo@gmail.com"),
        ("annlee+old@gmail.com", "annlee@gmail.com"),
        ("ann@outlook.com", "ann+shop@outlook.com"),
        ("ann+shop@icloud.com", "ann+other@icloud.com"),
        ("Ann@Fastmail.com", "ann+x@FASTMAIL.com"),
        ("ann+x@proton.me", "ann@proton.me"),
        ("ann@yandex.ru", "ann+y@yandex.ru"),
    ],
)
def test_another_address_of_an_existing_mailbox_is_refused(existing, typed):
    user = UserFactory(email=existing)
    with _pass():
        response = _signup(typed)

    assert response.status_code == 200
    assert _errors(response) == [EMAIL_TAKEN]
    assert list(User.objects.values_list("email", flat=True)) == [existing]
    user.refresh_from_db()
    assert user.email == existing
    assert mail.outbox == []


def test_a_secondary_address_of_an_account_counts_too():
    user = UserFactory(email="main@example.com")
    EmailAddress.objects.create(user=user, email="annlee@gmail.com", verified=False)
    with _pass():
        response = _signup("ann.lee@gmail.com")

    assert _errors(response) == [EMAIL_TAKEN]


def test_the_answer_matches_an_exact_duplicate():
    UserFactory(email="annlee@gmail.com")
    with _pass():
        exact = _signup("annlee@gmail.com")
        variant = _signup("ann.lee@gmail.com")

    assert _errors(exact) == _errors(variant) == [EMAIL_TAKEN]


@pytest.mark.parametrize(
    "existing, typed",
    [
        # Dots are significant outside Gmail.
        ("annlee@example.com", "ann.lee@example.com"),
        # The same local part at another domain.
        ("annlee@gmail.com", "annlee@example.com"),
        # A regex metacharacter in the address is a literal.
        ("aXb@example.com", "a.b@example.com"),
        ("aaab@example.com", "a*b@example.com"),
        ("ab@gmail.com", "a.c@gmail.com"),
        # A longer mailbox name that merely starts the same way.
        ("ann.lee2@gmail.com", "annlee@gmail.com"),
        ("ann@example.com", "an@example.com"),
        # A +tag is a different mailbox at a provider not known to sub-address.
        ("ann@example.com", "ann+shop@example.com"),
        ("ann+shop@example.com", "ann+other@example.com"),
    ],
)
def test_a_different_mailbox_is_not_a_duplicate(existing, typed):
    UserFactory(email=existing)
    with _pass():
        response = _signup(typed)

    assert response.status_code == 302, _errors(response)


@pytest.mark.parametrize(
    "email, expected",
    [
        ("Ann.Lee+Promo@GoogleMail.com", "annlee@gmail.com"),
        ("ann.lee@gmail.com", "annlee@gmail.com"),
        ("ann.lee+x@outlook.com", "ann.lee@outlook.com"),
        ("ann+a+b@icloud.com", "ann@icloud.com"),
        ("+only@outlook.com", "+only@outlook.com"),
        ("ann.lee+x@example.com", "ann.lee+x@example.com"),
        ("Ann@Bücher.de", "ann@xn--bcher-kva.de"),
    ],
)
def test_canonical_email(email, expected):
    assert signup.canonical_email(email) == expected


def test_settings_add_a_sub_addressing_provider(settings):
    UserFactory(email="ann@example.org")
    assert not signup.mailbox_in_use("ann+x@example.org")

    settings.SUBADDRESS_EMAIL_DOMAINS = ["example.org"]
    assert signup.mailbox_in_use("ann+x@example.org")


def test_an_unusual_local_part_is_matched_literally():
    UserFactory(email="o'brien_%{x}@outlook.com")
    assert signup.mailbox_in_use("o'brien_%{x}+news@outlook.com")
    assert not signup.mailbox_in_use("o'brien_x@outlook.com")


def test_an_international_domain_matches_either_spelling():
    UserFactory(email="ann@bücher.de")
    assert signup.mailbox_in_use("ann@xn--bcher-kva.de")
    UserFactory(email="lee@xn--bcher-kva.de")
    assert signup.mailbox_in_use("lee@Bücher.de")


# --- the address checks wait for the bot check ----------------------------------


@pytest.mark.parametrize("email", ["someone@mailinator.com", "ann.lee@gmail.com"])
@pytest.mark.parametrize("token", [None, "bad-token"])
def test_without_a_passing_check_only_the_bot_check_answers(email, token):
    UserFactory(email="annlee@gmail.com")
    failing = {"success": False, "error-codes": ["invalid-input-response"]}
    with (
        _siteverify(failing),
        mock.patch.object(signup, "mailbox_in_use") as in_use,
        mock.patch.object(signup, "is_disposable") as disposable,
    ):
        response = _signup(email, token=token)

    form = response.context["form"]
    assert list(form.errors) == ["__all__"]
    assert "bot check" in form.non_field_errors()[0]
    in_use.assert_not_called()
    disposable.assert_not_called()


def test_a_domain_with_no_ascii_form_is_an_invalid_address_not_an_error():
    with pytest.raises(signup.InvalidAddress):
        signup.is_disposable("a@\U0001f62d.com")
    with pytest.raises(signup.InvalidAddress):
        signup.mailbox_in_use("a@exa mple.com")

    # Should one reach the form, it is a field error, not a server error.
    with (
        _pass(),
        mock.patch.object(
            signup, "is_disposable", side_effect=signup.InvalidAddress("x")
        ),
    ):
        response = _signup("maya@example.com")

    assert response.status_code == 200
    assert _errors(response) == [str(signup.EmailValidator.message)]
    assert not User.objects.exists()


# --- disposable domains --------------------------------------------------------


@pytest.mark.parametrize(
    "email",
    [
        "someone@mailinator.com",
        "someone@inbox.mailinator.com",
        # The Unicode spelling of a listed punycode domain.
        "someone@\u96e8\u4e91.com",
    ],
)
def test_a_listed_throwaway_domain_is_refused_politely(email):
    with _pass():
        response = _signup(email)

    assert response.status_code == 200
    assert _errors(response) == [str(signup.DISPOSABLE_EMAIL_MESSAGE)]
    assert not User.objects.exists()
    assert mail.outbox == []


@pytest.mark.parametrize(
    "email",
    [
        "someone@example.xyz",
        "someone@mail.ru",
        "someone@studio.top",
        "someone@proton.me",
        "someone@outlook.com",
        "someone@icloud.com",
        "someone@xn--80ak6aa92e.com",
    ],
)
def test_an_ordinary_domain_that_looks_unusual_signs_up(email):
    with _pass():
        response = _signup(email)

    assert response.status_code == 302, _errors(response)


def test_settings_add_and_remove_domains(settings):
    settings.SIGNUP_BLOCKED_EMAIL_DOMAINS = ["Throwaway.Example"]
    settings.SIGNUP_ALLOWED_EMAIL_DOMAINS = ["mailinator.com"]

    assert signup.is_disposable("a@throwaway.example")
    assert signup.is_disposable("a@x.throwaway.example")
    assert not signup.is_disposable("a@mailinator.com")
    assert not signup.is_disposable("a@inbox.mailinator.com")


def test_a_bare_top_level_domain_can_never_be_blocked(settings):
    settings.SIGNUP_BLOCKED_EMAIL_DOMAINS = ["com", "xyz"]

    assert not signup.is_disposable("a@example.com")
    assert not signup.is_disposable("a@example.xyz")


# --- the rate limit ------------------------------------------------------------


def test_production_sign_up_limit_counts_each_visitor(settings):
    settings.ALLAUTH_TRUSTED_CLIENT_IP_HEADER = "X-Real-IP"
    assert settings.ACCOUNT_RATE_LIMITS["signup"] == "20/h/ip,60/d/ip"
    # The sign-in limit is unchanged.
    assert settings.ACCOUNT_RATE_LIMITS["login_failed"] == "9/10m/ip,5/5m/key"

    def attempt(visitor, n):
        return Client().post(
            reverse("account_signup"),
            {"email": f"p{n}@example.com", "password1": "x"},
            REMOTE_ADDR="172.18.0.2",
            HTTP_X_REAL_IP=visitor,
            HTTP_X_FORWARDED_FOR=f"198.51.100.{n}",
        )

    codes = [attempt("203.0.113.7", n).status_code for n in range(21)]
    assert codes == [200] * 20 + [429]

    refused = attempt("203.0.113.7", 99).content.decode()
    assert "Too many attempts" in refused
    assert "continue with Google" in refused
    assert reverse("account_login") in refused
    assert attempt("203.0.113.8", 0).status_code == 200


# --- paths that do not go through this form ------------------------------------


def _social_request(rf):
    request = rf.get("/accounts/google/login/callback/")
    SessionMiddleware(lambda r: r).process_request(request)
    request.session.save()
    request.user = AnonymousUser()
    request._messages = FallbackStorage(request)
    return request


# Another spelling of a known mailbox is covered in test_google_link.py.
@pytest.mark.parametrize("email", ["maya@mailinator.com", "ann+x@example.com"])
def test_google_sign_up_skips_the_form_checks(rf, email):
    UserFactory(email="annlee@gmail.com")
    UserFactory(email="ann@example.com")
    request = _social_request(rf)
    provider = get_social_adapter().get_provider(request, "google")
    sociallogin = provider.sociallogin_from_response(
        request,
        {"id": f"google-{email}", "email": email, "email_verified": True},
    )

    with context.request_context(request), _pass() as post:
        complete_social_login(request, sociallogin)

    assert User.objects.filter(email=email).exists()
    post.assert_not_called()


# --- password reset finds the account by mailbox -------------------------------

RESET_LINK = "/accounts/password/reset/key/"


def _reset(email):
    return Client().post(reverse("account_reset_password"), {"email": email})


def _sent():
    """(recipient, is a reset link) for each message sent."""
    return [(m.to, RESET_LINK in m.body) for m in mail.outbox]


@pytest.mark.parametrize("typed", ["ann@outlook.com", "Ann+Other@Outlook.com"])
def test_a_plus_variant_account_is_reset_at_its_own_address(typed):
    with _pass():
        assert _signup("ann+shop@outlook.com").status_code == 302
    mail.outbox.clear()

    response = _reset(typed)

    assert response.status_code == 302
    assert _sent() == [(["ann+shop@outlook.com"], True)]


def test_an_unverified_dotted_variant_cannot_lock_out_the_mailbox_owner():
    squatter = UserFactory(email="v.i.c.t.i.m@gmail.com")
    EmailAddress.objects.create(
        user=squatter, email="v.i.c.t.i.m@gmail.com", primary=True, verified=False
    )
    # The owner is refused at sign-up...
    with _pass():
        assert _errors(_signup("victim@gmail.com")) == [EMAIL_TAKEN]

    # ...and the reset mail reaches their inbox, at the address on file.
    response = _reset("victim@gmail.com")

    assert response.status_code == 302
    assert _sent() == [(["v.i.c.t.i.m@gmail.com"], True)]
    link = next(line for line in mail.outbox[0].body.splitlines() if RESET_LINK in line)
    page = Client().get(link.strip(), follow=True)
    assert page.status_code == 200
    assert "Bad Token" not in page.content.decode()
    assert 'name="password1"' in page.content.decode()


def test_every_account_of_the_mailbox_gets_its_own_mail():
    UserFactory(email="ann+a@icloud.com")
    UserFactory(email="ann+b@icloud.com")

    _reset("ann@icloud.com")

    assert sorted(_sent()) == [
        (["ann+a@icloud.com"], True),
        (["ann+b@icloud.com"], True),
    ]


def test_an_exact_match_is_unchanged():
    UserFactory(email="ann@outlook.com")
    UserFactory(email="ann+x@outlook.com")

    _reset("ann@outlook.com")

    assert _sent() == [(["ann@outlook.com"], True)]


@pytest.mark.parametrize(
    "existing, typed",
    [
        (None, "nobody@example.com"),
        # Not a known sub-addressing provider: a different mailbox.
        ("ann@example.com", "ann+x@example.com"),
        # Inactive accounts are never mailed, as in allauth.
        ("inactive", "ann@outlook.com"),
    ],
)
def test_no_match_behaves_as_before(existing, typed):
    if existing == "inactive":
        UserFactory(email="ann+x@outlook.com", is_active=False)
    elif existing:
        UserFactory(email=existing)
    known = UserFactory(email="known@example.com")

    unknown_response = _reset(typed)
    unknown_mail = _sent()
    mail.outbox.clear()
    known_response = _reset(known.email)

    # The same page either way, and allauth's own "no account" mail to the
    # typed address.
    assert unknown_response.status_code == known_response.status_code == 302
    assert unknown_response.url == known_response.url
    assert unknown_mail == [([typed], False)]


SPELLINGS = [
    "annlee@gmail.com",
    "a.nnlee@gmail.com",
    "an.nlee@gmail.com",
    "annlee@googlemail.com",
    "annlee+1@gmail.com",
    "ANNLEE+2@gmail.com",
    "a.n.n.lee@gmail.com",
]


def test_all_spellings_of_one_mailbox_share_one_reset_budget(settings):
    assert settings.ACCOUNT_RATE_LIMITS.get("reset_password") is None  # 5/m/key
    UserFactory(email="ann.lee@gmail.com")

    codes = [_reset(spelling).status_code for spelling in SPELLINGS]

    assert codes == [302] * 5 + [429] * 2
    assert _sent() == [(["ann.lee@gmail.com"], True)] * 5


def test_the_mailbox_budget_reveals_nothing_about_unknown_mailboxes():
    codes = [_reset(spelling).status_code for spelling in SPELLINGS]

    assert codes == [302] * 5 + [429] * 2


def test_one_request_mails_at_most_a_few_accounts_oldest_first():
    start = timezone.now() - timedelta(days=30)
    for n in range(10):
        UserFactory(email=f"ann+{n}@outlook.com", date_joined=start + timedelta(n))

    _reset("ann@outlook.com")

    assert [m.to for m in mail.outbox] == [
        ["ann+0@outlook.com"],
        ["ann+1@outlook.com"],
        ["ann+2@outlook.com"],
    ]


def test_accounts_with_a_verified_address_are_preferred():
    old = timezone.now() - timedelta(days=30)
    UserFactory(email="ann+old@outlook.com", date_joined=old)
    newer = UserFactory(email="ann+new@outlook.com")
    EmailAddress.objects.create(
        user=newer, email="ann+new@outlook.com", primary=True, verified=True
    )

    _reset("ann@outlook.com")

    assert _sent() == [(["ann+new@outlook.com"], True)]
