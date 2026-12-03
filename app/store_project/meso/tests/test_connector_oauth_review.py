# ruff: noqa: F811
"""Meso MCP connector OAuth server: review round 1 regressions (#754).

Companion to ``test_connector_oauth.py`` (whose helpers and fixtures it reuses).
Numbering follows the review items.
"""

import json
from datetime import timedelta
from unittest import mock

import pytest
from django.core.cache import cache
from django.test import Client
from django.test import RequestFactory
from django.utils import timezone

from store_project.users.factories import UserFactory

from .test_connector_oauth import CLAUDE_CALLBACK
from .test_connector_oauth import _clean_cache  # noqa: F401 (autouse fixture)
from .test_connector_oauth import approve
from .test_connector_oauth import apps_url
from .test_connector_oauth import auth
from .test_connector_oauth import authz_params
from .test_connector_oauth import coach  # noqa: F401 (fixture)
from .test_connector_oauth import code_from
from .test_connector_oauth import exchange
from .test_connector_oauth import mint
from .test_connector_oauth import new_app
from .test_connector_oauth import on  # noqa: F401 (fixture)
from .test_connector_oauth import pkce_pair
from .test_connector_oauth import register
from .test_connector_oauth import revoke_url
from .test_connector_oauth import u

pytestmark = pytest.mark.django_db

SPLIT_TRICKS = [
    "http://localhost/\x0bhttps://attacker.example/cb",  # vertical tab
    "http://localhost/\x0chttps://attacker.example/cb",  # form feed
    "http://localhost/\u0085https://attacker.example/cb",  # NEL
    "http://localhost/ https://attacker.example/cb",  # no-break space
    "http://localhost/ https://attacker.example/cb",  # line separator
    "http://127.0.0.1/café",  # non-ASCII path
    "http://locаlhost:80/cb",  # Cyrillic a in the hostname
]


def direct_app(**over):
    from oauth2_provider.models import get_application_model

    fields = {
        "name": "Direct",
        "client_type": "public",
        "authorization_grant_type": "authorization-code",
        "redirect_uris": CLAUDE_CALLBACK,
    }
    fields.update(over)
    return get_application_model().objects.create(**fields)


# --- 1. redirect URI split mismatch ----------------------------------------------


@pytest.mark.parametrize("uri", SPLIT_TRICKS)
def test_r1_register_refuses_whitespace_and_non_ascii_redirects(on, uri):
    from oauth2_provider.models import get_application_model

    resp = register(redirect_uris=[uri])
    assert resp.status_code == 400, resp.content
    assert resp.json()["error"] == "invalid_redirect_uri"
    assert not get_application_model().objects.exists()


def test_r1_redirect_uri_allowed_is_printable_ascii_only():
    from store_project.meso.connector.oauth.registration import redirect_uri_allowed

    for code in range(0x110000):
        ch = chr(code)
        if ch.isspace() or not (0x21 <= code <= 0x7E):
            assert not redirect_uri_allowed(f"http://localhost/a{ch}b"), hex(code)
    assert redirect_uri_allowed("http://localhost:8080/a-b_c")


def test_r1_stored_form_is_revalidated_and_nothing_remains(on):
    """Layer b: re-validate what the library stored.

    With the input check bypassed, the stored value is split the way
    the library will later split it, and a mismatch fails the registration.
    """
    from oauth2_provider.models import get_application_model

    target = "store_project.meso.connector.oauth.registration.redirect_uris_error"
    with mock.patch(target, return_value=None):
        resp = register(redirect_uris=[SPLIT_TRICKS[0]])
    assert resp.status_code == 400, resp.content
    assert not get_application_model().objects.exists()


def test_r1_authorize_refuses_a_redirect_that_is_not_allowed(on, coach):
    from oauth2_provider.models import get_grant_model

    app = direct_app(redirect_uris=SPLIT_TRICKS[0])  # stored in its joined form
    assert app.redirect_uris.split()[1] == "https://attacker.example/cb"
    _, challenge = pkce_pair()
    browser = Client()
    browser.force_login(coach)
    params = authz_params(
        {"client_id": app.client_id},
        challenge,
        redirect_uri="https://attacker.example/cb",
    )
    resp = browser.get(u("authorize"), params)
    assert resp.status_code == 400
    # no redirect_uri at all: the registered set must itself be clean
    params.pop("redirect_uri")
    assert browser.get(u("authorize"), params).status_code == 400
    # and a POST cannot get a code either
    posted = browser.post(
        u("authorize"),
        {**params, "redirect_uri": "https://attacker.example/cb", "allow": "x"},
    )
    assert posted.status_code == 400
    assert not get_grant_model().objects.exists()


