"""OAuth endpoints refuse NUL bytes with a 400, not a 500.

django-oauth-toolkit looks parameters up in the database without Django
forms (whose fields reject NUL), and Postgres refuses text containing NUL
(``DataError``), so ``client_id=abc%00`` crashed the token, revoke, authorize
and registration views with a 500 on production (seen 2026-12-15 from a
scanner). ``views.gated`` now refuses such requests before the library sees
them. Runs on SQLite and, in CI's postgres job, on Postgres too.
"""

import json

import pytest
from django.core.cache import cache
from django.test import Client

from store_project.meso.tests.test_connector_oauth import BASE
from store_project.meso.tests.test_connector_oauth import CLAUDE_CALLBACK
from store_project.meso.tests.test_connector_oauth import new_app
from store_project.meso.tests.test_connector_oauth import u
from store_project.users.factories import UserFactory

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clean_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def on(settings):
    settings.MESO_MCP_ENABLED = True
    settings.MESO_MCP_ALLOWED_EMAILS = ["*"]
    settings.MESO_MCP_PUBLIC_URL = BASE
    return settings


@pytest.fixture
def coach():
    return UserFactory(email="coach@example.com")


def _refused(resp):
    assert resp.status_code == 400, (resp.status_code, resp.content[:200])
    assert resp.json()["error"] == "invalid_request"


def _client():
    return Client(raise_request_exception=False)


def test_token_nul_client_id(on):
    app = new_app()
    _refused(
        _client().post(
            u("token"),
            {
                "grant_type": "authorization_code",
                "client_id": app["client_id"] + "\x00",
                "code": "x",
            },
        )
    )


def test_token_nul_code(on):
    app = new_app()
    _refused(
        _client().post(
            u("token"),
            {
                "grant_type": "authorization_code",
                "client_id": app["client_id"],
                "code": "x\x00y",
                "redirect_uri": CLAUDE_CALLBACK,
                "code_verifier": "y" * 50,
            },
        )
    )


def test_token_raw_percent_encoded_nul(on):
    app = new_app()
    body = f"grant_type=authorization_code&code=x&client_id={app['client_id']}%00"
    _refused(
        _client().post(
            u("token"), body, content_type="application/x-www-form-urlencoded"
        )
    )


def test_revoke_nul_client_id(on):
    app = new_app()
    _refused(
        _client().post(
            u("revoke-token"), {"token": "ab", "client_id": app["client_id"] + "\x00"}
        )
    )


def test_authorize_nul_client_id(on, coach):
    app = new_app()
    browser = _client()
    browser.force_login(coach)
    _refused(
        browser.get(
            u("authorize"),
            {
                "response_type": "code",
                "client_id": app["client_id"] + "\x00",
                "redirect_uri": CLAUDE_CALLBACK,
            },
        )
    )


@pytest.mark.parametrize(
    "escape", ["\u0000", "\\u0000"], ids=["raw-nul", "json-escape"]
)
def test_registration_nul_in_json(on, escape):
    raw = json.dumps(
        {
            "client_name": "x",
            "redirect_uris": [CLAUDE_CALLBACK],
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }
    ).replace('"x"', '"x' + escape + 'y"')
    _refused(_client().post(u("dcr-register"), raw, content_type="application/json"))


def test_clean_requests_still_work(on, coach):
    """No false positives: a normal registration and token error still behave."""
    app = new_app()
    resp = _client().post(
        u("token"),
        {
            "grant_type": "authorization_code",
            "client_id": app["client_id"],
            "code": "nope",
        },
    )
    assert resp.status_code in (400, 401)
    assert resp.json()["error"] in ("invalid_grant", "invalid_client")


def test_disabled_connector_still_404s_first(settings):
    settings.MESO_MCP_ENABLED = False
    resp = _client().post(u("token"), {"client_id": "a\x00"})
    assert resp.status_code == 404
