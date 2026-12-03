"""Prune the MCP connector's OAuth tables (#754).

Removes expired/revoked/idle tokens (django-oauth-toolkit's ``cleartokens``
logic) and dynamically registered clients that never completed an
authorisation within 24 hours of registering. Idempotent; scheduled daily by
django-q2 (``meso.tasks.prune_oauth``, registered by migration 0068).

    manage.py meso_prune_oauth
    manage.py meso_prune_oauth --dry-run    # count clients, change nothing
"""

from django.core.management.base import BaseCommand

from store_project.meso.connector.oauth.housekeeping import prune


class Command(BaseCommand):
    help = "Prune expired OAuth tokens and never-authorised dynamic clients."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report how many clients would be removed; change nothing.",
        )

    def handle(self, *args, **options):
        result = prune(dry_run=options["dry_run"])
        if options["dry_run"]:
            self.stdout.write(
                f"{result['clients']} never-authorised client(s) would be removed "
                "(dry run — no changes)."
            )
            return
        self.stdout.write(
            self.style.SUCCESS(
                f"Pruned expired tokens and {result['clients']} never-authorised client(s)."
            )
        )
