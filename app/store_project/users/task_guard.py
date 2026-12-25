"""Only let django_q run this project's own code.

On 2026-12-15 an attacker with a superuser login created ``django_q.Schedule``
rows in the admin whose ``func`` was ``subprocess.getoutput``; the ``qcluster``
worker ran them, which gave a shell on the server. A schedule's ``func`` and
``hook`` are dotted paths the worker imports and calls with admin-supplied
arguments, so any importable callable is reachable.

This module allows only the functions listed in :data:`ALLOWED_TASKS`, matched
exactly, enforced in three places:

* the Schedule admin form (a clear error instead of a save);
* ``pre_save`` on ``Schedule`` (any other code path that saves a row);
* ``pre_enqueue`` on every task (the scheduler, the admin "resubmit" action,
  chain steps and direct ``async_task`` calls all pass through it), which swaps
  a refused task for :func:`blocked_task` before it is signed onto the queue.

To add a background job, add its dotted path to :data:`ALLOWED_TASKS` in the
same commit, or it will not run.
"""

from __future__ import annotations

import logging
import pydoc

from django import forms
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db.models.signals import pre_save
from django_q.admin import ScheduleAdmin
from django_q.models import Schedule
from django_q.signals import pre_enqueue

logger = logging.getLogger(__name__)

# Every function the app schedules (data migrations) or queues (``async_task``).
ALLOWED_TASKS: frozenset[str] = frozenset(
    {
        "store_project.analytics.tasks.purge_expired_events",
        "store_project.meso.agent.service.run_proposal_job",
        "store_project.meso.tasks.agent_margin_alert",
        "store_project.meso.tasks.expire_invites",
        "store_project.meso.tasks.expire_sandboxes",
        "store_project.meso.tasks.prune_oauth",
        "store_project.meso.tasks.remind_expiring_invites",
        "store_project.meso.tasks.settle_logs",
    }
)
# The app uses no result hooks.
ALLOWED_HOOKS: frozenset[str] = frozenset()
BLOCKED_TASK = "store_project.users.task_guard.blocked_task"
REFUSAL = "%(path)r is not an allowed background task."
HOOK_REFUSAL = "%(path)r is not an allowed background task hook."


def _dotted(func) -> str | None:
    if func is None:
        return None
    if isinstance(func, str):
        return func
    module = getattr(func, "__module__", None)
    name = getattr(func, "__qualname__", None) or getattr(func, "__name__", None)
    if not module or not name:
        return None
    return f"{module}.{name}"


def _listed(func, allowed: frozenset[str]) -> bool:
    # ``type() is str``: a subclass could compare equal and still carry state.
    if type(func) is str:
        return func in allowed
    # A callable is allowed only if it *is* the listed function; its claimed
    # ``__module__`` and ``__qualname__`` alone prove nothing.
    path = _dotted(func)
    return not isinstance(func, str) and path in allowed and pydoc.locate(path) is func


def is_allowed(func) -> bool:
    """True when ``func`` (a dotted path or a callable) is a listed task."""
    return _listed(func, ALLOWED_TASKS)


def is_allowed_hook(hook) -> bool:
    """True when ``hook`` is a listed result hook."""
    return _listed(hook, ALLOWED_HOOKS)


def blocked_task(refused: str, *args, **kwargs):
    """Stand-in for a refused task: fails loudly, runs nothing."""
    raise PermissionError(f"Refused to run background task {refused!r}.")


def _guard_enqueue(sender, task, **kwargs):
    refused = []
    if not is_allowed(task.get("func")):
        refused.append(_dotted(task.get("func")) or repr(task.get("func")))
        task["func"] = BLOCKED_TASK
        task["args"] = (refused[-1],)
        task["kwargs"] = {}
    hook = task.get("hook")
    if hook and not is_allowed_hook(hook):
        refused.append(_dotted(hook) or repr(hook))
        task["hook"] = None
    if refused:
        logger.error(
            "Blocked django_q task %r: refused %s",
            task.get("name"),
            ", ".join(repr(path) for path in refused),
        )


def _log_refused_save(errors: dict) -> None:
    for message in errors.values():
        logger.error("Refused to save a django_q schedule: %s", message)


def _validate_schedule(sender, instance, using=None, **kwargs):
    errors = {}
    if not is_allowed(instance.func):
        errors["func"] = REFUSAL % {"path": instance.func}
    if instance.hook and not is_allowed_hook(instance.hook):
        errors["hook"] = HOOK_REFUSAL % {"path": instance.hook}
    if not errors:
        return
    # The scheduler saves every due row after queueing it, inside one
    # transaction for all of them, so raising here for an already stored row
    # would undo the whole pass. Skip the error when func and hook are
    # unchanged; ``pre_enqueue`` checks them when the row runs. This covers only
    # this error: other failures during a pass can still roll it back.
    if (
        instance.pk is not None
        and sender.objects.using(using)
        .filter(pk=instance.pk, func=instance.func, hook=instance.hook)
        .exists()
    ):
        return
    _log_refused_save(errors)
    raise ValidationError(errors)


class GuardedScheduleForm(forms.ModelForm):
    class Meta:
        model = Schedule
        fields = "__all__"

    def clean_func(self):
        func = (self.cleaned_data.get("func") or "").strip()
        if not is_allowed(func):
            _log_refused_save({"func": REFUSAL % {"path": func}})
            raise ValidationError(REFUSAL, params={"path": func})
        return func

    def clean_hook(self):
        hook = (self.cleaned_data.get("hook") or "").strip()
        if hook and not is_allowed_hook(hook):
            _log_refused_save({"hook": HOOK_REFUSAL % {"path": hook}})
            raise ValidationError(HOOK_REFUSAL, params={"path": hook})
        return hook or None


class GuardedScheduleAdmin(ScheduleAdmin):
    form = GuardedScheduleForm


def install():
    """Connect the signals and swap in the guarded Schedule admin."""
    pre_enqueue.connect(_guard_enqueue, dispatch_uid="task_guard.pre_enqueue")
    pre_save.connect(
        _validate_schedule, sender=Schedule, dispatch_uid="task_guard.schedule"
    )
    if admin.site.is_registered(Schedule):
        admin.site.unregister(Schedule)
    admin.site.register(Schedule, GuardedScheduleAdmin)
