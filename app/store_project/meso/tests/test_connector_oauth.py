"""Meso MCP connector: the OAuth 2.1 authorization-server half (#754).

A coach adds ``https://<site>/meso/mcp`` as a custom connector in claude.ai;
Claude registers itself (DCR), sends the coach through ``authorize``, trades the
code for a bearer token and later calls the MCP endpoint with it. This file
covers everything except the endpoint itself: the OAuth endpoints (django-
oauth-toolkit, wired up in ``meso/connector/oauth``), the consent screen, the
allowlist gate, the ``authenticate_request`` / ``unauthorized_response`` hook the
endpoint author calls, the Connected apps page and the prune sweep.

Plan and decisions: ``docs/meso/mcp-server-plan.md``. No password literals here
(secret scanner): sign-in is ``force_login``.
"""

import base64
import hashlib
import json
import secrets
from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs
from urllib.parse import unquote
from urllib.parse import urlsplit

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client
from django.test import RequestFactory
from django.urls import NoReverseMatch
from django.urls import reverse
from django.utils import timezone

from store_project.users.factories import UserFactory

pytestmark = pytest.mark.django_db

BASE = "https://meso.example.test"
RESOURCE = f"{BASE}/meso/mcp"
SCOPE = "meso:templates"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
PRM_URL = f"{BASE}/.well-known/oauth-protected-resource/meso/mcp"


@pytest.fixture(autouse=True)
def _clean_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def on(settings):
    """The connector switched on, everyone allowed, base URL explicit."""
    settings.MESO_MCP_ENABLED = True
    settings.MESO_MCP_ALLOWED_EMAILS = ["*"]
    settings.MESO_MCP_PUBLIC_URL = BASE
    return settings


@pytest.fixture
def coach():
    return UserFactory(email="coach@example.com")


# ---------------------------------------------------------------------------
# helpers


def u(name, **kw):
    return reverse(f"oauth2_provider:{name}", **kw)


def pkce_pair():
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def register(client=None, **over):
    body = {
        "client_name": "Claude",
        "redirect_uris": [CLAUDE_CALLBACK],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    body.update(over)
    client = client or Client()
    return client.post(
        u("dcr-register"), json.dumps(body), content_type="application/json"
    )


def new_app(**over):
    resp = register(**over)
    assert resp.status_code == 201, resp.content
    return resp.json()


def authz_params(app, challenge, **over):
    params = {
        "response_type": "code",
        "client_id": app["client_id"],
        "redirect_uri": CLAUDE_CALLBACK,
        "scope": SCOPE,
        "state": "xyz-state",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": RESOURCE,
    }
    params.update(over)
    return {k: v for k, v in params.items() if v is not None}


def approve(user, params, *, allow=True, client=None):
    """Sign ``user`` in, open the consent screen, press Approve (or Cancel)."""
    browser = client or Client()
    browser.force_login(user)
    page = browser.get(u("authorize"), params)
    assert page.status_code == 200, page.content
    data = dict(params)
    if allow:
        data["allow"] = "Authorize"
    return browser.post(u("authorize"), data)


def approve_raw(user, params):
    """GET then POST approve without asserting the GET succeeded."""
    browser = Client()
    browser.force_login(user)
    first = browser.get(u("authorize"), params)
    if first.status_code != 200:
        return first
    return browser.post(u("authorize"), {**params, "allow": "Authorize"})


def assert_no_code(resp):
    from oauth2_provider.models import get_grant_model

    assert resp.status_code in (302, 400)
    if resp.status_code == 302:
        assert "code=" not in resp["Location"]
        assert "error=" in resp["Location"]
    assert not get_grant_model().objects.exists()


def code_from(resp):
    assert resp.status_code == 302, resp.content
    query = parse_qs(urlsplit(resp["Location"]).query)
    return query["code"][0]


def exchange(app, code, verifier, **over):
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": CLAUDE_CALLBACK,
        "client_id": app["client_id"],
        "code_verifier": verifier,
        "resource": RESOURCE,
    }
    data.update(over)
    data = {k: v for k, v in data.items() if v is not None}
    return Client().post(u("token"), data)


