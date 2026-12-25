"""django_q tasks may only run the functions on ``task_guard.ALLOWED_TASKS``."""

import ast
import functools
import inspect
import logging
import pydoc
from contextlib import contextmanager
from datetime import timedelta
from multiprocessing import Value
from pathlib import Path
from unittest import mock

import pytest
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from django_q.admin import resubmit_task
from django_q.models import Failure
from django_q.models import OrmQ
from django_q.models import Schedule
from django_q.monitor import monitor
from django_q.queues import Queue
from django_q.scheduler import scheduler
from django_q.signals import pre_enqueue
from django_q.tasks import async_task
from django_q.worker import worker

from store_project.meso import tasks as meso_tasks
from store_project.meso.agent import jobs as agent_jobs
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
    with (
        mock.patch("subprocess.getoutput") as getoutput,
        mock.patch("store_project.meso.tasks.expire_sandboxes"),
    ):
        async_task(
            "store_project.meso.tasks.expire_sandboxes",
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
    assert "not an allowed background task" in resp.content.decode()
    assert not Schedule.objects.filter(name="evil").exists()


JOB = "store_project.meso.tasks.expire_sandboxes"

# Stand-ins for functions that are not on the list. They exist only while these
# tests run.
MARKER = "store_project.meso.tasks.zz_marker"
OTHER_MARKER = "store_project.meso.agent.jobs.zz_marker"
UNLISTED_PATHS = [MARKER, OTHER_MARKER]


@pytest.fixture(autouse=True)
def markers(monkeypatch):
    """Attach a recording stand-in at each marker path."""
    mocks = {
        MARKER: mock.MagicMock(return_value=None),
        OTHER_MARKER: mock.MagicMock(return_value=None),
    }
    for path, stand_in in mocks.items():
        stand_in.__module__, stand_in.__qualname__ = path.rsplit(".", 1)
    monkeypatch.setattr(meso_tasks, "zz_marker", mocks[MARKER], raising=False)
    monkeypatch.setattr(agent_jobs, "zz_marker", mocks[OTHER_MARKER], raising=False)
    return mocks


def _admin_post(client, **overrides):
    client.force_login(UserFactory(is_staff=True, is_superuser=True))
    data = {
        "name": "from-admin",
        "func": JOB,
        "hook": "",
        "args": "",
        "kwargs": "",
        "schedule_type": "O",
        "minutes": "",
        "repeats": "-1",
        "next_run_0": "2026-12-16",
        "next_run_1": "00:00:00",
        "cron": "",
        "cluster": "",
        "intended_date_kwarg": "",
    }
    data.update(overrides)
    return client.post(reverse("admin:django_q_schedule_add"), data)


def _errors(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == task_guard.__name__ and r.levelno == logging.ERROR
    ]


def _send(**task):
    """Run the ``pre_enqueue`` receivers over a task package and return it."""
    package = {"name": "t", "func": JOB, "args": (), "kwargs": {}, **task}
    pre_enqueue.send(sender="django_q", task=package)
    return package


@contextmanager
def _seen_by_queue():
    """Record every task package as it leaves ``pre_enqueue``."""
    seen = []

    def record(sender, task, **kwargs):
        seen.append((task["func"], tuple(task["args"]), task.get("hook")))

    pre_enqueue.connect(record, weak=False, dispatch_uid="test.record")
    try:
        yield seen
    finally:
        pre_enqueue.disconnect(dispatch_uid="test.record")


def _drain():
    """Run everything queued, the way a cluster's worker and monitor would."""
    while rows := list(OrmQ.objects.order_by("pk")):
        for row in rows:
            package = row.task
            row.delete()
            todo, done = Queue(), Queue()
            todo.put(package)
            todo.put("STOP")
            worker(todo, done, Value("f", -1))
            done.put("STOP")
            monitor(done)


def _due(**fields):
    """A due schedule written without ``save()``, as an older row would be."""
    fields.setdefault("func", JOB)
    fields.setdefault("next_run", timezone.now() - timedelta(minutes=1))
    return Schedule.objects.bulk_create([Schedule(**fields)])[0]


@pytest.mark.parametrize("path", UNLISTED_PATHS)
def test_unlisted_path_is_not_allowed(path):
    assert not task_guard.is_allowed(path)


@pytest.mark.django_db
@pytest.mark.parametrize("field", ["func", "hook"])
@pytest.mark.parametrize("path", UNLISTED_PATHS)
def test_admin_form_refuses_unlisted_path(client, caplog, path, field):
    resp = _admin_post(client, **{field: path})
    assert resp.status_code == 200
    assert field in resp.context["adminform"].form.errors
    assert not Schedule.objects.filter(name="from-admin").exists()
    assert any(path in message for message in _errors(caplog))


@pytest.mark.django_db
@pytest.mark.parametrize("field", ["func", "hook"])
@pytest.mark.parametrize("path", UNLISTED_PATHS)
def test_save_refuses_unlisted_path(caplog, path, field):
    with pytest.raises(ValidationError):
        Schedule.objects.create(name="direct", **{"func": JOB, field: path})
    assert not Schedule.objects.filter(name="direct").exists()
    assert any(path in message for message in _errors(caplog))


@pytest.mark.django_db
@pytest.mark.parametrize("path", UNLISTED_PATHS)
def test_queued_unlisted_func_never_runs(caplog, markers, path):
    with pytest.raises(PermissionError):
        async_task(path, "x", sync=True)
    markers[path].assert_not_called()
    assert any(path in message for message in _errors(caplog))


@pytest.mark.parametrize("path", UNLISTED_PATHS)
def test_queued_unlisted_hook_is_removed(caplog, path):
    assert _send(hook=path)["hook"] is None
    assert any(path in message for message in _errors(caplog))


@pytest.mark.django_db
def test_queued_unlisted_hook_never_runs(markers):
    with mock.patch(JOB, return_value=None):
        async_task(JOB, hook=MARKER, sync=True)
    markers[MARKER].assert_not_called()


# The list itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", sorted(getattr(task_guard, "ALLOWED_TASKS", ())))
def test_every_listed_task_is_a_function_defined_under_that_name(path):
    target = pydoc.locate(path)
    assert inspect.isfunction(target)
    assert f"{target.__module__}.{target.__qualname__}" == path


@pytest.mark.parametrize("path", [*UNLISTED_PATHS, "store_project.meso.tasks"])
def test_unlisted_project_code_is_refused(path):
    assert not task_guard.is_allowed(path)


@pytest.mark.parametrize(
    "path",
    [
        f" {JOB}",
        f"{JOB} ",
        f"{JOB}\n",
        f"\t{JOB}",
        f"{JOB}\x00",
        f"{JOB}\u00a0",
        f"{JOB}\u200b",
        JOB.upper(),
        "Store_project.meso.tasks.expire_sandboxes",
        "store_project.meso.tasks.\uff45xpire_sandboxes",
        "st\u043ere_project.meso.tasks.expire_sandboxes",
        "store_project..meso.tasks.expire_sandboxes",
        f".{JOB}",
        f"{JOB}.",
        "store_project.meso.tasks:expire_sandboxes",
        JOB.encode(),
    ],
)
def test_variants_of_a_listed_path_are_refused(path):
    assert not task_guard.is_allowed(path)


def test_str_subclass_is_refused():
    class Subclass(str):
        pass

    assert not task_guard.is_allowed(Subclass(JOB))


def _listed_function():
    return meso_tasks.expire_sandboxes


def test_listed_function_object_is_allowed():
    assert task_guard.is_allowed(_listed_function())


def test_other_callable_objects_are_refused():
    def look_alike():
        pass

    look_alike.__module__, look_alike.__qualname__ = JOB.rsplit(".", 1)

    class LookAlike:
        __module__, __qualname__ = JOB.rsplit(".", 1)

        def __call__(self):
            pass

    for candidate in (
        look_alike,
        LookAlike,
        LookAlike(),
        functools.wraps(_listed_function())(lambda: None),
        functools.partial(_listed_function()),
        _listed_function().__call__,
        task_guard.is_allowed,
    ):
        assert not task_guard.is_allowed(candidate), candidate


def test_a_listed_task_is_not_allowed_as_a_hook():
    assert _send(hook=JOB)["hook"] is None


# Schedule kwargs, q_options and chains
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "kwargs",
    [
        f"q_options={{'hook': '{MARKER}'}}",
        f"{{'q_options': {{'hook': '{MARKER}'}}}}",
        f"hook='{MARKER}'",
    ],
)
def test_hook_inside_schedule_kwargs_is_removed(caplog, kwargs):
    Schedule.objects.all().delete()
    _due(kwargs=kwargs)
    with mock.patch(JOB), _seen_by_queue() as seen:
        scheduler()
    assert [hook for _, _, hook in seen] == [None]
    assert any(MARKER in message for message in _errors(caplog))


