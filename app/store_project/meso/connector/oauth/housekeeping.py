"""Pruning for the MCP connector's OAuth tables (#754).

Claude registers a brand-new client on every fresh connection and many never
get as far as an authorisation, so ``oauth2_provider_application`` would grow
without bound. ``prune`` does two independent things:

1. the library's ``clear_expired``: expired and revoked tokens, orphaned and
   idle (90 days past expiry) refresh tokens, expired grants;
2. deletes dynamically registered clients older than 24 hours that nobody ever
   authorised: no ``ConnectorAuthorisation`` row and no grant or user token.

A client someone authorised is never deleted here, however long its tokens
have been gone (``ConnectorAuthorisation`` outlives them). Selection locks the
candidate rows and the exclusions are re-applied to the locked rows before the
delete, all in one transaction, so a consent landing in between wins: on
Postgres the authorisation insert needs a share lock on the client row and waits
for the sweep, then fails its foreign key if the client is gone.

Manually created clients are never touched.
"""

from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from oauth2_provider.models import clear_expired
from oauth2_provider.models import get_access_token_model
from oauth2_provider.models import get_application_model
from oauth2_provider.models import get_grant_model
from oauth2_provider.models import get_refresh_token_model

from store_project.meso.models import ConnectorAuthorisation

UNAUTHORISED_CLIENT_MAX_AGE = timedelta(hours=24)


def _unauthorised_dcr_clients():
    Application = get_application_model()
    cutoff = timezone.now() - UNAUTHORISED_CLIENT_MAX_AGE
    return (
        Application.objects.filter(
            registration_source=Application.RegistrationSource.DCR,
            created__lt=cutoff,
        )
        .exclude(pk__in=ConnectorAuthorisation.objects.values("application_id"))
        .exclude(pk__in=get_grant_model().objects.values("application_id"))
        .exclude(
            pk__in=get_access_token_model()
            .objects.filter(user__isnull=False)
            .values("application_id")
        )
        .exclude(pk__in=get_refresh_token_model().objects.values("application_id"))
    )


def select_stale_clients() -> list[int]:
    """Lock and return the ids of the clients that may be deleted.

    Must run inside ``transaction.atomic()``: the ``select_for_update`` locks
    last until it ends.
    """
    return list(
        _unauthorised_dcr_clients().select_for_update().values_list("pk", flat=True)
    )


def delete_stale_clients(ids: list[int]) -> int:
    """Delete those of ``ids`` that are *still* unauthorised; return how many.

    The exclusions are applied again to the (locked) rows, so anything that
    gained an authorisation, grant or token since selection survives.
    """
    still = list(
        _unauthorised_dcr_clients().filter(pk__in=ids).values_list("pk", flat=True)
    )
    if still:
        get_application_model().objects.filter(pk__in=still).delete()
    return len(still)


def prune(dry_run: bool = False) -> dict:
    """Run the sweep; with ``dry_run`` only count what would go.

    Returns ``{"clients": n}``; the token sweep reports through the library's
    own logging.
    """
    if dry_run:
        return {"clients": _unauthorised_dcr_clients().count()}
    clear_expired()
    with transaction.atomic():
        ids = select_stale_clients()
        deleted = delete_stale_clients(ids)
    return {"clients": deleted}
