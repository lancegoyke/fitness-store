"""Removing listed inactive accounts: the re-checks, the export and the delete."""

import json
import os
import secrets
import stat
import uuid
from datetime import date
from datetime import timedelta
from io import StringIO

import pytest
from allauth.account.models import EmailAddress
from allauth.account.models import EmailConfirmation
from allauth.socialaccount.models import SocialAccount
from django.apps import apps
from django.conf import settings
from django.contrib.admin.models import ADDITION
from django.contrib.admin.models import CHANGE
from django.contrib.admin.models import DELETION
from django.contrib.admin.models import LogEntry
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import Group
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db import models

from store_project.challenges.models import Challenge
from store_project.challenges.models import Record
from store_project.meso.models import CoachProfile
from store_project.notifications.models import SentEmail
from store_project.users.factories import UserFactory
from store_project.users.management.commands.remove_inactive_accounts import (
    ALLOWED_RELATIONS,
)
from store_project.users.management.commands.remove_inactive_accounts import snapshot_of
from store_project.users.management.commands.require_new_passwords import (
    HISTORY_MESSAGE,
)
from store_project.users.models import User

pytestmark = pytest.mark.django_db


def inactive(**fields):
    """An account that holds nothing: cleared password, unverified, never back."""
    fields = {"name": "", "password": make_password(None), **fields}
    user = UserFactory(**fields)
    user.last_login = user.date_joined + timedelta(seconds=5)
    user.save(update_fields=["last_login"])
    EmailAddress.objects.create(user=user, email=user.email, primary=True)
    LogEntry.objects.create(
        user=user,
        content_type=ContentType.objects.get_for_model(User),
        object_id=str(user.pk),
        object_repr=str(user.pk),
        action_flag=CHANGE,
        change_message=HISTORY_MESSAGE,
    )
    return user


@pytest.fixture
def admin():
    return UserFactory(
        is_staff=True, is_superuser=True, username="root", email="root@example.com"
    )


@pytest.fixture
def ids_file(tmp_path):
    def write(*users, extra=()):
        path = tmp_path / "ids.txt"
        lines = [str(u.pk) for u in users] + list(extra)
        path.write_text("\n".join(lines) + "\n")
        return str(path)

    return write


def run(*args):
    out = StringIO()
    call_command("remove_inactive_accounts", *args, stdout=out)
    return out.getvalue()


def apply(ids, tmp_path, *extra, expect=100):
    export = tmp_path / f"export-{uuid.uuid4().hex}.json"
    return run(
        "--ids",
        ids,
        "--expect",
        str(expect),
        "--export",
        str(export),
        "--apply",
        *extra,
    )


def exists(user):
    return User.objects.filter(pk=user.pk).exists()


def test_dry_run_is_the_default_and_changes_nothing(ids_file, tmp_path):
    user = inactive()
    before = (
        User.objects.count(),
        EmailAddress.objects.count(),
        LogEntry.objects.count(),
    )
    out = run("--ids", ids_file(user), "--export", str(tmp_path / "e.json"))
    assert "Removable: 1" in out
    assert "Dry run. Nothing changed." in out
    assert before == (
        User.objects.count(),
        EmailAddress.objects.count(),
        LogEntry.objects.count(),
    )


def test_apply_removes_the_account_its_address_rows_and_history(
    admin, ids_file, tmp_path
):
    user = inactive()
    keep = inactive()
    out = apply(ids_file(user), tmp_path)
    assert "Removed accounts: 1" in out
    assert not exists(user)
    assert exists(keep)
    assert not EmailAddress.objects.filter(user_id=user.pk).exists()
    assert not LogEntry.objects.filter(user_id=user.pk).exists()
    summary = LogEntry.objects.get(user=admin, action_flag=DELETION)
    assert summary.object_repr == "1 accounts"


def test_second_apply_removes_nothing(admin, ids_file, tmp_path):
    user = inactive()
    ids = ids_file(user)
    apply(ids, tmp_path)
    out = apply(ids, tmp_path)
    assert "Skipped, not found: 1" in out
    assert "Nothing to remove." in out


def test_unknown_and_duplicate_ids(ids_file, tmp_path):
    user = inactive()
    out = run(
        "--ids", ids_file(user, user, extra=["00000000-0000-0000-0000-000000000000"])
    )
    assert "Listed: 2" in out
    assert "Skipped, not found: 1" in out
    assert "Removable: 1" in out


