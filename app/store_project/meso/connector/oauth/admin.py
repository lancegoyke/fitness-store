"""Keep django-oauth-toolkit's models out of the Django admin (#754).

Adding ``oauth2_provider`` to INSTALLED_APPS registers Application, AccessToken,
Grant, IDToken and RefreshToken in the admin, including an add form where
``skip_authorization`` can be set. Nothing here should be edited by hand, and
nothing should depend on the connector flag, so they are unregistered
unconditionally. Called from ``MesoConfig.ready``: ``ready()`` runs after the
admin app has autodiscovered every ``admin`` module, whatever the order of
INSTALLED_APPS, so the registrations exist by then.
"""

from django.contrib import admin
from django.contrib.admin.sites import NotRegistered
from oauth2_provider.models import get_access_token_model
from oauth2_provider.models import get_application_model
from oauth2_provider.models import get_grant_model
from oauth2_provider.models import get_id_token_model
from oauth2_provider.models import get_refresh_token_model


def unregister_library_admin():
    for getter in (
        get_application_model,
        get_access_token_model,
        get_grant_model,
        get_id_token_model,
        get_refresh_token_model,
    ):
        try:
            admin.site.unregister(getter())
        except NotRegistered:
            pass