@pytest.mark.django_db
def test_intended_date_kwarg_cannot_set_a_hook():
    Schedule.objects.all().delete()
    _due(intended_date_kwarg="hook")
    with mock.patch(JOB), _seen_by_queue() as seen:
        scheduler()
    assert [hook for _, _, hook in seen] == [None]


LATER_STEPS = ["subprocess.getoutput", MARKER, OTHER_MARKER]


def _assert_each_later_step_refused(seen, job):
    blocked = task_guard.BLOCKED_TASK
    assert [(func, args) for func, args, _ in seen] == [
        (JOB, ()),
        *[(blocked, (path,)) for path in LATER_STEPS],
        (JOB, ()),
    ]
    # The listed step after the refused ones still runs; nothing else does.
    assert job.call_count == 2


@pytest.fixture
def chain_targets(markers):
    with (
        mock.patch("subprocess.getoutput") as getoutput,
        mock.patch(JOB, return_value=None) as job,
    ):
        yield job
    getoutput.assert_not_called()
    for marker in markers.values():
        marker.assert_not_called()


@pytest.mark.django_db
def test_chain_in_task_options_checks_every_step(caplog, chain_targets):
    chain = [(path, ("x",)) for path in LATER_STEPS] + [(JOB,)]
    with _seen_by_queue() as seen:
        async_task(
            JOB,
            q_options={"chain": chain, "group": "g", "cached": False, "sync": False},
        )
        _drain()
    _assert_each_later_step_refused(seen, chain_targets)
    for path in LATER_STEPS:
        assert any(path in message for message in _errors(caplog))


