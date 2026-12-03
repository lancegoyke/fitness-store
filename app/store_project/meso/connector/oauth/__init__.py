"""OAuth 2.1 authorization server for the Meso MCP connector (#754).

Built on django-oauth-toolkit. Modules:

- ``access``: the feature flag, the rollout allowlist, the explicit public URLs.
- ``registration``: redirect-URI restrictions and the per-IP rate limit for
  Dynamic Client Registration, and the same rules for CIMD documents.
- ``views``: the gated authorize / register / metadata views and the Connected
  apps page.
- ``resource``: the hook the MCP endpoint calls (``authenticate_request``,
  ``unauthorized_response``).
- ``housekeeping``: pruning, behind ``manage.py meso_prune_oauth``.
- ``urls``: everything mounted at the site root by ``config.urls``.
"""
