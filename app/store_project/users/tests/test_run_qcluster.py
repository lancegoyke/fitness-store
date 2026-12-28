"""The worker command must freeze start-up objects before the cluster forks."""

import gc

import pytest
from django.core.management import call_command
from django_q.management.commands import qcluster


@pytest.fixture
def unfreeze():
    yield
    gc.unfreeze()


@pytest.mark.parametrize("run_once", [False, True])
def test_heap_is_frozen_before_the_cluster_starts(monkeypatch, unfreeze, run_once):
    calls = []

    class FakeCluster:
        def start(self):
            calls.append(("start", gc.get_freeze_count() > 10_000))

        def stop(self):
            calls.append(("stop", True))

    monkeypatch.setattr(qcluster, "Cluster", FakeCluster)
    gc.unfreeze()

    call_command("run_qcluster", run_once=run_once)

    assert calls == [("start", True)] + ([("stop", True)] if run_once else [])