@pytest.mark.django_db
def test_chain_in_schedule_kwargs_checks_every_step(chain_targets):
    Schedule.objects.all().delete()
    chain = [(path, ("x",)) for path in LATER_STEPS] + [(JOB,)]
    options = {"chain": chain, "cached": False, "sync": False}
    _due(kwargs=f"q_options={options!r}")
    with _seen_by_queue() as seen:
        scheduler()
        _drain()
    _assert_each_later_step_refused(seen, chain_targets)


# Rows that are already stored
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_admin_resubmit_is_checked(markers):
    Failure.objects.bulk_create(
        [
            Failure(
                id="a" * 32,
                name="old",
                func=MARKER,
                hook=MARKER,
                args=("x",),
                kwargs={},
                started=timezone.now(),
                stopped=timezone.now(),
                success=False,
            )
        ]
    )
    with _seen_by_queue() as seen:
        with pytest.raises(PermissionError):
            resubmit_task(None, None, Failure.objects.all())
    markers[MARKER].assert_not_called()
    assert seen == [(task_guard.BLOCKED_TASK, (MARKER,), None)]


@pytest.mark.django_db
@pytest.mark.parametrize("field", ["func", "hook"])
@pytest.mark.parametrize("schedule_type", [Schedule.DAILY, Schedule.ONCE])
def test_a_stored_bad_row_does_not_stop_the_other_schedules(
    caplog, markers, field, schedule_type
):
    Schedule.objects.all().delete()
    bad = MARKER
    # Queue for a worker, as in production, instead of running inline.
    queue = "q_options={'sync': False}"
    _due(name="bad", schedule_type=schedule_type, kwargs=queue, **{field: bad})
    _due(name="good", schedule_type=Schedule.DAILY, kwargs=queue)
    with mock.patch(JOB, return_value=None) as job:
        scheduler()
        assert OrmQ.objects.count() == 2
        _drain()
    markers[MARKER].assert_not_called()
    assert job.call_count == (1 if field == "func" else 2)
    assert not Schedule.objects.filter(next_run__lt=timezone.now()).exists()
    assert any(bad in message for message in _errors(caplog))


@pytest.mark.django_db
@pytest.mark.parametrize("write", ["update", "bulk_update"])
def test_rows_changed_without_save_are_checked_when_they_run(markers, write):
    Schedule.objects.all().delete()
    row = _due(schedule_type=Schedule.DAILY)
    bad = MARKER
    if write == "update":
        Schedule.objects.filter(pk=row.pk).update(func=bad)
    else:
        row.func = bad
        Schedule.objects.bulk_update([row], ["func"])
    Schedule.objects.filter(pk=row.pk).update(kwargs="q_options={'sync': False}")
    with _seen_by_queue() as seen:
        scheduler()
        _drain()
    markers[MARKER].assert_not_called()
    assert [(func, args) for func, args, _ in seen] == [
        (task_guard.BLOCKED_TASK, (bad,))
    ]


