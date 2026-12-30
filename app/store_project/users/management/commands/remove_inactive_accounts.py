"""Remove listed accounts that hold nothing and never did anything.

The list of ids comes from outside (``--ids``). The command decides nothing on
its own: it re-checks every listed account when it runs and removes only those
that still show no sign of use. Anything it can't vouch for is skipped and
counted, never removed.

The relation check is generic: every model that points at the user model makes
an account ineligible as soon as it has a row for it, unless that model is in
:data:`ALLOWED_RELATIONS`. A relation added to the code later therefore protects
accounts without any change here.
"""

import hashlib
import json
import os
from collections import Counter
from collections import defaultdict
from datetime import timedelta
from pathlib import Path

from allauth.account.models import EmailAddress
from allauth.account.models import EmailConfirmation
from django.contrib.admin.models import DELETION
from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import UNUSABLE_PASSWORD_PREFIX
from django.contrib.contenttypes.models import ContentType
from django.core import serializers
from django.core.management.base import BaseCommand
from django.core.management.base import CommandError
from django.db import DEFAULT_DB_ALIAS
from django.db import transaction
from django.db.models.deletion import Collector

from store_project.notifications.models import PushNotification
from store_project.notifications.models import SentEmail

from .require_new_passwords import HISTORY_MESSAGE

User = get_user_model()

# A sign-in this long after joining counts as coming back. allauth signs a new
# account in at once, so a last_login inside this window is the sign-up itself.
RETURN_WINDOW = timedelta(hours=1)

# (app_label.Model, field) pairs that may hold rows for a removable account.
# They record what was done *to* the account, not by it. Keep this short.
ALLOWED_RELATIONS = frozenset(
    {
        ("account.EmailAddress", "user"),
        ("admin.LogEntry", "user"),  # only require_new_passwords rows, see below
        ("notifications.SentEmail", "user"),
        ("notifications.PushNotification", "user"),
    }
)

# Every model the delete may remove or update rows of. Checked against what
# Django's own deletion collector finds, just before deleting.
EXPECTED_DELETES = {
    User,
    EmailAddress,
    EmailConfirmation,
    LogEntry,
    User.groups.through,
    User.user_permissions.through,
}
EXPECTED_UPDATES = {SentEmail, PushNotification}

SUMMARY_MESSAGE = "Inactive accounts removed by remove_inactive_accounts."

REASONS = {
    "unknown": "not found",
    "staff": "staff or superuser",
    "deactivated": "deactivated",
    "reserved_address": "address ends in .invalid",
    "usable_password": "has a usable password",
    "verified": "has a verified email address",
    "returned": "signed in after joining",
    "stripe": "has a Stripe customer id",
    "name": "has a name",
    "profile": "has other profile data",
    "permission": "has a permission or group",
    "related": "has related rows",
    "admin_history": "has admin history",
    "changed": "changed since the snapshot",
}


def email_hash(email):
    return hashlib.sha256((email or "").encode()).hexdigest()


def snapshot_of(user):
    """The fields a snapshot file records for one account."""
    return {
        "last_login": user.last_login.isoformat() if user.last_login else None,
        "date_joined": user.date_joined.isoformat(),
        "email_sha256": email_hash(user.email),
        "password_usable": not user.password.startswith(UNUSABLE_PASSWORD_PREFIX),
    }


def user_relations():
    """Every (model, field name) that points at the user model, M2M included.

    Reverse relations come from ``User._meta.get_fields(include_hidden=True)``,
    so a relation declared with ``related_name="+"`` counts too. The user's own
    many-to-many fields are read through their join tables.
    """
    relations = []
    reverse = [
        f
        for f in User._meta.get_fields(include_hidden=True)
        if f.auto_created and not f.concrete and f.is_relation
    ]
    for rel in reverse:
        if rel.many_to_many:
            through = rel.through
            field = next(
                f
                for f in through._meta.fields
                if f.is_relation and f.related_model is User
            )
            relations.append((through, field.name))
        else:
            relations.append((rel.related_model, rel.field.name))
    for field in User._meta.many_to_many:
        through = getattr(User, field.name).through
        relations.append((through, "user"))
    return list(dict.fromkeys(relations))


def label(model, field_name):
    return (model._meta.label, field_name)


