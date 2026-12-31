"""Fail if any stored file opens without a signed link (#819).

    manage.py check_private_files

Runs daily (``products/0006_register_private_files_schedule``). It only reads.
When a scheduled run fails, django-q logs the error below at ERROR level, which
is what Sentry reports.
"""

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError
from store_project.products import private_files


class Command(BaseCommand):
    help = "Check that no file in the media bucket opens without a signed link."

    def handle(self, *args, **options):
        if not private_files.is_s3():
            self.stdout.write("Files are not S3 objects here, so nothing to check.")
            return

        checked, problems = private_files.find_problems()
        if not checked:
            problems.append("no files found in the bucket")
        if problems:
            raise CommandError(
                f"Stored files are not all private ({checked} checked):\n"
                + "\n".join(problems)
            )
        self.stdout.write(self.style.SUCCESS(f"{checked} files checked, all private."))