def test_a_line_that_is_not_an_id_stops_the_run(ids_file):
    with pytest.raises(CommandError, match="not account ids"):
        run("--ids", ids_file(extra=["nonsense"]))


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda u: setattr(u, "is_staff", True), "staff or superuser"),
        (lambda u: setattr(u, "is_superuser", True), "staff or superuser"),
        (lambda u: setattr(u, "is_active", False), "deactivated"),
        (
            lambda u: setattr(u, "email", "someone@demo.invalid"),
            "address ends in .invalid",
        ),
        (lambda u: u.set_password(secrets.token_urlsafe()), "has a usable password"),
        (
            lambda u: setattr(u, "last_login", u.date_joined + timedelta(hours=2)),
            "signed in after joining",
        ),
        (
            lambda u: setattr(u, "stripe_customer_id", "cus_123"),
            "has a Stripe customer id",
        ),
        (lambda u: setattr(u, "name", "Someone"), "has a name"),
        (lambda u: setattr(u, "first_name", "Some"), "has other profile data"),
        (lambda u: setattr(u, "last_name", "One"), "has other profile data"),
        (lambda u: setattr(u, "birthday", date(1990, 1, 1)), "has other profile data"),
        (lambda u: setattr(u, "sex", User.Sex.FEMALE), "has other profile data"),
        (lambda u: setattr(u, "points", 3), "has other profile data"),
    ],
)
def test_each_account_field_reason_skips(change, reason, admin, ids_file, tmp_path):
    user = inactive()
    change(user)
    user.save()
    out = apply(ids_file(user), tmp_path)
    assert f"Skipped, {reason}: 1" in out
    assert exists(user)


def test_never_signed_in_is_removable(admin, ids_file, tmp_path):
    user = inactive()
    User.objects.filter(pk=user.pk).update(last_login=None)
    apply(ids_file(user), tmp_path)
    assert not exists(user)


def test_verified_address_skips(admin, ids_file, tmp_path):
    user = inactive()
    EmailAddress.objects.filter(user=user).update(verified=True)
    out = apply(ids_file(user), tmp_path)
    assert "Skipped, has a verified email address: 1" in out
    assert exists(user)


def test_permission_and_group_skip(admin, ids_file, tmp_path):
    with_perm, with_group = inactive(), inactive()
    with_perm.user_permissions.add(Permission.objects.first())
    with_group.groups.add(Group.objects.create(name="comped-test"))
    out = apply(ids_file(with_perm, with_group), tmp_path)
    assert "Skipped, has a permission or group: 2" in out
    assert exists(with_perm) and exists(with_group)


@pytest.mark.parametrize("kind", ["google", "coach", "record"])
def test_rows_in_other_models_skip(kind, admin, ids_file, tmp_path):
    user = inactive()
    if kind == "google":
        SocialAccount.objects.create(user=user, provider="google", uid="1")
    elif kind == "coach":
        CoachProfile.objects.create(user=user)
    else:
        challenge = Challenge.objects.create(name="C", slug="c", description="x")
        Record.objects.create(
            challenge=challenge, user=user, time_score=timedelta(minutes=5)
        )
    out = apply(ids_file(user), tmp_path)
    assert "Skipped, has related rows: 1" in out
    assert exists(user)


def test_other_admin_history_skips(admin, ids_file, tmp_path):
    created, author = inactive(), inactive()
    LogEntry.objects.create(
        user=admin,
        content_type=ContentType.objects.get_for_model(User),
        object_id=str(created.pk),
        object_repr="x",
        action_flag=ADDITION,
    )
    LogEntry.objects.create(
        user=author,
        content_type=ContentType.objects.get_for_model(Challenge),
        object_id="1",
        object_repr="x",
        action_flag=CHANGE,
    )
    out = apply(ids_file(created, author), tmp_path)
    assert "Skipped, has admin history: 2" in out
    assert exists(created) and exists(author)


def test_mail_sent_to_the_account_does_not_protect_it(admin, ids_file, tmp_path):
    user = inactive()
    sent = SentEmail.objects.create(
        ses_message_id="m-1", recipient=user.email, user=user
    )
    apply(ids_file(user), tmp_path)
    assert not exists(user)
    sent.refresh_from_db()
    assert sent.user_id is None


def test_allow_name_permits_only_the_name(admin, ids_file, tmp_path):
    named = inactive(name="Some Name")
    named_and_more = inactive(name="Some Name", first_name="Some")
    out = apply(ids_file(named, named_and_more), tmp_path, "--allow-name")
    assert not exists(named)
    assert exists(named_and_more)
    assert "Skipped, has other profile data: 1" in out


def signed_in_later(**fields):
    """An inactive account whose only mark is a sign-in a day after joining."""
    user = inactive(**fields)
    User.objects.filter(pk=user.pk).update(
        last_login=user.date_joined + timedelta(days=1)
    )
    return user