# --- 2. CIMD is off ---------------------------------------------------------------


def test_r2_url_client_ids_are_refused_without_any_fetch(on, coach):
    from oauth2_provider.models import get_application_model

    url = "https://claude.ai/oauth/client.json"
    doc = {"client_id": url, "redirect_uris": [CLAUDE_CALLBACK]}
    _, challenge = pkce_pair()
    browser = Client()
    browser.force_login(coach)
    with (
        mock.patch(
            "oauth2_provider.cimd.SafeMetadataFetcher.fetch", return_value=(doc, 300)
        ) as fetch,
        mock.patch("requests.get") as http,
    ):
        authz = browser.get(u("authorize"), authz_params({"client_id": url}, challenge))
        token = Client().post(
            u("token"),
            {
                "grant_type": "authorization_code",
                "code": "nope",
                "client_id": url,
                "redirect_uri": CLAUDE_CALLBACK,
                "code_verifier": "x" * 50,
            },
        )
    fetch.assert_not_called()
    http.assert_not_called()
    assert authz.status_code in (400, 401, 403)
    assert token.status_code in (400, 401)
    assert not get_application_model().objects.exists()


def test_r2_cimd_settings_are_gone():
    from django.conf import settings as real

    assert not hasattr(real, "MESO_MCP_CIMD_ALLOWED_HOSTS")
    assert real.OAUTH2_PROVIDER.get("CIMD_ENABLED", False) is False
    assert "CIMD_METADATA_FETCHER" not in real.OAUTH2_PROVIDER


# --- 3. no library admin ----------------------------------------------------------


@pytest.mark.parametrize("flag", [True, False])
def test_r3_library_models_are_not_in_the_admin(settings, flag):
    settings.MESO_MCP_ENABLED = flag
    admin_user = UserFactory(is_staff=True, is_superuser=True)
    browser = Client()
    browser.force_login(admin_user)
    for model in ("application", "accesstoken", "grant", "idtoken", "refreshtoken"):
        resp = browser.get(f"/backside/oauth2_provider/{model}/")
        assert resp.status_code == 404, model
    assert browser.get("/backside/oauth2_provider/application/add/").status_code == 404
    index = browser.get("/backside/")
    assert index.status_code == 200
    assert "oauth2_provider" not in index.content.decode()
    assert "OAuth" not in index.content.decode()


# --- 4. skip_authorization is never honoured ---------------------------------------


def test_r4_skip_authorization_apps_are_refused(on, coach):
    from oauth2_provider.models import get_grant_model

    app = direct_app(skip_authorization=True)
    _, challenge = pkce_pair()
    browser = Client()
    browser.force_login(coach)
    params = authz_params({"client_id": app.client_id}, challenge)
    resp = browser.get(u("authorize"), params)
    assert resp.status_code == 403
    assert "code=" not in resp.get("Location", "")
    posted = browser.post(u("authorize"), {**params, "allow": "x"})
    assert posted.status_code == 403
    assert not get_grant_model().objects.exists()


def test_r4_registration_may_not_set_skip_authorization(on):
    for value in (True, False):
        assert register(skip_authorization=value).status_code == 400


# --- 5. ConnectorAuthorisation and prune --------------------------------------------


def test_r5_approving_consent_records_the_authorisation(on, coach):
    from store_project.meso.models import ConnectorAuthorisation

    app, _ = mint(coach)
    row = ConnectorAuthorisation.objects.get(
        user=coach, application__client_id=app["client_id"]
    )
    first = row.first_authorised_at
    assert row.last_authorised_at >= first
    mint(coach, app=app)
    row.refresh_from_db()
    assert row.first_authorised_at == first
    assert row.last_authorised_at >= first
    assert ConnectorAuthorisation.objects.count() == 1


def test_r5_cancel_records_nothing(on, coach):
    from store_project.meso.models import ConnectorAuthorisation

    app = new_app()
    _, challenge = pkce_pair()
    approve(coach, authz_params(app, challenge), allow=False)
    assert not ConnectorAuthorisation.objects.exists()


