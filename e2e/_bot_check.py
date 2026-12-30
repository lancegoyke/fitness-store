"""A stand-in for Cloudflare Turnstile, both halves, for the browser suite.

The sign-up form's bot check needs two things from Cloudflare: a script that
puts a token in the form, and a server that says whether the token is good. A
headless browser is exactly what the real one turns away, and the suite should
not depend on the network, so the ``bot_check`` fixture (``conftest.py``)
replaces both ends and nothing in between:

* in the browser, the request for Cloudflare's script is answered with
  ``WIDGET_JS``, which fills in the token field as the real widget does;
* in the test process, which is also the server, ``requests.post`` is patched
  for the verification call.

``store_project.pages.turnstile`` and the sign-up form run unmodified, so the
hostname, action and token rules still apply. It is all pytest fixtures: there
is no setting, environment variable or request value that turns it on.
"""

import json
import re
import uuid
from unittest import mock

from django.conf import settings
from playwright.sync_api import expect
from store_project.pages import turnstile

SCRIPT_URL = "https://challenges.cloudflare.com/**"

# Tokens name the page they were solved on, as Cloudflare's record of one does.
WIDGET_JS = """
for (const widget of document.querySelectorAll('.cf-turnstile')) {
  const token = document.createElement('input');
  token.type = 'hidden';
  token.name = '%(field)s';
  token.value = JSON.stringify({
    id: '%(id)s',
    sitekey: widget.dataset.sitekey,
    action: widget.dataset.action || '',
    hostname: location.hostname,
  });
  widget.append(token);
}
"""


class BotCheck:
    """Issues tokens to pages and answers the server's verification calls."""

    def __init__(self, fallback_post):
        #: Set to False to have Cloudflare refuse every token.
        self.passes = True
        #: How many tokens the server has asked about.
        self.verifications = 0
        self._unspent = set()
        self._fallback_post = fallback_post

    def install(self, context):
        """Serve the stand-in widget to every page of a browser context."""
        context.route(SCRIPT_URL, self._serve_widget)

    def _serve_widget(self, route):
        token_id = uuid.uuid4().hex
        self._unspent.add(token_id)
        route.fulfill(
            content_type="text/javascript",
            body=WIDGET_JS % {"field": turnstile.TOKEN_FIELD, "id": token_id},
        )

    def post(self, url, *args, **kwargs):
        """Replaces ``requests.post``; only the verification call is ours."""
        if url != settings.TURNSTILE_ENDPOINT:
            return self._fallback_post(url, *args, **kwargs)
        self.verifications += 1
        response = mock.Mock()
        response.json.return_value = self._verdict(kwargs["data"])
        return response

    def _verdict(self, data):
        if data["secret"] != settings.TURNSTILE_SECRET_KEY:
            return {"success": False, "error-codes": ["invalid-input-secret"]}
        try:
            token = json.loads(data["response"])
            token_id, sitekey = token["id"], token["sitekey"]
        except (ValueError, TypeError, KeyError):
            token_id = sitekey = None
        # A token is good once, like a real one.
        known = token_id in self._unspent
        self._unspent.discard(token_id)
        if not (self.passes and known and sitekey == settings.TURNSTILE_SITE_KEY):
            return {"success": False, "error-codes": ["invalid-input-response"]}
        return {
            "success": True,
            "hostname": token["hostname"],
            "action": token["action"],
            "error-codes": [],
        }


def wait_for_token(page):
    """The sign-up form's token field, once the widget has filled it in."""
    token = page.locator(f'#email-form input[name="{turnstile.TOKEN_FIELD}"]')
    expect(token).to_have_value(re.compile("."))
    return token


def submit_sign_up(page, press):
    """Press "Sign Up" once the bot check has filled in its token.

    The widget's script loads after the form, so a test that types faster than
    any person could otherwise submit without a token and be refused.
    """
    wait_for_token(page)
    press(page.get_by_role("button", name="Sign Up"))
