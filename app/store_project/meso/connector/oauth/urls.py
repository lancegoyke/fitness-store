"""URL map for the MCP connector's OAuth server, mounted at the site root.

The routes are always mounted; each view answers 404 while
``MESO_MCP_ENABLED`` is off. Library URL names live in the
``oauth2_provider`` namespace because the library reverses them (metadata,
registration responses); ours are in ``meso_connector``.

    /.well-known/oauth-authorization-server            RFC 8414 metadata
    /.well-known/oauth-protected-resource              RFC 9728 metadata (root form)
    /.well-known/oauth-protected-resource/meso/mcp     RFC 9728 metadata (path form)
    /meso/oauth/authorize/                             authorize + consent
    /meso/oauth/token/                                 token (csrf-exempt)
    /meso/oauth/revoke_token/                          RFC 7009 revoke (csrf-exempt)
    /meso/oauth/register/                              DCR (csrf-exempt)
    /meso/oauth/register/<client_id>/                  RFC 7592 management (csrf-exempt)
    /meso/settings/connected-apps/                     Connected apps
    /meso/settings/connected-apps/<client_id>/revoke/  Revoke one app (POST)

``/meso/mcp`` itself is the endpoint view, not part of this module.
"""

from django.urls import include
from django.urls import path
from oauth2_provider import views as dot

from . import views

oauth_patterns = [
    path(
        ".well-known/oauth-authorization-server",
        views.gated(dot.OAuthServerMetadataView.as_view()),
        name="oauth-server-metadata",
    ),
    path(
        ".well-known/oauth-protected-resource",
        views.gated(views.ProtectedResourceMetadataView.as_view()),
        name="oauth-resource-metadata",
    ),
    path(
        ".well-known/oauth-protected-resource/<path:resource_path>",
        views.gated(views.ProtectedResourceMetadataView.as_view()),
        name="oauth-resource-metadata-path",
    ),
    path(
        "meso/oauth/authorize/",
        views.ConnectorAuthorizationView.as_view(),
        name="authorize",
    ),
    path("meso/oauth/token/", views.gated(dot.TokenView.as_view()), name="token"),
    path(
        "meso/oauth/revoke_token/",
        views.gated(dot.RevokeTokenView.as_view()),
        name="revoke-token",
    ),
    path(
        "meso/oauth/register/",
        views.RegistrationView.as_view(),
        name="dcr-register",
    ),
    path(
        "meso/oauth/register/<str:client_id>/",
        views.RegistrationManagementView.as_view(),
        name="dcr-register-management",
    ),
]

connector_patterns = [
    path(
        "meso/settings/connected-apps/",
        views.ConnectedAppsView.as_view(),
        name="connected_apps",
    ),
    path(
        "meso/settings/connected-apps/<str:client_id>/revoke/",
        views.ConnectedAppRevokeView.as_view(),
        name="connected_app_revoke",
    ),
]

urlpatterns = [
    path("", include((oauth_patterns, "oauth2_provider"))),
    path("", include((connector_patterns, "meso_connector"))),
]
