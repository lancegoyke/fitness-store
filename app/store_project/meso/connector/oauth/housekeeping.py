"""Pruning for the MCP connector's OAuth tables (#754).

Claude registers a brand-new client on every fresh connection and many never
get as far as an authorisation, so ``oauth2_provider_application`` would grow
without bound. ``prune`` does two things:

1. the library's ``clear_expired``: expired and revoked tokens, orphaned and
   idle (90 days past expiry) refresh tokens, expired grants;
2. deletes dynamically registered clients older than 24 hours that never
   completed an authorisation (no grant, no access or refresh token for a
   user). Deleting a client cascades to its registration token.

Manually created and CIMD clients are never touched.
"""

from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from oauth2_provider.models import clear_expired
from oauth2_provider.models import get_access_token_model
from oauth2_provider.models import get_application_model
from oauth2_provider.models import get_grant_model
from oauth2_provider.models import get_refresh_token_model

UNAUTHORISED_CLIENT_MAX_AGE = timedelta(hours=24)


def stale_unauthorised_clients():
    """DCR clients past the grace period with no authorisation ever recorded."""
    Application = get_application_model()
    cutoff = timezone.now() - UNAUTHORISED_CLIENT_MAX_AGE
    return (
        Application.objects.filter(
            registration_source=Application.RegistrationSource.DCR,
            created__lt=cutoff,
        )
        .exclude(pk__in=get_grant_model().objects.values("application_id"))
        .exclude(
            pk__in=get_access_token_model()
            .objects.filter(user__isnull=False)
            .values("application_id")
        )
        .exclude(pk__in=get_refresh_token_model().objects.values("application_id"))
    )


def prune(dry_run: bool = False) -> dict:
    """Run the sweep; with ``dry_run`` only count what would go.

    Returns ``{"clients": n}``; the token sweep reports through the library's
    own logging.
    """
    # Chosen from the state *before* the token sweep: a client whose only
    # tokens expire away in clear_expired() did authorise once, so it must not
    # look "never authorised" afterwards.
    stale_ids = list(stale_unauthorised_clients().values_list("pk", flat=True))
    if dry_run:
        return {"clients": len(stale_ids)}
    clear_expired()
    with transaction.atomic():
        get_application_model().objects.filter(pk__in=stale_ids).delete()
    return {"clients": len(stale_ids)}
