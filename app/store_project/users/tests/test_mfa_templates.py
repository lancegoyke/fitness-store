"""allauth's passkey / 2FA pages render inside the site's auth card, not bare HTML."""

import re
import secrets
import time

import pytest
from allauth.account.internal.flows.login import (
    _AUTHENTICATION_METHODS_USER_SESSION_KEY,
)
from allauth.account.internal.flows.login import AUTHENTICATION_METHODS_SESSION_KEY
from django.test import Client
from django.urls import reverse

from store_project.users.models import User

pytestmark = pytest.mark.django_db


def _client(fresh_auth=True):
    n = User.objects.count()
    user = User.objects.create_user(
        username=f"m{n}", email=f"m{n}@example.com", password=secrets.token_urlsafe(16)
    )
    c = Client()
    c.force_login(user)
    if fresh_auth:
        # A just-now password reauthentication, so allauth skips that step.
        session = c.session
        session[AUTHENTICATION_METHODS_SESSION_KEY] = [
            {"method": "password", "at": time.time(), "reauthenticated": True}
        ]
        session[_AUTHENTICATION_METHODS_USER_SESSION_KEY] = str(user.pk)
        session.save()
    return c


def _assert_site_styled(resp):
    assert resp.status_code == 200
    html = resp.content.decode()
    # Our shell (nav, stylesheet, auth card), not allauth's bare layout.
    assert "css/base.css" in html
    assert "auth-card__panel" in html
    assert "Menu:" not in html
    return html


@pytest.mark.parametrize(
    "url_name",
    [
        "mfa_index",
        "mfa_add_webauthn",
        "mfa_list_webauthn",
        "mfa_generate_recovery_codes",
    ],
)
def test_mfa_pages_use_site_auth_card(url_name):
    html = _assert_site_styled(_client().get(reverse(url_name)))
    assert 'class="button' in html


def test_add_passkey_form_fields_render_with_site_markup():
    html = _assert_site_styled(_client().get(reverse("mfa_add_webauthn")))
    assert 'id="mfa_webauthn_add"' in html
    # The "passwordless" checkbox uses the site's inline checkbox label.
    assert re.search(
        r'<label class="form-control">\s*<input[^>]*name="passwordless"', html
    )
    # allauth's passkey JS is still loaded.
    assert "data-allauth-onload" in html


def test_reauthenticate_page_is_styled():
    resp = _client(fresh_auth=False).get(reverse("mfa_add_webauthn"), follow=True)
    html = _assert_site_styled(resp)
    assert "Confirm Access" in html
