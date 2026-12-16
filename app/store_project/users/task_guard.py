"""Only let django_q run this project's own code.

On 2026-12-15 an attacker with a superuser login created ``django_q.Schedule``
rows in the admin whose ``func`` was ``subprocess.getoutput``; the ``qcluster``
worker ran them, which gave a shell on the server. A schedule's ``func`` and
``hook`` are dotted paths the worker imports and calls with admin-supplied
arguments, so any importable callable is reachable.

This module allows only callables under ``store_project.``, enforced in three
places:

* the Schedule admin form (a clear error instead of a save);
* ``pre_save`` on ``Schedule`` (any other code path that saves a row);
* ``pre_enqueue`` on every task (the scheduler, the admin "resubmit" action and
  direct ``async_task`` calls all pass through it), which swaps a refused task
  for :func:`blocked_task` before it is signed onto the queue.
"""

from __future__ import annotations

import logging

from django import forms
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db.models.signals import pre_save
from django_q.admin import ScheduleAdmin
from django_q.models import Schedule
from django_q.signals import pre_enqueue

logger = logging.getLogger(__name__)

ALLOWED_PREFIX = "store_project."
BLOCKED_TASK = "store_project.users.task_guard.blocked_task"
REFUSAL = (
    "Only functions under 'store_project.' may run as background tasks (got %(path)r)."
)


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


def is_allowed(func) -> bool:
    """True when ``func`` (a dotted path or a callable) is project code."""
    path = _dotted(func)
    return bool(path) and path.startswith(ALLOWED_PREFIX)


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
    if hook and not is_allowed(hook):
        refused.append(_dotted(hook) or repr(hook))
        task["hook"] = None
    if refused:
        logger.error(
            "Blocked django_q task %s: refused %s",
            task.get("name"),
            ", ".join(refused),
        )


def _validate_schedule(sender, instance, **kwargs):
    errors = {}
    if not is_allowed(instance.func):
        errors["func"] = REFUSAL % {"path": instance.func}
    if instance.hook and not is_allowed(instance.hook):
        errors["hook"] = REFUSAL % {"path": instance.hook}
    if errors:
        raise ValidationError(errors)


class GuardedScheduleForm(forms.ModelForm):
    class Meta:
        model = Schedule
        fields = "__all__"

    def clean_func(self):
        func = (self.cleaned_data.get("func") or "").strip()
        if not is_allowed(func):
            raise ValidationError(REFUSAL, params={"path": func})
        return func

    def clean_hook(self):
        hook = (self.cleaned_data.get("hook") or "").strip()
        if hook and not is_allowed(hook):
            raise ValidationError(REFUSAL, params={"path": hook})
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
