"""Resource-server hook for the MCP endpoint at ``/meso/mcp`` (#754).

The endpoint view calls exactly two functions from this module::

    user = authenticate_request(request)
    if user is None:
        return unauthorized_response(request)

Everything the spec asks of a resource server lives behind them: bearer
parsing (header only, never the query string), expiry, scope, audience
binding (RFC 8707, exact match with our resource URL), the user still being
active and on the rollout allowlist, and the feature flag.
"""

import hashlib

from django.http import HttpResponse
from oauth2_provider.models import get_access_token_model
from oauth2_provider.utils import parse_bearer_token

from store_project.meso.models import ConnectorAuthorisation

from .access import SCOPE
from .access import canonical_resource
from .access import connector_enabled
from .access import protected_resource_metadata_url
from .access import user_is_allowed


def _bearer(request) -> str | None:
    return parse_bearer_token(request.headers.get("authorization", ""))


def authenticate_request(request):
    """The coach this request is authorised for, or ``None``.

    Returns the ``User`` only when all of these hold: the connector is enabled;
    the request carries ``Authorization: Bearer <token>``; the token exists, is
    unexpired and carries the ``meso:templates`` scope; it was issued for this
    resource (its audience list contains our resource URL exactly; a token with
    no audience is refused, and a sub-path of ours does not count); it belongs
    to a user, and that user is active and still on ``MESO_MCP_ALLOWED_EMAILS``;
    and a ``ConnectorAuthorisation`` for (its app, its user) is unrevoked and was
    opened no later than the token was created.
    The allowlist is re-checked on every call, so removing an email stops that
    coach's live tokens at once. On success the validated token is left on
    ``request.meso_oauth_token``.

    Callers answer ``None`` with :func:`unauthorized_response`.
    """
    if not connector_enabled():
        return None
    raw = _bearer(request)
    if not raw:
        return None
    checksum = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    token = (
        get_access_token_model()
        .objects.select_related("user")
        .filter(token_checksum=checksum)
        .first()
    )
    if token is None or token.user is None:
        return None
    if not token.is_valid([SCOPE]):
        return None
    if not any(canonical_resource(r) for r in (token.resource or [])):
        return None
    if not user_is_allowed(token.user):
        return None
    live = ConnectorAuthorisation.objects.filter(
        application_id=token.application_id,
        user_id=token.user_id,
        revoked_at__isnull=True,
        valid_from__lte=token.created,
    ).exists()
    if not live:
        return None
    request.meso_oauth_token = token
    return token.user


def unauthorized_response(request) -> HttpResponse:
    """The 401 that makes claude.ai start (or restart) the sign-in flow.

    ``WWW-Authenticate: Bearer resource_metadata="<RFC 9728 document URL>",
    scope="meso:templates"``. When the request did present a bearer token (so
    it was bad, expired or revoked) the challenge also carries
    ``error="invalid_token"`` (RFC 6750), which is what prompts Claude to
    refresh. The URL comes from ``MESO_MCP_PUBLIC_URL``, never from the request.
    """
    params = []
    if _bearer(request):
        params.append('error="invalid_token"')
    params.append(f'resource_metadata="{protected_resource_metadata_url()}"')
    params.append(f'scope="{SCOPE}"')
    response = HttpResponse(
        '{"error": "unauthorized"}', status=401, content_type="application/json"
    )
    response["WWW-Authenticate"] = "Bearer " + ", ".join(params)
    response["Cache-Control"] = "no-store"
    return response