def mint(user, *, app=None, **over):
    """A full flow, returning (app, token_json)."""
    app = app or new_app()
    verifier, challenge = pkce_pair()
    resp = approve(user, authz_params(app, challenge, **over))
    tokens = exchange(app, code_from(resp), verifier)
    assert tokens.status_code == 200, tokens.content
    return app, tokens.json()


def bearer(token):
    return RequestFactory().post("/meso/mcp", HTTP_AUTHORIZATION=f"Bearer {token}")


def auth(token):
    from store_project.meso.connector.oauth.resource import authenticate_request

    return authenticate_request(bearer(token))


def db_token(user, *, resource=(RESOURCE,), scope=SCOPE, expires=None, app=None):
    """An access token written straight to the DB (for cases a flow can't make)."""
    from oauth2_provider.models import AccessToken
    from oauth2_provider.models import get_application_model
    from oauth2_provider.models import set_token_value

    app = app or get_application_model().objects.create(
        name="Direct",
        client_type="public",
        authorization_grant_type="authorization-code",
        redirect_uris=CLAUDE_CALLBACK,
    )
    raw = secrets.token_urlsafe(32)
    tok = AccessToken(
        user=user,
        application=app,
        scope=scope,
        resource=list(resource),
        expires=expires or timezone.now() + timedelta(hours=1),
    )
    set_token_value(tok, raw)
    tok.save()
    return raw


# ---------------------------------------------------------------------------
# the whole flow


