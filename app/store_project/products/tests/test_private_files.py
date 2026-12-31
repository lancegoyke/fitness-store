"""Nothing in the media bucket opens without a signed link (#819)."""

import datetime
from io import StringIO

import pytest
from botocore import UNSIGNED
from botocore.exceptions import ClientError
from botocore.exceptions import EndpointConnectionError
from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from django_q.models import Schedule
from storages.backends.s3 import S3Storage

from store_project.products import private_files
from store_project.products import tasks

FUNC = "store_project.products.tasks.check_private_files"


def _refusal(status):
    return ClientError({"ResponseMetadata": {"HTTPStatusCode": status}}, "HeadObject")


class FakeStranger:
    """An S3 client with no credentials: what a passer-by can reach."""

    def __init__(self, answers, listing=403):
        self.answers = answers
        self.listing = listing

    def _reply(self, answer):
        if isinstance(answer, Exception):
            raise answer
        if answer != 200:
            raise _refusal(answer)
        return {}

    def head_object(self, Bucket, Key):
        assert Bucket == "a-bucket"
        return self._reply(self.answers[Key])

    def list_objects_v2(self, Bucket, MaxKeys):
        assert Bucket == "a-bucket"
        return self._reply(self.listing)


@pytest.fixture
def bucket(monkeypatch):
    """Make the command see a bucket whose files answer strangers as given."""

    def use(answers, listing=403):
        monkeypatch.setattr(private_files, "is_s3", lambda: True)
        monkeypatch.setattr(private_files, "bucket_name", lambda: "a-bucket")
        monkeypatch.setattr(private_files, "stored_keys", lambda: iter(answers))
        monkeypatch.setattr(
            private_files, "stranger", lambda: FakeStranger(answers, listing)
        )

    return use


def _run():
    out = StringIO()
    call_command("check_private_files", stdout=out)
    return out.getvalue()


def test_asks_the_same_server_the_files_are_on_without_credentials(monkeypatch):
    storage = S3Storage(
        access_key="a-key",
        secret_key="a-secret",
        bucket_name="a-bucket",
        region_name="us-west-1",
        endpoint_url="https://media.test",
    )
    monkeypatch.setattr(private_files, "default_storage", storage)

    client = private_files.stranger()

    assert client.meta.endpoint_url == "https://media.test"
    assert client.meta.region_name == "us-west-1"
    assert client.meta.config.signature_version is UNSIGNED


def test_passes_when_every_file_is_refused(bucket):
    bucket({"products/a.pdf": 403, "products/b.epub": 403})

    assert "2 files checked, all private" in _run()


def test_names_each_open_file(bucket):
    bucket({"products/a.pdf": 200, "products/b.epub": 403, "products/c.pdf": 200})

    with pytest.raises(CommandError) as error:
        _run()

    assert "products/a.pdf" in str(error.value)
    assert "products/c.pdf" in str(error.value)
    assert "products/b.epub" not in str(error.value)


@pytest.mark.parametrize(
    "answer",
    [404, 301, 500, EndpointConnectionError(endpoint_url="https://s3.test")],
)
def test_an_answer_other_than_a_refusal_is_not_a_pass(bucket, answer):
    bucket({"products/a.pdf": answer, "products/b.epub": 403})

    with pytest.raises(CommandError, match="products/a.pdf"):
        _run()


def test_one_failure_does_not_hide_a_later_open_file(bucket):
    down = EndpointConnectionError(endpoint_url="https://s3.test")
    bucket({"products/a.pdf": down, "products/z.pdf": 200})

    with pytest.raises(CommandError) as error:
        _run()

    assert "products/z.pdf" in str(error.value)


def test_fails_when_strangers_can_list_the_bucket(bucket):
    bucket({"products/a.pdf": 403}, listing=200)

    with pytest.raises(CommandError, match="list of files"):
        _run()


def test_an_empty_bucket_is_not_a_pass(bucket):
    bucket({})

    with pytest.raises(CommandError, match="[Nn]o files"):
        _run()


def test_does_nothing_when_files_are_not_in_s3(monkeypatch):
    monkeypatch.setattr(private_files, "default_storage", FileSystemStorage())

    assert "not S3" in _run()


@pytest.mark.django_db
def test_runs_daily_and_not_before_the_new_worker_is_up():
    schedule = Schedule.objects.get(func=FUNC)

    assert schedule.schedule_type == Schedule.DAILY
    assert schedule.next_run > timezone.now() + datetime.timedelta(minutes=30)


def test_the_task_runs_the_command_and_fails_with_it(bucket):
    bucket({"products/a.pdf": 200})

    with pytest.raises(CommandError):
        tasks.check_private_files()
