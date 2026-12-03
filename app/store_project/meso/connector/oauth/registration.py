"""Who may register an OAuth client, and with which redirect URIs (#754).

Claude registers itself anonymously (RFC 7591) on every fresh connection, so
registration is open but narrow: only Claude's own callback URLs and loopback
redirects (Claude Code, MCP Inspector) are accepted, only public clients, only
the authorization-code grant, and each client IP gets a small hourly budget.
The same redirect rules are applied to Client ID Metadata Documents (CIMD).
"""

from urllib.parse import urlsplit

from django.conf import settings
from django.core.cache import cache
from oauth2_provider.cimd import CIMDError
from oauth2_provider.cimd import SafeMetadataFetcher

# Claude web, desktop, mobile and Cowork. Exact match, no port, no query.
HOSTED_REDIRECT_URIS = frozenset(
    {
        "https://claude.ai/api/mcp/auth_callback",
        "https://claude.com/api/mcp/auth_callback",
    }
)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
ALLOWED_GRANT_TYPES = frozenset({"authorization_code", "refresh_token"})


def redirect_uri_allowed(uri) -> bool:
    """Whether ``uri`` may be registered as a redirect URI.

    Exactly Claude's hosted callbacks, or ``http://127.0.0.1``,
    ``http://localhost`` or ``http://[::1]`` with any port and any path
    (RFC 8252 section 7.3). No userinfo, query or fragment on loopback URIs.
    """
    if not isinstance(uri, str) or uri != uri.strip():
        return False
    if uri in HOSTED_REDIRECT_URIS:
        return True
    if any(ch in uri for ch in "\\ \t\r\n"):
        return False
    try:
        parts = urlsplit(uri)
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        return False
    return (
        parts.scheme == "http"
        and parts.hostname in LOOPBACK_HOSTS
        and parts.username is None
        and parts.password is None
        and not parts.query
        and not parts.fragment
        and "?" not in uri
        and "#" not in uri
    )


def redirect_uris_error(uris) -> str | None:
    """A description of what is wrong with ``uris``, or None when all are fine."""
    if not isinstance(uris, list) or not uris:
        return "redirect_uris must be a non-empty array"
    for uri in uris:
        if not redirect_uri_allowed(uri):
            return (
                "Redirect URI not allowed. Accepted: Claude's callback URLs "
                "(https://claude.ai/api/mcp/auth_callback, "
                "https://claude.com/api/mcp/auth_callback) and loopback "
                "http://127.0.0.1, http://localhost or http://[::1] URLs."
            )
    return None


def client_ip(request):
    """The caller's IP: first ``X-Forwarded-For`` hop (Caddy sets it), else REMOTE_ADDR."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")


def registration_rate_limited(request) -> bool:
    """Count this attempt against the caller's hourly DCR budget.

    Cache-counted like the sandbox limiter: ``cache.add`` seeds the counter with
    its one-hour TTL, ``incr`` bumps it. Attempts count, not successes, so
    hammering past the limit never re-opens it early.
    """
    ip = client_ip(request)
    if not ip:
        return False
    key = f"meso:mcp:dcr:{ip}"
    cache.add(key, 0, timeout=3600)
    return cache.incr(key) > settings.MESO_MCP_DCR_PER_IP_PER_HOUR


def validate_registration(data: dict):
    """Check (and normalise, in place) an RFC 7591 registration body.

    Returns ``None`` when acceptable, else ``(error_code, description)``.
    Normalising: a missing ``token_endpoint_auth_method`` becomes ``"none"``
    (the library would otherwise default to a confidential client).
    """
    if "redirect_uris" not in data:
        return "invalid_redirect_uri", "redirect_uris is required"
    problem = redirect_uris_error(data["redirect_uris"])
    if problem:
        return "invalid_redirect_uri", problem
    method = data.setdefault("token_endpoint_auth_method", "none")
    if method != "none":
        return (
            "invalid_client_metadata",
            "Only public clients are supported (token_endpoint_auth_method: none).",
        )
    grants = data.get("grant_types", ["authorization_code"])
    if (
        not isinstance(grants, list)
        or not grants
        or not all(isinstance(g, str) and g in ALLOWED_GRANT_TYPES for g in grants)
    ):
        return (
            "invalid_client_metadata",
            "grant_types may only contain authorization_code and refresh_token.",
        )
    return None


class RestrictedMetadataFetcher(SafeMetadataFetcher):
    """CIMD fetcher that applies the same redirect-URI rules as registration.

    The library fetches the client's metadata document (SSRF-guarded) and
    checks its shape; a document naming a redirect URI we would not accept
    through DCR is rejected here before any Application row is written.
    """

    def fetch(self, client_id):
        metadata, max_age = super().fetch(client_id)
        problem = redirect_uris_error(metadata.get("redirect_uris"))
        if problem:
            raise CIMDError(problem)
        return metadata, max_age
