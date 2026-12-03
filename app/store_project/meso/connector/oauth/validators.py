"""OAuth validator for the MCP connector: no tokens from a revoked grant (#754).

oauthlib runs ``validate_code`` -> ``save_token`` -> ``invalidate_authorization_code``
for an authorization-code exchange (``oauthlib/oauth2/rfc6749/grant_types/
authorization_code.py`` ``create_token_response``, ``save_token`` at line 314,
``invalidate_authorization_code`` at 315). The library does the first in no
transaction, saves the tokens in ``save_bearer_token`` (its own
``transaction.atomic()``, ``oauth2_validators.py`` ~882-891) and only then
deletes the grant, raising ``InvalidGrantError`` if it is already gone (~489-497)
-- after the tokens have committed. So a revoke that deletes the grant between
``validate_code`` and ``save_bearer_token`` would leave a live token pair.

Here the grant row is locked inside the same transaction that inserts the
tokens, and the exchange fails with ``invalid_grant`` if it no longer exists.
Revoke deletes grants first, in its own transaction, so it either waits for this
transaction (and then removes the tokens we just wrote) or runs first (and we
refuse to issue).
"""

from django.db import router
from django.db import transaction
from oauth2_provider.models import get_access_token_model
from oauth2_provider.models import get_grant_model
from oauth2_provider.oauth2_validators import OAuth2Validator
from oauthlib.oauth2.rfc6749.errors import InvalidGrantError


class ConnectorValidator(OAuth2Validator):
    def save_bearer_token(self, token, request, *args, **kwargs):
        if getattr(request, "grant_type", None) != "authorization_code":
            return super().save_bearer_token(token, request, *args, **kwargs)
        using = router.db_for_write(get_access_token_model())
        with transaction.atomic(using=using):
            locked = list(
                get_grant_model()
                .objects.select_for_update()
                .filter(code=request.code, application=request.client)
            )
            if not locked:
                raise InvalidGrantError(request=request)
            return super().save_bearer_token(token, request, *args, **kwargs)
