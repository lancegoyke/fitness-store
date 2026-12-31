"""Ask S3 for every stored file the way a stranger would (#819).

Product files are sold, so nothing in the bucket may open without a signed link.
Settings keep uploads private, but a file's own ACL or a bucket policy could
still open it, and neither shows up in the app. This asks S3 without credentials
and accepts one answer: 403.
"""

from __future__ import annotations

from collections.abc import Iterator

import boto3
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import BotoCoreError
from botocore.exceptions import ClientError
from django.core.files.storage import default_storage
from storages.backends.s3 import S3Storage

REFUSED = 403


def is_s3() -> bool:
    return isinstance(default_storage, S3Storage)


def bucket_name() -> str:
    return default_storage.bucket_name


def stored_keys() -> Iterator[str]:
    """Every key in the bucket, including files no product points at any more."""
    return (item.key for item in default_storage.bucket.objects.all())


def stranger():
    """An S3 client with no credentials."""
    return boto3.client(
        "s3",
        region_name=default_storage.region_name,
        endpoint_url=default_storage.endpoint_url,
        config=Config(
            signature_version=UNSIGNED,
            connect_timeout=5,
            read_timeout=10,
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


def _problem(request, **params) -> str | None:
    """None if S3 refuses ``request``, else what happened instead."""
    try:
        request(**params)
    except ClientError as error:
        status = error.response["ResponseMetadata"]["HTTPStatusCode"]
        return None if status == REFUSED else f"unexpected answer {status}"
    except BotoCoreError as error:
        return f"could not check: {error}"
    return "open to anyone"


def find_problems() -> tuple[int, list[str]]:
    """Return how many files were checked and a line for each one not refused."""
    client, bucket = stranger(), bucket_name()
    checked, problems = 0, []
    if problem := _problem(client.list_objects_v2, Bucket=bucket, MaxKeys=1):
        problems.append(f"the list of files: {problem}")
    for key in stored_keys():
        checked += 1
        if problem := _problem(client.head_object, Bucket=bucket, Key=key):
            problems.append(f"{key}: {problem}")
    return checked, problems
