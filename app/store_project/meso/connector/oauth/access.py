"""Feature flag, rollout allowlist and public URLs for the MCP connector.

Everything here reads Django settings at call time (never at import), so the
flag and the allowlist can be flipped by an env change and tests can override
them.
"""

from django.conf import settings

from store_project.meso.sandbox import is_sandbox

# The one scope this server issues. The tool functions only touch the signed-in
# coach's own template library.
SCOPE = "meso:templates"

# Path of the MCP endpoint a coach types into claude.ai. No trailing slash: the
# resource identifier, the RFC 9728 ``resource`` value and the RFC 8707 audience
# on every token are exactly ``<MESO_MCP_PUBLIC_URL>/meso/mcp``.
RESOURCE_PATH = "/meso/mcp"
PRM_PATH = "/.well-known/oauth-protected-resource" + RESOURCE_PATH


def connector_enabled() -> bool:
    """Whether the connector is switched on (``MESO_MCP_ENABLED``)."""
    return bool(getattr(settings, "MESO_MCP_ENABLED", False))


def user_is_allowed(user) -> bool:
    """Whether ``user`` may use the connector (``MESO_MCP_ALLOWED_EMAILS``).

    True for an active, signed-in account whose email is on the list
    (case-insensitive) or when the list is the single value ``*``. An empty list
    allows nobody, and a public-demo account is never allowed. This is the one check behind both the authorize screen and
    every resource request, so removing an email takes effect immediately.
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if not user.is_active:
        return False
    if is_sandbox(user):
        return False
    allowed = [e.lower() for e in getattr(settings, "MESO_MCP_ALLOWED_EMAILS", [])]
    if "*" in allowed:
        return True
    email = (user.email or "").strip().lower()
    return bool(email) and email in allowed


def public_base_url() -> str:
    """The explicit public origin (``MESO_MCP_PUBLIC_URL``), no trailing slash."""
    return settings.MESO_MCP_PUBLIC_URL.rstrip("/")


def resource_url() -> str:
    """The MCP resource identifier: what the coach types and what ``aud`` is."""
    return public_base_url() + RESOURCE_PATH


def protected_resource_metadata_url() -> str:
    """Where the RFC 9728 document for ``resource_url()`` is served."""
    return public_base_url() + PRM_PATH


def canonical_resource(value) -> str | None:
    """``value`` as our canonical resource URL, or None if it names another one.

    Claude sends the canonical form (lowercase host, no trailing slash); other
    clients may add a slash or upper-case the host, so those are accepted and
    normalised rather than rejected. Anything else is not ours.
    """
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if candidate.endswith("/"):
        candidate = candidate[:-1]
    if candidate.lower() == resource_url().lower():
        return resource_url()
    return None
