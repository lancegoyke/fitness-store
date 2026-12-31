"""Scheduled task for the products app (django-q2)."""

from django.core.management import call_command


def check_private_files():
    """Run ``check_private_files``; a problem fails the task."""
    call_command("check_private_files")