def test_r5_connected_apps_shows_first_authorised_from_the_model(on, coach):
    from oauth2_provider.models import get_refresh_token_model

    from store_project.meso.models import ConnectorAuthorisation

    mint(coach, app=new_app(client_name="Old friend"))
    ConnectorAuthorisation.objects.update(
        first_authorised_at=timezone.now().replace(year=2026, month=1, day=2)
    )
    get_refresh_token_model().objects.update(created=timezone.now())
    browser = Client()
    browser.force_login(coach)
    assert "Jan 2, 2026" in browser.get(apps_url()).content.decode()


def test_r5_authorised_client_survives_91_days_of_prunes(on, coach):
    from oauth2_provider.models import get_access_token_model
    from oauth2_provider.models import get_application_model
    from oauth2_provider.models import get_refresh_token_model

    from store_project.meso.connector.oauth.housekeeping import prune

    app, _ = mint(coach)
    get_application_model().objects.filter(client_id=app["client_id"]).update(
        created=timezone.now() - timedelta(days=91)
    )
    # every token lapses (what clear_expired does to a dormant connection)
    get_refresh_token_model().objects.all().delete()
    get_access_token_model().objects.filter(user=coach).delete()
    for _day in (1, 30, 91):
        prune()
        exists = get_application_model().objects.filter(client_id=app["client_id"])
        assert exists.exists()


def test_r5_never_authorised_old_client_is_pruned(on):
    from oauth2_provider.models import get_application_model

    from store_project.meso.connector.oauth.housekeeping import prune

    stale = new_app()
    get_application_model().objects.filter(client_id=stale["client_id"]).update(
        created=timezone.now() - timedelta(hours=25)
    )
    assert prune() == {"clients": 1}
    gone = get_application_model().objects.filter(client_id=stale["client_id"])
    assert not gone.exists()


def test_r5_a_client_authorised_after_selection_is_not_deleted(on, coach):
    from django.db import transaction
    from oauth2_provider.models import get_application_model

    from store_project.meso.connector.oauth import housekeeping
    from store_project.meso.models import ConnectorAuthorisation

    Application = get_application_model()
    stale = new_app()
    Application.objects.filter(client_id=stale["client_id"]).update(
        created=timezone.now() - timedelta(hours=25)
    )
    with transaction.atomic():
        ids = housekeeping.select_stale_clients()
        assert len(ids) == 1
        ConnectorAuthorisation.objects.create(
            application=Application.objects.get(client_id=stale["client_id"]),
            user=coach,
        )
        assert housekeeping.delete_stale_clients(ids) == 0
    assert Application.objects.filter(client_id=stale["client_id"]).exists()


def test_r5_revoke_then_prune_removes_a_client_nobody_else_authorised(on, coach):
    from oauth2_provider.models import get_application_model

    from store_project.meso.connector.oauth.housekeeping import prune
    from store_project.meso.models import ConnectorAuthorisation

    app, _ = mint(coach)
    get_application_model().objects.update(created=timezone.now() - timedelta(days=3))
    browser = Client()
    browser.force_login(coach)
    assert browser.post(revoke_url(app["client_id"])).status_code == 302
    assert not ConnectorAuthorisation.objects.exists()
    prune()
    assert (
        not get_application_model().objects.filter(client_id=app["client_id"]).exists()
    )


def test_r5_revoke_keeps_the_other_users_authorisation_and_client(on, coach):
    from oauth2_provider.models import get_application_model

    from store_project.meso.connector.oauth.housekeeping import prune
    from store_project.meso.models import ConnectorAuthorisation

    other = UserFactory(email="other@example.com")
    shared = new_app()
    mint(coach, app=shared)
    mint(other, app=shared)
    get_application_model().objects.update(created=timezone.now() - timedelta(days=3))
    browser = Client()
    browser.force_login(coach)
    browser.post(revoke_url(shared["client_id"]))
    remaining = ConnectorAuthorisation.objects.values_list("user", flat=True)
    assert list(remaining) == [other.pk]
    prune()
    assert (
        get_application_model().objects.filter(client_id=shared["client_id"]).exists()
    )


# --- 6. revoke versus a concurrent code exchange -------------------------------------