class Command(BaseCommand):
    help = (
        "Remove the listed accounts that hold nothing and never signed in again "
        "after joining. Every account is re-checked first; any sign of use skips "
        "it. Dry run unless --apply is given."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--ids", required=True, help="File with one account id per line"
        )
        parser.add_argument(
            "--expect",
            type=int,
            help="Refuse to apply if more than this many accounts would be removed",
        )
        parser.add_argument(
            "--snapshot",
            help="JSON file of per-account state; skip any account that changed",
        )
        parser.add_argument(
            "--export",
            help="Write the rows that would be removed to this file (loaddata format)",
        )
        parser.add_argument(
            "--allow-name",
            action="store_true",
            help="Don't skip an account only because its name field is filled",
        )
        parser.add_argument(
            "--allow-later-sign-in",
            action="store_true",
            help=(
                "Don't skip an account only because it signed in again after"
                " joining. Every other check still applies. Meant for a short,"
                " separately reviewed list of ids."
            ),
        )
        parser.add_argument("--apply", action="store_true", help="Remove the accounts")

    def handle(self, *args, **options):
        apply = options["apply"]
        if apply and options["expect"] is None:
            raise CommandError("--apply needs --expect.")
        if apply and not options["export"]:
            raise CommandError("--apply needs --export.")

        export = options["export"]
        if export and os.path.lexists(export):
            raise CommandError(
                f"{export} already exists. Choose a new --export path; an earlier"
                " export may be the only copy of removed rows."
            )

        ids = self.read_ids(options["ids"])
        snapshot = self.read_snapshot(options["snapshot"])
        self.export_written = False
        try:
            with transaction.atomic():
                self.run(ids, snapshot, options)
        except BaseException:
            if self.export_written:
                self.stderr.write(
                    f"The run failed and was rolled back. {export} describes rows"
                    " that were NOT removed."
                )
            raise

    def read_ids(self, path):
        ids, invalid = [], 0
        for line in Path(path).read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                ids.append(User._meta.pk.to_python(line))
            except Exception:  # noqa: BLE001 - a bad line is reported, not fatal
                invalid += 1
        if invalid:
            raise CommandError(f"{invalid} lines in --ids are not account ids.")
        return list(dict.fromkeys(ids))

    def read_snapshot(self, path):
        if not path:
            return None
        data = json.loads(Path(path).read_text())
        return {User._meta.pk.to_python(k): v for k, v in data.items()}

    def run(self, ids, snapshot, options):
        apply = options["apply"]
        users = User.objects.filter(pk__in=ids).order_by("pk")
        addresses = EmailAddress.objects.filter(user__in=ids)
        if apply:
            # Plain FOR UPDATE, not no_key: the rows are about to be deleted,
            # and this also holds off any new row that would point at them
            # (its foreign-key check needs KEY SHARE) until commit.
            users = users.select_for_update()
            addresses = addresses.select_for_update()
        users = list(users)
        address_rows = list(addresses)

        reasons = defaultdict(set)
        found = {u.pk for u in users}
        for pk in ids:
            if pk not in found:
                reasons[pk].add("unknown")

        verified = {a.user_id for a in address_rows if a.verified}
        for user in users:
            reasons[user.pk] |= self.account_reasons(
                user,
                verified,
                snapshot,
                allow_name=options["allow_name"],
                allow_later_sign_in=options["allow_later_sign_in"],
            )
        related, permitted = self.with_related_rows(found)
        for pk in related:
            reasons[pk].add("related")
        for pk in permitted:
            reasons[pk].add("permission")
        for pk in self.with_admin_history(found):
            reasons[pk].add("admin_history")

        removable = [u for u in users if not reasons[u.pk]]
        skipped = [pk for pk in ids if reasons[pk]]

        counts = Counter(r for pk in skipped for r in reasons[pk])
        self.stdout.write(f"Listed: {len(ids)}")
        for key, text in REASONS.items():
            if counts[key]:
                self.stdout.write(f"Skipped, {text}: {counts[key]}")
        self.stdout.write(
            f"Skipped in all: {len(skipped)} (an account can have several reasons)"
        )
        self.stdout.write(f"Removable: {len(removable)}")

        expect = options["expect"]
        if expect is not None and len(removable) > expect:
            raise CommandError(
                f"{len(removable)} accounts would be removed, more than --expect {expect}."
                " Nothing changed."
            )

        pks = [u.pk for u in removable]
        self.check_collector(removable)
        if options["export"]:
            written = self.export(pks, options["export"])
            self.export_written = True
            note = "" if apply else " (dry-run export: nothing was removed)"
            self.stdout.write(f"Exported {written} rows to {options['export']}{note}")

        if not apply:
            self.stdout.write("Dry run. Nothing changed. Use --apply to act.")
            return
        if not removable:
            self.stdout.write("Nothing to remove.")
            return

        _, per_model = User.objects.filter(pk__in=pks).delete()
        for model_label, n in sorted(per_model.items()):
            if n:
                self.stdout.write(f"Removed {model_label}: {n}")
        self.write_summary(len(pks))

    def account_reasons(
        self, user, verified, snapshot, *, allow_name, allow_later_sign_in
    ):
        found = set()
        if not user.is_active:
            found.add("deactivated")
        if user.is_staff or user.is_superuser:
            found.add("staff")
        if (user.email or "").lower().endswith(".invalid"):
            found.add("reserved_address")
        if not user.password.startswith(UNUSABLE_PASSWORD_PREFIX):
            found.add("usable_password")
        if user.pk in verified:
            found.add("verified")
        if (
            user.last_login
            and user.last_login - user.date_joined > RETURN_WINDOW
            and not allow_later_sign_in
        ):
            found.add("returned")
        if user.stripe_customer_id:
            found.add("stripe")
        if user.name and not allow_name:
            found.add("name")
        if (
            user.first_name
            or user.last_name
            or user.birthday
            or user.sex != User.Sex.UNKNOWN
            or user.points
        ):
            found.add("profile")
        if snapshot is not None:
            recorded = snapshot.get(user.pk)
            if recorded is None or any(
                recorded.get(k) != v for k, v in snapshot_of(user).items()
            ):
                found.add("changed")
        return found

    def with_related_rows(self, pks):
        """Accounts with a row in any relation not in ALLOWED_RELATIONS.

        Returns ``(related, permitted)``: permissions and groups are user
        relations too, reported under their own reason.
        """
        flagged = set()
        perms = set()
        for model, field in user_relations():
            if label(model, field) in ALLOWED_RELATIONS:
                continue
            rows = model._base_manager.filter(**{f"{field}__in": pks})
            hits = set(rows.values_list(field, flat=True).distinct())
            if model in (User.groups.through, User.user_permissions.through):
                perms |= hits
            else:
                flagged |= hits
        return flagged, perms

    def with_admin_history(self, pks):
        """Accounts with admin LogEntry rows other than require_new_passwords'.

        That covers rows the account wrote (``user``) and rows about it
        (``object_id``), such as an account created or edited in the admin.
        """
        content_type = ContentType.objects.get_for_model(User)
        other = LogEntry.objects.exclude(change_message=HISTORY_MESSAGE)
        by = set(other.filter(user__in=pks).values_list("user_id", flat=True))
        about = other.filter(
            content_type=content_type, object_id__in=[str(pk) for pk in pks]
        ).values_list("object_id", flat=True)
        to_pk = {str(pk): pk for pk in pks}
        return by | {to_pk[o] for o in about}

    def check_collector(self, removable):
        """Refuse if the delete would reach any model outside the expected set."""
        if not removable:
            return
        collector = Collector(using=DEFAULT_DB_ALIAS)
        collector.collect(removable)
        deletes = {m for m, objs in collector.data.items() if objs}
        deletes |= {qs.model for qs in collector.fast_deletes if qs.exists()}
        updates = set()
        for (field, _value), batches in collector.field_updates.items():
            if any(
                len(b) if isinstance(b, (list, tuple, set)) else b.exists()
                for b in batches
            ):
                updates.add(field.model)
        unexpected = (deletes - EXPECTED_DELETES) | (updates - EXPECTED_UPDATES)
        if unexpected:
            names = ", ".join(sorted(m._meta.label for m in unexpected))
            raise CommandError(
                f"The delete would also reach: {names}. Nothing changed."
            )

    def export(self, pks, path):
        """Serialize every row the delete removes or updates, users first."""
        groups = [
            User.objects.filter(pk__in=pks).order_by("pk"),
            EmailAddress.objects.filter(user__in=pks).order_by("pk"),
            EmailConfirmation.objects.filter(email_address__user__in=pks).order_by(
                "pk"
            ),
            LogEntry.objects.filter(user__in=pks).order_by("pk"),
            SentEmail.objects.filter(user__in=pks).order_by("pk"),
            PushNotification.objects.filter(user__in=pks).order_by("pk"),
        ]
        objects = [obj for qs in groups for obj in qs]
        data = serializers.serialize("json", objects, indent=1).encode()
        # Holds email addresses: readable by the owner only. Never overwrite:
        # an earlier export may be the only copy of rows already removed.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags, 0o600)
        except FileExistsError:
            raise CommandError(f"{path} already exists. Nothing changed.") from None
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        return len(objects)

    def write_summary(self, count):
        admin = User.objects.filter(is_superuser=True).order_by("date_joined").first()
        if admin is None:
            self.stdout.write("No superuser to record the summary under.")
            return
        LogEntry.objects.create(
            user=admin,
            content_type=ContentType.objects.get_for_model(User),
            object_id="",
            object_repr=f"{count} accounts",
            action_flag=DELETION,
            change_message=SUMMARY_MESSAGE,
        )
        self.stdout.write(f"Removed accounts: {count}")
