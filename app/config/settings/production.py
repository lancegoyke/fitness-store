import os

import sentry_sdk
from sentry_sdk.integrations.django import DjangoIntegration

from .base import *  # noqa

# ALLOWED_HOSTS in .env.prod

# Email [django-ses]
# `django_ses` itself now lives in INSTALLED_APPS in base.py (#507) so its
# models/migrations/signal handlers exist in every environment, including
# tests — only the real AWS creds below stay production-only.

EMAIL_BACKEND = "django_ses.SESBackend"
AWS_SES_ACCESS_KEY_ID = os.environ.get("AWS_SES_ACCESS_KEY_ID", "fake598234752934")
AWS_SES_SECRET_ACCESS_KEY = os.environ.get(
    "AWS_SES_SECRET_ACCESS_KEY", "fake423456j234h6k2j5h"
)
AWS_SES_REGION_NAME = os.environ.get("AWS_SES_REGION_NAME", "us-east-2")
AWS_SES_REGION_ENDPOINT = os.environ.get(
    "AWS_SES_REGION_ENDPOINT", "email.us-east-2.amazonaws.com"
)
AWS_SES_CONFIGURATION_SET = os.environ.get("AWS_SES_CONFIGURATION_SET", "Tracking")

# Staticfiles

AWS_IS_GZIPPED = True
# No "ACL" here: it would override AWS_DEFAULT_ACL in base.py (#819).
AWS_S3_OBJECT_PARAMETERS = {
    "CacheControl": "max-age=86400",
}

# Logging — stdout only, captured by Docker/the deploy tool's `logs` command.
# (The old /tmp/debug.log FileHandler was ephemeral on Heroku but would grow
# unbounded on a long-lived container.)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "console": {"format": "%(asctime)s %(name)-12s %(levelname)-8s %(message)s"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "console"},
    },
    # Root has no handler, so without an explicit entry the MCP endpoint's
    # per-call INFO line (logger `meso.connector`) would be dropped.
    "loggers": {
        **LOGGING["loggers"],  # noqa: F405
        "django": {"level": "INFO", "handlers": ["console"]},
    },
}

# Error monitoring [Sentry]

# sentry-sdk 3 removed `send_default_pii`; its `data_collection` defaults
# already attach user info (what send_default_pii=True enabled) and scrub
# auth/token/session-like keys. Passing the old option raises TypeError at
# import, which would take the whole site down on boot.
sentry_sdk.init(
    dsn=os.environ.get("SENTRY_DSN", ""),
    integrations=[DjangoIntegration()],
)

# Analytics (#509)

# track() must never raise in production, even if DEBUG gets flipped on by
# mistake on the box (base.py derives the default from DEBUG).
ANALYTICS_STRICT_EVENT_NAMES = False

# Security

SECURE_HSTS_SECONDS = 31536000  # one year — HTTPS is stable on Hetzner/Caddy
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
# Leave preload off unless mastering.fitness is submitted to hstspreload.org
# (the browser-baked preload list forces HTTPS on every subdomain and is hard to undo).
SECURE_HSTS_PRELOAD = False
SECURE_CONTENT_TYPE_NOSNIFF = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_BROWSER_XSS_FILTER = True
X_FRAME_OPTIONS = "DENY"
SECURE_SSL_REDIRECT = True
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
# Caddy overwrites this header with the visitor's address
# (caddy/fitness-store.caddy). Without it allauth counts Caddy's own address, so
# every visitor shares one sign-in limit. allauth answers 403 to a rate-limited
# form post that lacks the header; store_project.ratelimit reads it too.
ALLAUTH_TRUSTED_CLIENT_IP_HEADER = "X-Real-IP"
