from django.contrib.admin.models import CHANGE
from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import UNUSABLE_PASSWORD_PREFIX
from django.contrib.auth.hashers import make_password
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand
from django.db import transaction

User = get_user_model()

# Written to each cleared account's admin history. It is also how a second run
# knows the first one happened, so don't reword it.
HISTORY_MESSAGE = "Password cleared by require_new_passwords."


class Command(BaseCommand):
    help = (
        "Clear the password of every account except staff and superusers, so each "
        "must set a new one through the password-reset page. Dry run unless "
        "--apply is given. Acts once: later runs change nothing, so passwords set "
        "since then are kept."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Clear the passwords (default: only print the counts)",
        )

    @transaction.atomic
    def handle(self, *args, **options):
        apply = options["apply"]

        accounts = User.objects.order_by("pk")
        if apply:
            # Holds off password changes, and a second copy of this command,
            # until commit. The history check below must come after it.
            accounts = accounts.select_for_update(no_key=True)
        accounts = list(accounts.only("pk", "password", "is_staff", "is_superuser"))

        without = [
            u for u in accounts if u.password.startswith(UNUSABLE_PASSWORD_PREFIX)
        ]
        usable = [
            u for u in accounts if not u.password.startswith(UNUSABLE_PASSWORD_PREFIX)
        ]
        staff = [u for u in usable if u.is_staff or u.is_superuser]
        to_clear = [u for u in usable if not (u.is_staff or u.is_superuser)]

        self.stdout.write(f"Accounts: {len(accounts)}")
        self.stdout.write(f"Skipped, no usable password already: {len(without)}")
        self.stdout.write(f"Skipped, staff or superuser: {len(staff)}")

        content_type = ContentType.objects.get_for_model(User)
        if LogEntry.objects.filter(
            content_type=content_type, change_message=HISTORY_MESSAGE
        ).exists():
            self.stdout.write(
                f"Skipped, password set since the earlier run: {len(to_clear)}"
            )
            self.stdout.write("Already applied. Nothing changed.")
            return

        if not apply:
            self.stdout.write(f"Would clear: {len(to_clear)}")
            self.stdout.write("Dry run. Nothing changed. Use --apply to act.")
            return

        for user in to_clear:
            user.password = make_password(None)
        User.objects.bulk_update(to_clear, ["password"], batch_size=500)
        LogEntry.objects.bulk_create(
            [
                LogEntry(
                    user=user,
                    content_type=content_type,
                    object_id=str(user.pk),
                    object_repr=str(user.pk),
                    action_flag=CHANGE,
                    change_message=HISTORY_MESSAGE,
                )
                for user in to_clear
            ],
            batch_size=500,
        )
        self.stdout.write(f"Cleared: {len(to_clear)}")
