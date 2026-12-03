"""Register the daily MCP-connector OAuth prune schedule (#754).

Creates the ``django_q.Schedule`` row that runs ``meso_prune_oauth`` (expired
tokens; dynamically registered clients that never completed an authorisation
after 24 hours). Same pattern as ``0030_register_sandbox_expiry_schedule``: a
versioned, idempotent (keyed on ``name``), reversible data migration, with no
model or schema change. The sweep is harmless while the connector is off (the
tables are empty).
"""

from django.db import migrations

NAME = "meso-prune-oauth"
FUNC = "store_project.meso.tasks.prune_oauth"


def create_schedule(apps, schema_editor):
    Schedule = apps.get_model("django_q", "Schedule")
    Schedule.objects.update_or_create(
        name=NAME,
        defaults={"func": FUNC, "schedule_type": "D"},  # Schedule.DAILY
    )


def remove_schedule(apps, schema_editor):
    Schedule = apps.get_model("django_q", "Schedule")
    Schedule.objects.filter(name=NAME).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("meso", "0067_logs_outlive_structure_700"),
        ("django_q", "0019_alter_task_options_alter_ormq_key_alter_ormq_lock_and_more"),
    ]

    operations = [
        migrations.RunPython(create_schedule, remove_schedule),
    ]