@pytest.mark.django_db
def test_a_stored_bad_row_cannot_be_changed_to_another_bad_value():
    row = _due()
    Schedule.objects.filter(pk=row.pk).update(func="subprocess.getoutput")
    row.refresh_from_db()
    row.func = "os.system"
    with pytest.raises(ValidationError):
        row.save()
    with pytest.raises(ValidationError):
        Schedule(pk=row.pk + 1000, func="os.system").save()


# The listed tasks' own arguments
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_arguments_to_a_job_that_takes_none_run_nothing():
    with pytest.raises(TypeError):
        async_task(JOB, "--all", sync=True)


@pytest.mark.django_db
def test_unevaluable_schedule_args_run_nothing():
    Schedule.objects.all().delete()
    _due(args="len('x')")
    with mock.patch(JOB) as job, _seen_by_queue() as seen:
        scheduler()
    job.assert_not_called()
    assert seen == []


# ---------------------------------------------------------------------------


# Everything the app schedules or queues is on the list
# ---------------------------------------------------------------------------

APP_DIR = Path(task_guard.__file__).resolve().parents[2]


def _scan(source):
    """Return ``(queued_paths, problems)`` for one module's source."""
    tree = ast.parse(source)
    constants = {
        target.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
        for target in node.targets
        if isinstance(target, ast.Name)
    }

    def value_of(node):
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return constants.get(node.id)
        return None

    queued, problems, enqueuers = set(), [], set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
            "django_q"
        ):
            for alias in node.names:
                if node.module == "django_q.tasks" and alias.name == "async_task":
                    enqueuers.add(alias.asname or alias.name)
                elif alias.name in {"Schedule", "schedule", "tasks"} or (
                    node.module == "django_q.tasks"
                ):
                    problems.append(f"imports {alias.name} from {node.module}")
        elif isinstance(node, ast.Import):
            problems += [
                f"imports {alias.name}"
                for alias in node.names
                if alias.name.startswith("django_q")
            ]

    called = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) in enqueuers:
            called.add(node.func)
            path = value_of(node.args[0]) if node.args else None
            if path is None:
                problems.append(f"line {node.lineno}: task is not a constant path")
            else:
                queued.add(path)
            if any(
                k.arg in {None, "hook", "q_options", "chain"} for k in node.keywords
            ):
                problems.append(f"line {node.lineno}: hook or options passed")
    problems += [
        f"line {node.lineno}: {node.id} used without being called"
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id in enqueuers and node not in called
    ]
    return queued, problems


def _queued_by_the_app():
    queued, problems = set(), []
    for path in sorted(APP_DIR.rglob("*.py")):
        parts = path.relative_to(APP_DIR).parts
        if {"tests", "migrations"} & set(parts) or path.name == "tests.py":
            continue
        if path == Path(task_guard.__file__).resolve():
            continue
        found, wrong = _scan(path.read_text())
        queued |= found
        problems += [f"{'/'.join(parts)}: {problem}" for problem in wrong]
    return queued, problems


@pytest.mark.django_db
def test_the_list_is_exactly_what_the_app_schedules_and_queues():
    """Add a new job to ``task_guard.ALLOWED_TASKS``, or it will not run."""
    queued, problems = _queued_by_the_app()
    assert not problems
    scheduled = set(Schedule.objects.values_list("func", flat=True))
    assert queued | scheduled == task_guard.ALLOWED_TASKS
    assert not Schedule.objects.exclude(hook=None).exclude(hook="").exists()


@pytest.mark.parametrize(
    "source",
    [
        "from django_q.tasks import async_task\nasync_task(name)",
        "from django_q.tasks import async_task\nasync_task('a.b', hook='c.d')",
        "from django_q.tasks import async_task\nrun = async_task",
        "from django_q.tasks import schedule",
        "from django_q.tasks import async_chain",
        "from django_q.models import Schedule",
        "from django_q import tasks",
        "import django_q.tasks",
    ],
)
def test_the_scan_reports_what_it_cannot_check(source):
    assert _scan(source)[1]


def test_the_scan_finds_a_queued_path():
    source = "from django_q.tasks import async_task\nT = 'a.b'\nasync_task(T, 1)"
    assert _scan(source) == ({"a.b"}, [])
