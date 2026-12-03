"""OAuth validator for the MCP connector: no tokens for a revoked connection (#754).

oauthlib runs ``validate_code`` (or ``validate_refresh_token``) -> ``save_token``
-> ``invalidate_authorization_code`` for an exchange (``oauthlib/oauth2/rfc6749/
grant_types/authorization_code.py`` ``create_token_response``, ``save_token`` at
line 314, ``invalidate_authorization_code`` at 315). The library validates in no
transaction, saves the tokens in ``save_bearer_token`` (its own
``transaction.atomic()``, ``oauth2_validators.py`` ~882-891), and only then
deletes the grant, raising ``InvalidGrantError`` if it is already gone
(~489-497). For a refresh, ``validate_refresh_token`` (~1302-1380) checks the
refresh token and stashes it on ``request.refresh_token_instance`` and
``request.user``; ``save_bearer_token`` (~1058) re-reads it with
``select_for_update`` but never re-checks ``revoked``. So anything that lands
between validation and save (a revoke, an RFC 7009 revocation, a prune) would
leave a live token pair behind.

Here, inside the transaction that inserts the tokens, we lock the live
``ConnectorAuthorisation`` row and refuse with ``invalid_grant`` unless it is
unrevoked; for a code exchange we also lock the grant (as before); for a refresh
we lock the refresh token and re-check it is unrevoked and was created inside
the authorisation's ``valid_from`` window. Revoke locks the same authorisation
row first, so it either waits for us (and then deletes the tokens we wrote, and
``authenticate_request`` refuses anything created before ``revoked_at``'s
window anyway) or runs first (and we refuse to issue).
"""

from django.db import router
from django.db import transaction
from oauth2_provider.models import get_access_token_model
from oauth2_provider.models import get_grant_model
from oauth2_provider.models import get_refresh_token_model
from oauth2_provider.oauth2_validators import OAuth2Validator
from oauthlib.oauth2.rfc6749.errors import InvalidGrantError

from store_project.meso.models import ConnectorAuthorisation


class ConnectorValidator(OAuth2Validator):
    def save_bearer_token(self, token, request, *args, **kwargs):
        grant_type = getattr(request, "grant_type", None)
        using = router.db_for_write(get_access_token_model())
        with transaction.atomic(using=using):
            user = getattr(request, "user", None)
            if user is None or not getattr(user, "pk", None):
                raise InvalidGrantError(request=request)
            authorisation = (
                ConnectorAuthorisation.objects.select_for_update()
                .filter(application=request.client, user=user, revoked_at__isnull=True)
                .first()
            )
            if authorisation is None:
                raise InvalidGrantError(request=request)
            if grant_type == "authorization_code":
                locked = list(
                    get_grant_model()
                    .objects.select_for_update()
                    .filter(code=request.code, application=request.client)
                )
                if not locked:
                    raise InvalidGrantError(request=request)
            elif grant_type == "refresh_token":
                presented = getattr(request, "refresh_token_instance", None)
                current = (
                    get_refresh_token_model()
                    .objects.select_for_update()
                    .filter(
                        pk=getattr(presented, "pk", None),
                        revoked__isnull=True,
                        created__gte=authorisation.valid_from,
                    )
                    .first()
                )
                if current is None:
                    raise InvalidGrantError(request=request)
            return super().save_bearer_token(token, request, *args, **kwargs)
