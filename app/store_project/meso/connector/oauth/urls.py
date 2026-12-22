"""URL map for the MCP connector's OAuth server, mounted at the site root.

The routes are always mounted; each answers 404 while ``MESO_MCP_ENABLED`` is
off, before CSRF is considered (``views.gated``). Library URL names live in the
``oauth2_provider`` namespace because the library reverses them (metadata,
registration responses); ours are in ``meso_connector``.

    /.well-known/oauth-authorization-server            RFC 8414 metadata
    /.well-known/oauth-protected-resource              RFC 9728 metadata (root form)
    /.well-known/oauth-protected-resource/meso/mcp     RFC 9728 metadata (path form)
    /meso/oauth/authorize/                             authorize + consent (CSRF)
    /meso/oauth/token/                                 token (csrf-exempt)
    /meso/oauth/revoke_token/                          RFC 7009 revoke (csrf-exempt)
    /meso/oauth/register/                              DCR (csrf-exempt)
    /meso/oauth/register/<client_id>/                  always 404 (name kept for the library)
    /meso/settings/connected-apps/                     Connected apps
    /meso/settings/connected-apps/<client_id>/revoke/  Revoke one app (POST, CSRF)

``/meso/mcp`` itself is the endpoint view, not part of this module.
"""

from django.urls import include
from django.urls import path
from oauth2_provider import views as dot

from . import views

gated = views.gated

oauth_patterns = [
    path(
        ".well-known/oauth-authorization-server",
        gated(views.AuthorizationServerMetadataView.as_view()),
        name="oauth-server-metadata",
    ),
    path(
        ".well-known/oauth-protected-resource",
        gated(views.ProtectedResourceMetadataView.as_view()),
        name="oauth-resource-metadata",
    ),
    path(
        ".well-known/oauth-protected-resource/<path:resource_path>",
        gated(views.ProtectedResourceMetadataView.as_view()),
        name="oauth-resource-metadata-path",
    ),
    path(
        "meso/oauth/authorize/",
        gated(views.ConnectorAuthorisationView.as_view(), csrf=True, refuse_nul=True),
        name="authorize",
    ),
    path(
        "meso/oauth/token/",
        gated(
            dot.TokenView.as_view(),
            refuse_nul=True,
            supported_grants_only=True,
            limit="token",
        ),
        name="token",
    ),
    path(
        "meso/oauth/revoke_token/",
        gated(dot.RevokeTokenView.as_view(), refuse_nul=True, limit="revoke"),
        name="revoke-token",
    ),
    path(
        "meso/oauth/register/",
        gated(views.RegistrationView.as_view(), refuse_nul=True),
        name="dcr-register",
    ),
    path(
        "meso/oauth/register/<str:client_id>/",
        gated(views.RegistrationManagementStub.as_view(), refuse_nul=True),
        name="dcr-register-management",
    ),
]

connector_patterns = [
    path(
        "meso/settings/connected-apps/",
        gated(views.ConnectedAppsView.as_view(), csrf=True),
        name="connected_apps",
    ),
    path(
        "meso/settings/connected-apps/<str:client_id>/revoke/",
        gated(views.ConnectedAppRevokeView.as_view(), csrf=True),
        name="connected_app_revoke",
    ),
]

urlpatterns = [
    path("", include((oauth_patterns, "oauth2_provider"))),
    path("", include((connector_patterns, "meso_connector"))),
]
