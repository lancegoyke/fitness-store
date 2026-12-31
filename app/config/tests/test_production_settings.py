"""The production settings module must import cleanly.

The suite runs on ``config.settings.test``, so nothing else ever imports
``config.settings.production``. That module calls ``sentry_sdk.init()`` at
import time: when sentry-sdk 3 dropped ``send_default_pii``, the import raised
``TypeError`` (the whole site would fail to boot) while every test still passed.
This imports the module in a fresh interpreter with placeholder env vars, so a
dependency bump that breaks production startup fails CI instead.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

SETTINGS_DIR = Path(__file__).resolve().parents[1] / "settings"
APP_DIR = SETTINGS_DIR.parents[1]


def _required_env_vars():
    names = set()
    for path in SETTINGS_DIR.glob("*.py"):
        names.update(re.findall(r'get_env_var\(\s*"([A-Z0-9_]+)"', path.read_text()))
    return names


def _production_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith("DJANGO_")}
    env.update(dict.fromkeys(_required_env_vars(), "placeholder"))
    env.update(
        DJANGO_SETTINGS_MODULE="config.settings.production",
        SECRET_KEY="placeholder",
        ALLOWED_HOSTS="example.com",
        # A syntactically valid DSN so sentry_sdk.init() validates its options
        # the way it does on the box. Nothing is sent: no event is captured.
        SENTRY_DSN="https://public@o0.ingest.sentry.io/0",
        SENTRY_AGENT_HINTS="0",
    )
    return env


def _run(code, env):
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=APP_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_production_settings_import_and_init_sentry():
    code = (
        "import django; django.setup(); import sentry_sdk; "
        "assert sentry_sdk.get_client().is_active(), 'sentry not initialised'"
    )
    result = _run(code, _production_env())
    assert result.returncode == 0, result.stderr[-2000:]


def test_production_counts_the_address_caddy_reports():
    """Never fall back to Caddy's own address, shared by everyone."""
    code = (
        "import django; django.setup(); "
        "from allauth.core.internal.ratelimit import get_ip; "
        "from django.test import RequestFactory; "
        "r = RequestFactory().post('/', REMOTE_ADDR='172.18.0.2', "
        "HTTP_X_REAL_IP='203.0.113.7', HTTP_X_FORWARDED_FOR='198.51.100.1'); "
        "assert get_ip(r) == '203.0.113.7', get_ip(r)"
    )
    result = _run(code, _production_env())
    assert result.returncode == 0, result.stderr[-2000:]


def test_settings_import_without_facebook_env_vars():
    """Facebook login is gone, so the app boots without its env vars.

    ``FB_APP_ID`` / ``FB_SECRET_KEY`` come off the box after this ships; a
    leftover ``get_env_var("FB_*")`` would crash the site at import.
    """
    env = _production_env()
    env.pop("FB_APP_ID", None)
    env.pop("FB_SECRET_KEY", None)
    code = (
        "import django; django.setup(); from django.conf import settings; "
        "assert 'allauth.socialaccount.providers.facebook' "
        "not in settings.INSTALLED_APPS, 'facebook provider still installed'; "
        "assert 'allauth.socialaccount.providers.google' in settings.INSTALLED_APPS; "
        "assert set(settings.SOCIALACCOUNT_PROVIDERS) == {'google'}, "
        "settings.SOCIALACCOUNT_PROVIDERS.keys()"
    )
    result = _run(code, env)
    assert result.returncode == 0, result.stderr[-2000:]


def test_production_uploads_stay_private_and_never_replace_a_file():
    """No public ACL on an upload, and every file link is signed (#819)."""
    code = (
        "import django; django.setup(); "
        "from unittest import mock; "
        "from django.core.files.storage import default_storage as storage; "
        "params = storage._get_write_parameters('products/programs/a.pdf'); "
        "assert 'ACL' not in params, params; "
        "assert params['CacheControl'] == 'max-age=86400', params; "
        "assert 'Signature=' in storage.url('products/programs/a.pdf'); "
        "assert storage.querystring_expire == 3600, storage.querystring_expire; "
        "cls = type(storage._wrapped); "
        "taken = mock.patch.object(cls, 'exists', "
        "lambda self, name: name == 'products/programs/a.pdf'); "
        "taken.start(); "
        "name = storage.get_available_name('products/programs/a.pdf'); "
        "assert name != 'products/programs/a.pdf', name"
    )
    result = _run(code, _production_env())
    assert result.returncode == 0, result.stderr[-2000:]


def test_production_checks_its_files_in_a_fresh_process():
    """The daily check must not take unopened storage for "not S3" and pass."""
    code = (
        "import django; django.setup(); "
        "from store_project.products import private_files; "
        "assert private_files.is_s3(), 'the check would skip every file'"
    )
    result = _run(code, _production_env())
    assert result.returncode == 0, result.stderr[-2000:]
