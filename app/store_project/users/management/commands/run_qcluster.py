"""Start the django-q2 cluster with its start-up memory kept shared.

The cluster is five processes forked from one that has already imported the
whole app (~165 MB). They fit in the worker's memory limit only because forked
processes share those pages until one writes to them. Python's garbage collector
writes to the header of every object it examines, so the first full collection
in each process gives that process a private copy of roughly 100 MB, although
nothing leaks. ``gc.freeze()`` before the fork tells the collector to leave the
start-up objects alone, in this process and in every process forked from it.

Takes the same options as django-q2's own ``qcluster``.
"""

import gc

from django_q.management.commands.qcluster import Command as QClusterCommand


class Command(QClusterCommand):
    def handle(self, *args, **options):
        gc.collect()  # don't freeze garbage in place
        gc.freeze()
        super().handle(*args, **options)
