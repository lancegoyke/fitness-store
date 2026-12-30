"""The sign-up form's checks, through the real form in a real browser.

`test_meso_invite_signup.py` and `test_meso_coach_invites.py` cover the
sign-ups that go through. Here are the ones that must not: the bot check says
no, or the address is one the form refuses. Cloudflare itself is stood in for
by the `bot_check` fixture; everything on our side of it is the real code.
"""

import re
import secrets

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from playwright.sync_api import expect
from store_project.pages import turnstile
from store_project.users.factories import UserFactory

from ._bot_check import submit_sign_up

pytestmark = pytest.mark.django_db

# Random per run: clears AUTH_PASSWORD_VALIDATORS and keeps a credential-shaped
# literal out of the repo.
PASSWORD = secrets.token_urlsafe(16)

SIGN_UP_URL = re.compile(r"/accounts/signup/$")
BOT_CHECK_REFUSED = "The bot check didn't pass, so your account wasn't created."

User = get_user_model()


def _fill_sign_up(page, email):
    form = page.locator("#email-form")
    form.locator("#id_name").fill("Riley Newcomer")
    form.locator("#id_email").fill(email)
    form.locator("#id_password1").fill(PASSWORD)


def _assert_no_account(page, users_before):
    expect(page).to_have_url(SIGN_UP_URL)
    assert User.objects.count() == users_before
    assert mail.outbox == []
    # Not signed in either: a members' page still asks for a login.
    page.goto("/meso/me/")
    expect(page).to_have_url(re.compile(r"/accounts/login/"))


def test_sign_up_is_refused_when_the_bot_check_fails(page, shot, press, bot_check):
    bot_check.passes = False
    page.goto("/accounts/signup/")
    _fill_sign_up(page, "riley@example.com")
    submit_sign_up(page, press)

    expect(page.get_by_text(BOT_CHECK_REFUSED)).to_be_visible()
    shot("01-refused")
    assert bot_check.verifications == 1
    _assert_no_account(page, users_before=0)

    # The refusal is the check's doing: the same details go through once it passes.
    bot_check.passes = True
    page.goto("/accounts/signup/")
    _fill_sign_up(page, "riley@example.com")
    submit_sign_up(page, press)
    page.wait_for_url(lambda url: "/accounts/signup/" not in url)
    assert User.objects.filter(email="riley@example.com").exists()


def test_sign_up_is_refused_without_a_bot_check_token(page, press, bot_check):
    page.goto("/accounts/signup/")
    _fill_sign_up(page, "riley@example.com")
    page.locator(f'input[name="{turnstile.TOKEN_FIELD}"]').evaluate_all(
        "tokens => tokens.forEach(token => token.remove())"
    )
    press(page.get_by_role("button", name="Sign Up"))

    expect(page.get_by_text(BOT_CHECK_REFUSED)).to_be_visible()
    assert bot_check.verifications == 0
    _assert_no_account(page, users_before=0)


def test_sign_up_refuses_a_disposable_address(page, shot, press, bot_check):
    page.goto("/accounts/signup/")
    _fill_sign_up(page, "riley@mailinator.com")
    submit_sign_up(page, press)

    expect(
        page.get_by_text("We can't create accounts for temporary email addresses.")
    ).to_be_visible()
    shot("01-refused")
    assert bot_check.verifications == 1
    _assert_no_account(page, users_before=0)


def test_sign_up_refuses_another_spelling_of_a_taken_mailbox(
    page, shot, press, bot_check
):
    UserFactory(email="rileynewcomer@gmail.com")
    page.goto("/accounts/signup/")
    _fill_sign_up(page, "riley.newcomer+meso@gmail.com")
    submit_sign_up(page, press)

    expect(
        page.get_by_text("A user is already registered with this email address.")
    ).to_be_visible()
    shot("01-refused")
    assert bot_check.verifications == 1
    _assert_no_account(page, users_before=1)
