"""The token endpoint answers 400 for any grant outside the two we support.

django-oauth-toolkit's ``TokenView.post`` special-cases the device-code grant
and reads ``request.POST["device_code"]`` directly, so a scanner POSTing
``grant_type=urn:ietf:params:oauth:grant-type:device_code`` without a
``device_code`` got a 500 (``MultiValueDictKeyError``, Sentry
MASTERING-FITNESS-6D). Only ``authorization_code`` and ``refresh_token`` are
supported, so ``views.gated`` refuses everything else before the library runs.
"""

import pytest
from django.core.cache import cache
from django.test import Client

from store_project.meso.tests.test_connector_oauth import BASE
from store_project.meso.tests.test_connector_oauth import new_app
from store_project.meso.tests.test_connector_oauth import u

pytestmark = pytest.mark.django_db

DEVICE = "urn:ietf:params:oauth:grant-type:device_code"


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


def _post(data):
    return Client(raise_request_exception=False).post(u("token"), data)


@pytest.mark.parametrize(
    "extra",
    [{}, {"device_code": "abc"}],
    ids=["no-device-code", "with-device-code"],
)
def test_device_code_grant_refused(on, extra):
    app = new_app()
    resp = _post({"grant_type": DEVICE, "client_id": app["client_id"], **extra})
    assert resp.status_code == 400, (resp.status_code, resp.content[:200])
    assert resp.json()["error"] == "unsupported_grant_type"


@pytest.mark.parametrize("grant", ["client_credentials", "password", "bogus"])
def test_other_grants_refused(on, grant):
    app = new_app()
    resp = _post({"grant_type": grant, "client_id": app["client_id"]})
    assert resp.status_code == 400, (resp.status_code, resp.content[:200])
    assert resp.json()["error"] == "unsupported_grant_type"


def test_missing_grant_type_is_a_clean_400(on):
    app = new_app()
    resp = _post({"client_id": app["client_id"]})
    assert resp.status_code == 400, (resp.status_code, resp.content[:200])
    assert "error" in resp.json()


@pytest.mark.parametrize("grant", ["authorization_code", "refresh_token"])
def test_supported_grants_still_reach_the_library(on, grant):
    app = new_app()
    resp = _post({"grant_type": grant, "client_id": app["client_id"]})
    # Rejected by the library for missing code/token, not by our grant gate.
    assert resp.status_code in (400, 401)
    assert resp.json()["error"] != "unsupported_grant_type"