def test_allow_later_sign_in_removes_an_account_that_only_signed_in_later(
    admin, ids_file, tmp_path
):
    user = signed_in_later()
    out = apply(ids_file(user), tmp_path, "--allow-later-sign-in")
    assert "Removed accounts: 1" in out
    assert not exists(user)


def test_without_allow_later_sign_in_a_later_sign_in_still_skips(
    admin, ids_file, tmp_path
):
    user = signed_in_later()
    out = apply(ids_file(user), tmp_path)
    assert "Skipped, signed in after joining: 1" in out
    assert exists(user)


def add_verified(user):
    EmailAddress.objects.filter(user=user).update(verified=True)


def add_stripe(user):
    User.objects.filter(pk=user.pk).update(stripe_customer_id="cus_123")


def add_related(user):
    SocialAccount.objects.create(user=user, provider="google", uid=str(user.pk))


def add_name(user):
    User.objects.filter(pk=user.pk).update(name="Some Name")


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (add_verified, "has a verified email address"),
        (add_stripe, "has a Stripe customer id"),
        (add_related, "has related rows"),
        (add_name, "has a name"),
    ],
)
def test_allow_later_sign_in_keeps_every_other_check(
    change, reason, admin, ids_file, tmp_path
):
    user = signed_in_later()
    change(user)
    out = apply(ids_file(user), tmp_path, "--allow-later-sign-in")
    assert f"Skipped, {reason}: 1" in out
    assert "Skipped, signed in after joining" not in out
    assert exists(user)


def test_allow_name_and_allow_later_sign_in_are_independent(admin, ids_file, tmp_path):
    later = signed_in_later()
    named = inactive(name="Some Name")
    both = signed_in_later(name="Some Name")
    ids = ids_file(later, named, both)

    out = apply(ids, tmp_path, "--allow-name")
    assert "Skipped, signed in after joining: 2" in out
    assert "Skipped, has a name" not in out
    assert not exists(named)
    assert exists(later) and exists(both)

    out = apply(ids, tmp_path, "--allow-later-sign-in")
    assert "Skipped, has a name: 1" in out
    assert "Skipped, signed in after joining" not in out
    assert not exists(later)
    assert exists(both)

    out = apply(ids, tmp_path, "--allow-name", "--allow-later-sign-in")
    assert "Removed accounts: 1" in out
    assert not exists(both)


def test_allow_later_sign_in_does_not_loosen_the_snapshot(admin, ids_file, tmp_path):
    user = inactive()
    path = tmp_path / "snap.json"
    path.write_text(json.dumps({str(user.pk): snapshot_of(user)}))
    User.objects.filter(pk=user.pk).update(
        last_login=user.date_joined + timedelta(days=1)
    )
    out = apply(
        ids_file(user), tmp_path, "--allow-later-sign-in", "--snapshot", str(path)
    )
    assert "Skipped, changed since the snapshot: 1" in out
    assert exists(user)


def test_snapshot_skips_accounts_that_changed(admin, ids_file, tmp_path):
    same, signed_in, new_email, new_password = (inactive() for _ in range(4))
    snapshot = {
        str(u.pk): snapshot_of(u) for u in (same, signed_in, new_email, new_password)
    }
    path = tmp_path / "snap.json"
    path.write_text(json.dumps(snapshot))
    User.objects.filter(pk=signed_in.pk).update(
        last_login=signed_in.date_joined + timedelta(minutes=10)
    )
    User.objects.filter(pk=new_email.pk).update(email="other@example.com")
    User.objects.filter(pk=new_password.pk).update(
        password=make_password(secrets.token_urlsafe())
    )
    unlisted = inactive()
    out = apply(
        ids_file(same, signed_in, new_email, new_password, unlisted),
        tmp_path,
        "--snapshot",
        str(path),
    )
    assert "Skipped, changed since the snapshot: 4" in out
    assert not exists(same)
    assert all(exists(u) for u in (signed_in, new_email, new_password, unlisted))


def test_apply_needs_expect_and_export(ids_file, tmp_path):
    ids = ids_file(inactive())
    with pytest.raises(CommandError, match="--expect"):
        run("--ids", ids, "--export", str(tmp_path / "e.json"), "--apply")
    with pytest.raises(CommandError, match="--export"):
        run("--ids", ids, "--expect", "5", "--apply")


def test_expect_refuses_a_larger_delete(admin, ids_file, tmp_path):
    users = [inactive() for _ in range(3)]
    with pytest.raises(CommandError, match="more than --expect 2"):
        apply(ids_file(*users), tmp_path, expect=2)
    assert all(exists(u) for u in users)


