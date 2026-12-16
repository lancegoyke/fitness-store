"""django_q tasks may only run this project's own code.

The 2026-12-15 intrusion used the admin to create ``django_q.Schedule`` rows
pointing at ``subprocess.getoutput``, which the ``qcluster`` worker then ran
as a shell. These tests pin the guard that closes that path: a task or
schedule hook outside ``store_project.*`` can't be saved, and if one reaches
the queue anyway (admin "resubmit", a direct ``async_task`` call) it is swapped
for a stub that refuses to run.
"""

from unittest import mock

import pytest
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.urls import reverse
from django_q.models import Schedule
from django_q.tasks import async_task

from store_project.users import task_guard
from store_project.users.factories import UserFactory


@pytest.mark.parametrize(
    "path",
    [
        "store_project.meso.tasks.expire_sandboxes",
        "store_project.analytics.tasks.purge_expired_events",
    ],
)
def test_project_callables_are_allowed(path):
    assert task_guard.is_allowed(path)


@pytest.mark.parametrize(
    "path",
    [
        "subprocess.getoutput",
        "subprocess.check_output",
        "os.system",
        "builtins.exec",
        "django.core.management.call_command",
        "store_project_evil.run",
        "store_projectx.run",
        " store_project.meso.tasks.expire_sandboxes",
        "",
        None,
    ],
)
def test_other_callables_are_refused(path):
    assert not task_guard.is_allowed(path)


def test_callable_objects_are_judged_by_module():
    import subprocess

    from store_project.meso import tasks as meso_tasks

    assert task_guard.is_allowed(meso_tasks.expire_sandboxes)
    assert not task_guard.is_allowed(subprocess.getoutput)


@pytest.mark.django_db
def test_disallowed_queued_task_never_runs():
    # sync mode re-raises the task's exception: the stub's refusal surfaces.
    with mock.patch("subprocess.getoutput") as getoutput:
        with pytest.raises(PermissionError, match="subprocess.getoutput"):
            async_task("subprocess.getoutput", "id", sync=True)
    getoutput.assert_not_called()


@pytest.mark.django_db
def test_disallowed_hook_never_runs():
    with mock.patch("subprocess.getoutput") as getoutput:
        async_task(
            "store_project.users.task_guard.is_allowed",
            "store_project.x",
            hook="subprocess.getoutput",
            sync=True,
        )
    getoutput.assert_not_called()


@pytest.mark.django_db
def test_allowed_queued_task_still_runs():
    with mock.patch("store_project.meso.tasks.expire_sandboxes") as job:
        async_task("store_project.meso.tasks.expire_sandboxes", sync=True)
    job.assert_called_once()


@pytest.mark.django_db
def test_schedule_with_disallowed_func_cannot_be_saved():
    with pytest.raises(ValidationError):
        Schedule.objects.create(name="evil", func="subprocess.getoutput", args="'id'")
    assert not Schedule.objects.filter(name="evil").exists()


@pytest.mark.django_db
def test_schedule_with_disallowed_hook_cannot_be_saved():
    with pytest.raises(ValidationError):
        Schedule.objects.create(
            name="evil-hook",
            func="store_project.meso.tasks.expire_sandboxes",
            hook="subprocess.getoutput",
        )


@pytest.mark.django_db
def test_schedule_with_project_func_saves():
    s = Schedule.objects.create(
        name="ok", func="store_project.meso.tasks.expire_sandboxes"
    )
    assert s.pk


@pytest.mark.django_db
def test_every_existing_schedule_is_allowed():
    """The data-migration schedules must all pass the guard."""
    for s in Schedule.objects.all():
        assert task_guard.is_allowed(s.func), s.func
        assert not s.hook or task_guard.is_allowed(s.hook), s.hook


def test_schedule_admin_is_the_guarded_one():
    assert isinstance(admin.site._registry[Schedule], task_guard.GuardedScheduleAdmin)


@pytest.mark.django_db
def test_admin_add_form_rejects_disallowed_func(client):
    su = UserFactory(is_staff=True, is_superuser=True)
    client.force_login(su)
    resp = client.post(
        reverse("admin:django_q_schedule_add"),
        {
            "name": "evil",
            "func": "subprocess.getoutput",
            "hook": "",
            "args": "'id'",
            "kwargs": "",
            "schedule_type": "O",
            "minutes": "",
            "repeats": "-1",
            "next_run_0": "2026-12-16",
            "next_run_1": "00:00:00",
            "cron": "",
            "cluster": "",
            "intended_date_kwarg": "",
        },
    )
    assert resp.status_code == 200
    assert "store_project." in resp.content.decode()
    assert not Schedule.objects.filter(name="evil").exists()