def test_full_flow_register_authorize_exchange_call_refresh_revoke(on, coach):
    app = new_app()
    assert app["token_endpoint_auth_method"] == "none"
    assert "client_secret" not in app

    verifier, challenge = pkce_pair()
    params = authz_params(app, challenge)

    browser = Client()
    browser.force_login(coach)
    page = browser.get(u("authorize"), params)
    assert page.status_code == 200
    html = page.content.decode()
    assert "Claude" in html  # the requesting app
    assert "coach@example.com" in html  # the signed-in account
    assert "cannot see athletes or their training data" in html
    assert "Cancel" in html and "Authorize" in html

    resp = browser.post(u("authorize"), {**params, "allow": "Authorize"})
    assert resp.status_code == 302
    location = urlsplit(resp["Location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == CLAUDE_CALLBACK
    query = parse_qs(location.query)
    assert query["state"] == ["xyz-state"]
    code = query["code"][0]

    tok = exchange(app, code, verifier)
    assert tok.status_code == 200, tok.content
    body = tok.json()
    assert body["token_type"].lower() == "bearer"
    assert body["expires_in"] == 3600
    assert body["scope"] == SCOPE
    assert body["refresh_token"]

    assert auth(body["access_token"]) == coach

    # A code is single use.
    assert exchange(app, code, verifier).status_code == 400

    # Refresh rotates: the new pair works, the old refresh token is dead.
    def refresh_with(token):
        return Client().post(
            u("token"),
            {
                "grant_type": "refresh_token",
                "refresh_token": token,
                "client_id": app["client_id"],
            },
        )

    refreshed = refresh_with(body["refresh_token"])
    assert refreshed.status_code == 200, refreshed.content
    new = refreshed.json()
    assert new["refresh_token"] != body["refresh_token"]
    assert new["access_token"] != body["access_token"]
    assert auth(new["access_token"]) == coach
    replay = refresh_with(body["refresh_token"])
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"

    # Revoke (RFC 7009): the access token stops authenticating.
    rev = Client().post(
        u("revoke-token"),
        {"token": new["access_token"], "client_id": app["client_id"]},
    )
    assert rev.status_code == 200
    assert auth(new["access_token"]) is None


def test_approval_prompt_auto_cannot_skip_consent(on, coach):
    app, _ = mint(coach)
    _, challenge = pkce_pair()
    browser = Client()
    browser.force_login(coach)
    page = browser.get(
        u("authorize"), authz_params(app, challenge, approval_prompt="auto")
    )
    assert page.status_code == 200  # consent shown again, not a silent redirect


def test_authorize_without_resource_is_bound_to_ours(on, coach):
    from oauth2_provider.models import get_grant_model

    app = new_app()
    verifier, challenge = pkce_pair()
    resp = approve(coach, authz_params(app, challenge, resource=None))
    assert get_grant_model().objects.get().resource == [RESOURCE]
    tok = exchange(app, code_from(resp), verifier, resource=None)
    assert tok.status_code == 200
    assert auth(tok.json()["access_token"]) == coach


def test_authorize_with_foreign_resource_is_refused(on, coach):
    from oauth2_provider.models import get_grant_model

    app = new_app()
    _, challenge = pkce_pair()
    params = authz_params(app, challenge, resource="https://evil.example/mcp")
    browser = Client()
    browser.force_login(coach)
    assert browser.get(u("authorize"), params).status_code == 400
    # a tampered POST that names another resource still yields only ours
    _, challenge = pkce_pair()
    ok = authz_params(app, challenge)
    browser.get(u("authorize"), ok)
    browser.post(
        u("authorize"),
        {**ok, "resource": "https://evil.example/mcp", "allow": "Authorize"},
    )
    grants = list(get_grant_model().objects.all())
    assert grants
    for grant in grants:
        assert grant.resource == [RESOURCE]


def test_scope_outside_meso_templates_is_refused(on, coach):
    app = new_app()
    _, challenge = pkce_pair()
    browser = Client()
    browser.force_login(coach)
    resp = browser.get(u("authorize"), authz_params(app, challenge, scope="read write"))
    assert resp.status_code in (302, 400)
    if resp.status_code == 302:
        assert "error=invalid_scope" in resp["Location"]


# ---------------------------------------------------------------------------
# registration (DCR)


def test_dcr_accepts_claude_callbacks_and_loopback(on):
    for uri in (
        "https://claude.ai/api/mcp/auth_callback",
        "https://claude.com/api/mcp/auth_callback",
        "http://127.0.0.1:53682/callback",
        "http://localhost:8123/callback",
    ):
        resp = register(redirect_uris=[uri])
        assert resp.status_code == 201, (uri, resp.content)
        assert resp.json()["redirect_uris"] == [uri]


@pytest.mark.parametrize(
    "uri",
    [
        "https://evil.example/cb",
        "https://claude.ai.evil.example/api/mcp/auth_callback",
        "https://claude.ai/other/path",
        "http://claude.ai/api/mcp/auth_callback",
        "https://claude.ai:8443/api/mcp/auth_callback",
        "https://user@claude.ai/api/mcp/auth_callback",
        "http://127.0.0.1.evil.example:80/callback",
        "http://example.com:8080/callback",
        "myapp://callback",
        "javascript:alert(1)",
    ],
)
def test_dcr_refuses_other_redirect_uris(on, uri):
    from oauth2_provider.models import get_application_model

    resp = register(redirect_uris=[uri])
    assert resp.status_code == 400, resp.content
    assert resp.json()["error"] == "invalid_redirect_uri"
    assert not get_application_model().objects.exists()


def test_dcr_one_bad_uri_spoils_the_registration(on):
    resp = register(redirect_uris=[CLAUDE_CALLBACK, "https://evil.example/cb"])
    assert resp.status_code == 400


def test_dcr_refuses_confidential_clients_and_other_grants(on):
    assert register(token_endpoint_auth_method="client_secret_basic").status_code == 400
    assert register(grant_types=["client_credentials"]).status_code == 400
    assert register(grant_types=["authorization_code", "password"]).status_code == 400


def test_dcr_management_put_cannot_swap_in_a_forbidden_redirect(on):
    app = new_app()
    url = u("dcr-register-management", kwargs={"client_id": app["client_id"]})
    headers = {"HTTP_AUTHORIZATION": f"Bearer {app['registration_access_token']}"}
    body = {"client_name": "Claude", "redirect_uris": ["https://evil.example/cb"]}
    bad = Client().put(
        url, json.dumps(body), content_type="application/json", **headers
    )
    assert bad.status_code == 400
    assert bad.json()["error"] == "invalid_redirect_uri"
    body["redirect_uris"] = ["http://127.0.0.1:9999/cb"]
    ok = Client().put(url, json.dumps(body), content_type="application/json", **headers)
    assert ok.status_code == 200, ok.content


def test_dcr_defaults_to_a_public_client(on):
    body = {"client_name": "X", "redirect_uris": [CLAUDE_CALLBACK]}
    resp = Client().post(
        u("dcr-register"), json.dumps(body), content_type="application/json"
    )
    assert resp.status_code == 201
    assert resp.json()["token_endpoint_auth_method"] == "none"


def test_dcr_is_rate_limited_per_ip(on):
    on.MESO_MCP_DCR_PER_IP_PER_HOUR = 3
    codes = [register().status_code for _ in range(5)]
    assert codes == [201, 201, 201, 429, 429]
    # a different address has its own budget
    other = Client(REMOTE_ADDR="203.0.113.9")
    assert register(other).status_code == 201


def test_dcr_and_token_are_csrf_exempt_nothing_else_is(on, coach):
    strict = Client(enforce_csrf_checks=True)
    assert register(strict).status_code == 201
    assert (
        strict.post(u("token"), {"grant_type": "authorization_code"}).status_code != 403
    )
    # the consent POST keeps CSRF
    strict.force_login(coach)
    assert strict.post(u("authorize"), {"allow": "1"}).status_code == 403


# ---------------------------------------------------------------------------
# PKCE


def test_plain_pkce_is_refused(on, coach):
    app = new_app()
    params = authz_params(app, "plainchallenge" * 4, code_challenge_method="plain")
    assert_no_code(approve_raw(coach, params))
    # refused when the consent screen would open, not after the click
    browser = Client()
    browser.force_login(coach)
    first = browser.get(u("authorize"), params)
    assert first.status_code == 302
    assert "error=invalid_request" in first["Location"]
    assert "S256" in unquote(first["Location"])


def test_missing_pkce_is_refused(on, coach):
    app = new_app()
    params = authz_params(app, "x", code_challenge=None, code_challenge_method=None)
    assert_no_code(approve_raw(coach, params))


def test_wrong_code_verifier_is_refused(on, coach):
    app = new_app()
    _, challenge = pkce_pair()
    resp = approve(coach, authz_params(app, challenge))
    bad, _ = pkce_pair()
    tok = exchange(app, code_from(resp), bad)
    assert tok.status_code == 400
    assert tok.json()["error"] == "invalid_grant"


# ---------------------------------------------------------------------------
# allowlist


def test_non_allowlisted_user_is_stopped_before_consent(on, coach):
    on.MESO_MCP_ALLOWED_EMAILS = ["someone-else@example.com"]
    from oauth2_provider.models import get_grant_model

    app = new_app()
    _, challenge = pkce_pair()
    params = authz_params(app, challenge)
    browser = Client()
    browser.force_login(coach)
    page = browser.get(u("authorize"), params)
    assert page.status_code == 403
    html = page.content.decode()
    assert "not enabled for your account yet" in html
    assert 'name="allow"' not in html
    post = browser.post(u("authorize"), {**params, "allow": "Authorize"})
    assert post.status_code == 403
    assert not get_grant_model().objects.exists()


def test_allowlist_is_case_insensitive_and_star_means_everyone(on, coach):
    from store_project.meso.connector.oauth.access import user_is_allowed

    on.MESO_MCP_ALLOWED_EMAILS = ["coach@example.com"]
    coach.email = "COACH@Example.com"
    assert user_is_allowed(coach)
    on.MESO_MCP_ALLOWED_EMAILS = ["*"]
    assert user_is_allowed(coach)
    on.MESO_MCP_ALLOWED_EMAILS = []
    assert not user_is_allowed(coach)


def test_removing_a_user_from_the_allowlist_kills_their_live_token(on, coach):
    _, tokens = mint(coach)
    assert auth(tokens["access_token"]) == coach
    on.MESO_MCP_ALLOWED_EMAILS = ["someone-else@example.com"]
    assert auth(tokens["access_token"]) is None


def test_inactive_user_does_not_authenticate(on, coach):
    _, tokens = mint(coach)
    coach.is_active = False
    coach.save()
    assert auth(tokens["access_token"]) is None


# ---------------------------------------------------------------------------
# anonymous, cancel


def test_anonymous_authorize_goes_to_login_and_comes_back(on, coach):
    app = new_app()
    _, challenge = pkce_pair()
    params = authz_params(app, challenge)
    browser = Client()
    resp = browser.get(u("authorize"), params)
    assert resp.status_code == 302
    assert resp["Location"].startswith("/accounts/login/?next=")
    nxt = unquote(resp["Location"].split("next=", 1)[1])
    assert nxt.startswith(u("authorize") + "?")
    assert f"client_id={app['client_id']}" in nxt
    # "log in", then follow ``next``: the consent screen, same request
    browser.force_login(coach)
    again = browser.get(nxt)
    assert again.status_code == 200
    assert "coach@example.com" in again.content.decode()


def test_cancel_returns_access_denied_and_issues_nothing(on, coach):
    from oauth2_provider.models import get_access_token_model
    from oauth2_provider.models import get_grant_model

    app = new_app()
    _, challenge = pkce_pair()
    resp = approve(coach, authz_params(app, challenge), allow=False)
    assert resp.status_code == 302
    location = resp["Location"]
    assert location.startswith(CLAUDE_CALLBACK)
    query = parse_qs(urlsplit(location).query)
    assert query["error"] == ["access_denied"]
    assert query["state"] == ["xyz-state"]
    assert "code" not in query
    assert not get_grant_model().objects.exists()
    assert not get_access_token_model().objects.filter(user=coach).exists()


# ---------------------------------------------------------------------------
# resource server hook


def test_token_for_another_resource_fails(on, coach):
    assert auth(db_token(coach)) == coach  # control
    assert auth(db_token(coach, resource=("https://other.example/meso/mcp",))) is None
    assert auth(db_token(coach, resource=())) is None  # unrestricted is not enough
    # prefix matching (the library default) must not let a sub-path through
    assert auth(db_token(coach, resource=(f"{RESOURCE}/extra",))) is None


def test_expired_token_fails(on, coach):
    raw = db_token(coach, expires=timezone.now() - timedelta(seconds=1))
    assert auth(raw) is None


def test_token_without_the_scope_fails(on, coach):
    assert auth(db_token(coach, scope="read")) is None


def test_registration_access_token_is_not_a_login(on):
    app = new_app()
    assert auth(app["registration_access_token"]) is None


def test_garbage_and_missing_credentials(on, coach):
    from store_project.meso.connector.oauth.resource import authenticate_request

    assert auth("not-a-token") is None
    assert authenticate_request(RequestFactory().post("/meso/mcp")) is None
    req = RequestFactory().post("/meso/mcp", HTTP_AUTHORIZATION="Basic abc")
    assert authenticate_request(req) is None
    raw = db_token(coach)
    leaked = RequestFactory().post(f"/meso/mcp?access_token={raw}")
    assert authenticate_request(leaked) is None


def test_unauthorized_response_header_shape(on):
    from store_project.meso.connector.oauth.resource import unauthorized_response

    resp = unauthorized_response(RequestFactory().post("/meso/mcp"))
    assert resp.status_code == 401
    assert (
        resp["WWW-Authenticate"]
        == f'Bearer resource_metadata="{PRM_URL}", scope="{SCOPE}"'
    )
    assert "no-store" in resp["Cache-Control"]
    bad = unauthorized_response(
        RequestFactory().post("/meso/mcp", HTTP_AUTHORIZATION="Bearer nope")
    )
    assert bad.status_code == 401
    header = bad["WWW-Authenticate"]
    assert header.startswith('Bearer error="invalid_token"')
    assert f'resource_metadata="{PRM_URL}"' in header


def test_unauthorized_response_uses_the_setting_not_the_request(on):
    from store_project.meso.connector.oauth.resource import unauthorized_response

    on.MESO_MCP_PUBLIC_URL = "https://tunnel.example.org"
    req = RequestFactory().post("/meso/mcp", HTTP_HOST="internal.local")
    header = unauthorized_response(req)["WWW-Authenticate"]
    assert (
        "https://tunnel.example.org/.well-known/oauth-protected-resource/meso/mcp"
        in header
    )


# ---------------------------------------------------------------------------
# metadata


def test_authorization_server_metadata(on):
    resp = Client().get("/.well-known/oauth-authorization-server")
    assert resp.status_code == 200
    doc = resp.json()
    assert doc["issuer"] == BASE
    assert doc["authorization_endpoint"] == f"{BASE}/meso/oauth/authorize/"
    assert doc["token_endpoint"] == f"{BASE}/meso/oauth/token/"
    assert doc["registration_endpoint"] == f"{BASE}/meso/oauth/register/"
    assert doc["revocation_endpoint"] == f"{BASE}/meso/oauth/revoke_token/"
    assert doc["code_challenge_methods_supported"] == ["S256"]
    assert doc["token_endpoint_auth_methods_supported"] == ["none"]
    assert doc["client_id_metadata_document_supported"] is True
    assert doc["response_types_supported"] == ["code"]
    assert sorted(doc["grant_types_supported"]) == [
        "authorization_code",
        "refresh_token",
    ]
    assert doc["scopes_supported"] == [SCOPE]
    assert "introspection_endpoint" not in doc


def test_protected_resource_metadata(on):
    for path in (
        "/.well-known/oauth-protected-resource/meso/mcp",
        "/.well-known/oauth-protected-resource",
    ):
        resp = Client().get(path)
        assert resp.status_code == 200, path
        doc = resp.json()
        assert doc["resource"] == RESOURCE
        assert doc["authorization_servers"] == [BASE]
        assert doc["scopes_supported"] == [SCOPE]
        assert doc["bearer_methods_supported"] == ["header"]
    other = Client().get("/.well-known/oauth-protected-resource/something/else")
    assert other.status_code == 404


def test_metadata_urls_come_from_the_base_url_setting_not_the_request(on):
    on.ALLOWED_HOSTS = ["*"]  # the request really does arrive on another host
    on.MESO_MCP_PUBLIC_URL = "https://tunnel.example.org"
    on.OAUTH2_PROVIDER = {
        **on.OAUTH2_PROVIDER,
        "OIDC_ISS_ENDPOINT": "https://tunnel.example.org",
    }
    prm = Client().get(
        "/.well-known/oauth-protected-resource/meso/mcp", HTTP_HOST="elsewhere.test"
    )
    assert prm.json()["resource"] == "https://tunnel.example.org/meso/mcp"
    assert prm.json()["authorization_servers"] == ["https://tunnel.example.org"]
    asm = (
        Client()
        .get("/.well-known/oauth-authorization-server", HTTP_HOST="elsewhere.test")
        .json()
    )
    assert asm["issuer"] == "https://tunnel.example.org"
    assert asm["token_endpoint"].startswith("https://tunnel.example.org/")


# ---------------------------------------------------------------------------
# CIMD


def test_cimd_fetcher_enforces_the_same_redirect_rules():
    from oauth2_provider.cimd import CIMDError

    from store_project.meso.connector.oauth.registration import (
        RestrictedMetadataFetcher,
    )

    doc = {
        "client_id": "https://claude.ai/meta",
        "redirect_uris": ["https://evil.example/cb"],
    }
    target = "oauth2_provider.cimd.SafeMetadataFetcher.fetch"
    with mock.patch(target, return_value=(doc, 300)):
        with pytest.raises(CIMDError):
            RestrictedMetadataFetcher().fetch("https://claude.ai/meta")
    doc["redirect_uris"] = [CLAUDE_CALLBACK, "http://localhost:3118/callback"]
    with mock.patch(target, return_value=(doc, 300)):
        assert RestrictedMetadataFetcher().fetch("https://claude.ai/meta") == (
            doc,
            300,
        )


def test_cimd_client_ids_only_from_allowed_hosts(on, coach):
    _, challenge = pkce_pair()
    browser = Client()
    browser.force_login(coach)
    with mock.patch("oauth2_provider.cimd.SafeMetadataFetcher.fetch") as fetch:
        resp = browser.get(
            u("authorize"),
            authz_params({"client_id": "https://evil.example/client.json"}, challenge),
        )
    fetch.assert_not_called()
    assert resp.status_code in (400, 401)


# ---------------------------------------------------------------------------
# Connected apps


def apps_url():
    return reverse("meso_connector:connected_apps")


def revoke_url(client_id):
    return reverse(
        "meso_connector:connected_app_revoke", kwargs={"client_id": client_id}
    )


def test_connected_apps_lists_only_my_apps_with_dates(on, coach):
    other = UserFactory(email="other@example.com")
    mine, _ = mint(coach, app=new_app(client_name="Claude (mine)"))
    theirs, _ = mint(other, app=new_app(client_name="Somebody Else's App"))
    browser = Client()
    browser.force_login(coach)
    resp = browser.get(apps_url())
    assert resp.status_code == 200
    html = resp.content.decode()
    assert "Claude (mine)" in html
    assert "Somebody Else" not in html
    assert theirs["client_id"] not in html
    assert "First authorised" in html and "Last used" in html
    assert revoke_url(mine["client_id"]) in html


def test_connected_apps_groups_one_row_per_app(on, coach):
    app = new_app(client_name="Claude (grouped)")
    mint(coach, app=app)
    mint(coach, app=app)  # authorised twice: still one app
    browser = Client()
    browser.force_login(coach)
    html = browser.get(apps_url()).content.decode()
    assert html.count("Claude (grouped)") == 1


def test_revoke_removes_only_my_tokens_for_that_app(on, coach):
    from oauth2_provider.models import get_access_token_model
    from oauth2_provider.models import get_grant_model
    from oauth2_provider.models import get_refresh_token_model

    other = UserFactory(email="other@example.com")
    shared = new_app(client_name="Shared")
    another = new_app(client_name="Another")
    _, coach_tok = mint(coach, app=shared)
    _, other_tok = mint(other, app=shared)
    _, coach_other_app_tok = mint(coach, app=another)
    # a pending, unused code too: a grant to be removed with the rest
    _, challenge = pkce_pair()
    approve(coach, authz_params(shared, challenge))
    cid = shared["client_id"]
    assert get_grant_model().objects.filter(user=coach, application__client_id=cid)

    browser = Client()
    browser.force_login(coach)
    resp = browser.post(revoke_url(cid))
    assert resp.status_code == 302
    assert resp["Location"] == apps_url()

    assert auth(coach_tok["access_token"]) is None
    assert auth(other_tok["access_token"]) == other
    assert auth(coach_other_app_tok["access_token"]) == coach
    mine = {"user": coach, "application__client_id": cid}
    assert not get_access_token_model().objects.filter(**mine).exists()
    assert not get_grant_model().objects.filter(**mine).exists()
    live = get_refresh_token_model().objects.filter(revoked__isnull=True)
    assert not live.filter(**mine).exists()
    assert live.filter(user=other, application__client_id=cid).exists()
    # the refresh token is dead too, not just the access token
    again = Client().post(
        u("token"),
        {
            "grant_type": "refresh_token",
            "refresh_token": coach_tok["refresh_token"],
            "client_id": cid,
        },
    )
    assert again.status_code == 400


def test_revoke_cannot_touch_someone_elses_app(on, coach):
    other = UserFactory(email="other@example.com")
    theirs, tok = mint(other)
    browser = Client()
    browser.force_login(coach)
    assert browser.post(revoke_url(theirs["client_id"])).status_code == 404
    assert auth(tok["access_token"]) == other


def test_revoke_is_post_only_csrf_protected_and_needs_login(on, coach):
    app, tok = mint(coach)
    browser = Client()
    browser.force_login(coach)
    assert browser.get(revoke_url(app["client_id"])).status_code == 405
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(coach)
    assert strict.post(revoke_url(app["client_id"])).status_code == 403
    anon = Client().post(revoke_url(app["client_id"]))
    assert anon.status_code == 302 and "/accounts/login/" in anon["Location"]
    assert auth(tok["access_token"]) == coach


def test_connected_apps_requires_login(on):
    resp = Client().get(apps_url())
    assert resp.status_code == 302 and "/accounts/login/" in resp["Location"]


def test_settings_page_links_to_connected_apps_only_when_on(settings, coach):
    browser = Client()
    browser.force_login(coach)
    settings.MESO_MCP_ENABLED = False
    off = browser.get(reverse("meso:settings")).content.decode()
    assert "Connected apps" not in off
    settings.MESO_MCP_ENABLED = True
    settings.MESO_MCP_ALLOWED_EMAILS = ["*"]
    html = browser.get(reverse("meso:settings")).content.decode()
    assert "Connected apps" in html
    assert apps_url() in html


# ---------------------------------------------------------------------------
# flag off


def test_flag_off_makes_every_new_url_404_and_nothing_authenticates(settings, coach):
    settings.MESO_MCP_ENABLED = True
    settings.MESO_MCP_ALLOWED_EMAILS = ["*"]
    settings.MESO_MCP_PUBLIC_URL = BASE
    app, tokens = mint(coach)
    assert auth(tokens["access_token"]) == coach

    settings.MESO_MCP_ENABLED = False
    browser = Client()
    browser.force_login(coach)
    gets = [
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/meso/mcp",
        u("authorize") + "?client_id=x",
        apps_url(),
    ]
    for path in gets:
        assert browser.get(path).status_code == 404, path
    posts = [
        u("token"),
        u("revoke-token"),
        u("dcr-register"),
        u("authorize"),
        revoke_url(app["client_id"]),
    ]
    for path in posts:
        assert browser.post(path, {}).status_code == 404, path
    assert auth(tokens["access_token"]) is None


def test_the_flag_defaults_to_off():
    from django.conf import settings as real

    assert real.MESO_MCP_ENABLED is False
    assert real.MESO_MCP_ALLOWED_EMAILS == []


def test_url_names_resolve_regardless_of_flag(settings):
    settings.MESO_MCP_ENABLED = False
    # The routes exist (404 at request time); only the views are gated.
    try:
        u("authorize")
    except NoReverseMatch:  # pragma: no cover
        pytest.fail("urls must be mounted unconditionally")


# ---------------------------------------------------------------------------
# prune sweep


def test_prune_removes_expired_tokens_and_unauthorised_clients(on, coach):
    from oauth2_provider.models import get_access_token_model
    from oauth2_provider.models import get_application_model

    Application = get_application_model()
    live_app, live_tokens = mint(coach)

    stale = new_app(client_name="Stale")
    fresh = new_app(client_name="Fresh")
    Application.objects.filter(client_id=stale["client_id"]).update(
        created=timezone.now() - timedelta(hours=25)
    )
    manual = Application.objects.create(
        name="Manual",
        client_type="public",
        authorization_grant_type="authorization-code",
        redirect_uris=CLAUDE_CALLBACK,
    )
    Application.objects.filter(pk=manual.pk).update(
        created=timezone.now() - timedelta(days=30)
    )
    # an old registration that DID finish authorising survives
    Application.objects.filter(client_id=live_app["client_id"]).update(
        created=timezone.now() - timedelta(days=30)
    )
    expired_raw = db_token(coach, expires=timezone.now() - timedelta(days=1))
    assert expired_raw

    call_command("meso_prune_oauth")

    ids = set(Application.objects.values_list("client_id", flat=True))
    assert stale["client_id"] not in ids
    assert fresh["client_id"] in ids
    assert manual.client_id in ids
    assert live_app["client_id"] in ids
    assert auth(live_tokens["access_token"]) == coach
    gone = get_access_token_model().objects.filter(
        expires__lt=timezone.now(), refresh_token__isnull=True
    )
    assert not gone.exists()


def test_prune_dry_run_changes_nothing(on):
    from oauth2_provider.models import get_application_model

    stale = new_app()
    get_application_model().objects.filter(client_id=stale["client_id"]).update(
        created=timezone.now() - timedelta(hours=48)
    )
    call_command("meso_prune_oauth", "--dry-run")
    assert get_application_model().objects.filter(client_id=stale["client_id"]).exists()


def test_prune_is_registered_as_a_scheduled_task():
    from django_q.models import Schedule

    assert Schedule.objects.filter(func="store_project.meso.tasks.prune_oauth").exists()
