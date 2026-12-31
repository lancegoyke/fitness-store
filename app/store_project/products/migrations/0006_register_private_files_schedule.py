"""Check daily that every stored file is private (#819).

Idempotent (keyed on ``name``) and reversible, like the other schedule
migrations. ``django_q`` is pinned to a named migration because ``__latest__``
would break ``migrate`` when it ships a new one (#552).
"""

from datetime import timedelta

from django.db import migrations
from django.utils import timezone

NAME = "products-check-private-files"
FUNC = "store_project.products.tasks.check_private_files"


def create_schedule(apps, schema_editor):
    Schedule = apps.get_model("django_q", "Schedule")
    Schedule.objects.update_or_create(
        name=NAME,
        defaults={
            "func": FUNC,
            "schedule_type": "D",  # Schedule.DAILY
            # An hour out: a deploy migrates before it replaces the old worker,
            # which does not have this function yet.
            "next_run": timezone.now() + timedelta(hours=1),
        },
    )


def remove_schedule(apps, schema_editor):
    Schedule = apps.get_model("django_q", "Schedule")
    Schedule.objects.filter(name=NAME).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("products", "0005_auto_20210213_1911"),
        ("django_q", "0019_alter_task_options_alter_ormq_key_alter_ormq_lock_and_more"),
    ]

    operations = [
        migrations.RunPython(create_schedule, remove_schedule),
    ]