def test_r6_revoke_deletes_grants_then_refresh_then_access_then_authorisation(
    on, coach
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    app, _ = mint(coach)
    browser = Client()
    browser.force_login(coach)
    with CaptureQueriesContext(connection) as ctx:
        browser.post(revoke_url(app["client_id"]))
    deletes = [
        q["sql"] for q in ctx.captured_queries if q["sql"].startswith("DELETE FROM")
    ]

    def first(table):
        return next(i for i, sql in enumerate(deletes) if f'"{table}"' in sql)

    order = [
        first("oauth2_provider_grant"),
        first("oauth2_provider_refreshtoken"),
        first("oauth2_provider_accesstoken"),
        first("meso_connectorauthorisation"),
    ]
    assert order == sorted(order), order


def test_r6_exchange_whose_grant_vanished_mid_flight_stores_no_tokens(on, coach):
    from oauth2_provider.models import get_access_token_model
    from oauth2_provider.models import get_grant_model
    from oauth2_provider.models import get_refresh_token_model
    from oauth2_provider.oauth2_validators import OAuth2Validator

    app = new_app()
    verifier, challenge = pkce_pair()
    code = code_from(approve(coach, authz_params(app, challenge)))
    real = OAuth2Validator.validate_code

    def validate_then_revoke(self, client_id, code, client, request, *a, **k):
        ok = real(self, client_id, code, client, request, *a, **k)
        get_grant_model().objects.all().delete()  # the coach revokes right now
        return ok

    with mock.patch.object(OAuth2Validator, "validate_code", validate_then_revoke):
        resp = exchange(app, code, verifier)
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_grant"
    assert not get_access_token_model().objects.filter(user=coach).exists()
    assert not get_refresh_token_model().objects.exists()


def test_r6_the_connector_validator_is_installed():
    from oauth2_provider.settings import oauth2_settings

    assert oauth2_settings.OAUTH2_VALIDATOR_CLASS.__name__ == "ConnectorValidator"


# --- 7. disabled routes answer 404 before CSRF ----------------------------------------


def all_new_paths(client_id="abc"):
    return [
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/meso/mcp",
        u("authorize"),
        u("token"),
        u("revoke-token"),
        u("dcr-register"),
        u("dcr-register-management", kwargs={"client_id": client_id}),
        apps_url(),
        revoke_url(client_id),
    ]


def test_r7_flag_off_is_404_for_every_url_and_method_even_without_csrf(settings, coach):
    settings.MESO_MCP_ENABLED = False
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(coach)
    anon = Client(enforce_csrf_checks=True)
    for client in (strict, anon):
        for path in all_new_paths():
            for method in ("get", "post", "put", "delete"):
                resp = getattr(client, method)(path)
                assert resp.status_code == 404, (method, path, resp.status_code)


def test_r7_flag_on_revoke_and_consent_still_need_a_csrf_token(on, coach):
    app, tok = mint(coach)
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(coach)
    assert strict.post(revoke_url(app["client_id"])).status_code == 403
    assert strict.post(u("authorize"), {"allow": "1"}).status_code == 403
    assert auth(tok["access_token"]) == coach


# --- 8. anonymous endpoints never 500 ----------------------------------------------------


def test_r8_rate_limiter_survives_the_counter_expiring_between_add_and_incr(on):
    from store_project.meso.connector.oauth import registration

    real_add = cache.add

    def add_then_expire(key, *a, **k):
        result = real_add(key, *a, **k)
        cache.delete(key)  # the TTL lapsed in the gap
        return result

    request = RequestFactory().post("/x", REMOTE_ADDR="198.51.100.7")
    with mock.patch.object(cache, "add", side_effect=add_then_expire):
        assert registration.registration_rate_limited(request) is False
    # the attempt was counted: the budget of 1 is now spent
    on.MESO_MCP_DCR_PER_IP_PER_HOUR = 1
    assert registration.registration_rate_limited(request) is True


def test_r8_registration_body_checks_never_500(on):
    client = Client(raise_request_exception=False)

    def post(body):
        return client.post(u("dcr-register"), body, content_type="application/json")

    assert post("[" * 5000 + "]" * 5000).status_code == 400  # RecursionError
    for body in ("[1]", '"x"', "null", "7", "{not json", b"\xff\xfe"):
        assert post(body).status_code == 400, body
    big = json.dumps({"client_name": "x" * 20000, "redirect_uris": [CLAUDE_CALLBACK]})
    assert post(big).status_code == 413