def test_export_round_trip_restores_the_account(admin, ids_file, tmp_path):
    user = inactive()
    address = EmailAddress.objects.get(user=user)
    EmailConfirmation.objects.create(email_address=address, key="k" * 20)
    SentEmail.objects.create(ses_message_id="m-2", recipient=user.email, user=user)
    export = tmp_path / "export.json"
    run("--ids", ids_file(user), "--expect", "1", "--export", str(export), "--apply")
    assert not exists(user)
    assert stat.S_IMODE(os.stat(export).st_mode) == 0o600

    call_command("loaddata", str(export), verbosity=0)
    restored = User.objects.get(pk=user.pk)
    assert restored.email == user.email
    assert EmailAddress.objects.get(pk=address.pk).user_id == user.pk
    assert EmailConfirmation.objects.filter(email_address=address).exists()
    assert LogEntry.objects.filter(user=user, change_message=HISTORY_MESSAGE).exists()
    assert SentEmail.objects.get(ses_message_id="m-2").user_id == user.pk


def test_apply_is_all_or_nothing(admin, ids_file, tmp_path, monkeypatch):
    users = [inactive() for _ in range(2)]

    def fail(self, count):
        raise RuntimeError("boom")

    monkeypatch.setattr(
        "store_project.users.management.commands.remove_inactive_accounts.Command.write_summary",
        fail,
    )
    err = StringIO()
    export = tmp_path / "export.json"
    with pytest.raises(RuntimeError):
        call_command(
            "remove_inactive_accounts",
            "--ids",
            ids_file(*users),
            "--expect",
            "5",
            "--export",
            str(export),
            "--apply",
            stdout=StringIO(),
            stderr=err,
        )
    assert all(exists(u) for u in users)
    assert "were NOT removed" in err.getvalue()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("related_name", [None, "+"])
def test_a_relation_added_later_protects_the_account(related_name, ids_file, tmp_path):
    """A model the command has never heard of still makes the account ineligible.

    That includes one whose reverse relation is hidden (``related_name="+"``).
    """
    LaterNote = type(
        "LaterNote",
        (models.Model,),
        {
            "__module__": __name__,
            "user": models.ForeignKey(
                settings.AUTH_USER_MODEL,
                on_delete=models.CASCADE,
                related_name=related_name,
            ),
            "Meta": type("Meta", (), {"app_label": "users"}),
        },
    )

    try:
        with connection.schema_editor() as editor:
            editor.create_model(LaterNote)
        user = inactive()
        UserFactory(
            is_superuser=True, is_staff=True, username="r2", email="r2@example.com"
        )
        LaterNote.objects.create(user=user)
        out = apply(ids_file(user), tmp_path)
        assert "Skipped, has related rows: 1" in out
        assert exists(user)
    finally:
        with connection.schema_editor() as editor:
            editor.delete_model(LaterNote)
        del apps.all_models["users"]["laternote"]
        apps.clear_cache()


def test_output_holds_no_addresses(admin, ids_file, tmp_path):
    user = inactive()
    out = apply(ids_file(user), tmp_path)
    assert user.email not in out
    assert "@" not in LogEntry.objects.get(action_flag=DELETION).change_message


def test_an_existing_export_file_is_refused_and_left_alone(admin, ids_file, tmp_path):
    user = inactive()
    export = tmp_path / "export.json"
    export.write_text("earlier export")
    for extra in ([], ["--expect", "1", "--apply"]):
        with pytest.raises(CommandError, match="already exists"):
            run("--ids", ids_file(user), "--export", str(export), *extra)
    assert export.read_text() == "earlier export"
    assert exists(user)


def test_a_symlink_export_path_is_refused(ids_file, tmp_path):
    target = tmp_path / "target.json"
    target.write_text("keep")
    link = tmp_path / "link.json"
    link.symlink_to(target)
    with pytest.raises(CommandError, match="already exists"):
        run("--ids", ids_file(inactive()), "--export", str(link))
    assert target.read_text() == "keep"


def test_a_dry_run_export_is_labelled(ids_file, tmp_path):
    out = run("--ids", ids_file(inactive()), "--export", str(tmp_path / "d.json"))
    assert "(dry-run export: nothing was removed)" in out


def test_a_delete_reaching_an_unexpected_model_is_refused(
    admin, ids_file, tmp_path, monkeypatch
):
    """If the relation walk ever lets a row through, the collector check stops it."""
    module = "store_project.users.management.commands.remove_inactive_accounts"
    monkeypatch.setattr(
        f"{module}.ALLOWED_RELATIONS",
        frozenset({("socialaccount.SocialAccount", "user")}) | ALLOWED_RELATIONS,
    )
    user = inactive()
    SocialAccount.objects.create(user=user, provider="google", uid="2")
    with pytest.raises(CommandError, match="would also reach: socialaccount"):
        apply(ids_file(user), tmp_path)
    assert exists(user)
    assert SocialAccount.objects.filter(user=user).exists()
