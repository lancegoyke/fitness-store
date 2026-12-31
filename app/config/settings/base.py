import os
import sys
from pathlib import Path

import dj_database_url
from dotenv import load_dotenv

if "pytest" not in sys.modules:
    load_dotenv()


# Utilities
# ------------------------------------------------------------------------------
def get_env_var(var_name, default=None):
    """Get the environment variable or return exception."""
    try:
        return os.environ[var_name]
    except KeyError:
        if default is not None:
            return default
        error_msg = "Set the {} environment variable".format(var_name)
        raise Exception(error_msg)


# Custom Project settings
# ------------------------------------------------------------------------------
ENVIRONMENT = os.environ.get("ENVIRONMENT", "PRODUCTION")
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"
PRODUCT_NAME_MAX_LENGTH = 80
DOMAIN_URL = os.environ.get("DOMAIN_URL", "http://localhost:8000/")
ADMINS = [
    ("Lance Goyke", "lance@lancegoyke.com"),
]
DEFAULT_FROM_EMAIL = "Lance Goyke <lance@lancegoyke.com>"
MANAGERS = ADMINS
SERVER_EMAIL = "Mastering Fitness <robot@mastering.fitness>"

# Build paths inside the project like this: BASE_DIR / 'subdir'.
ROOT_DIR = Path(__file__).resolve(strict=True).parent.parent.parent.parent
APP_DIR = ROOT_DIR / "app"
PROJECT_DIR = APP_DIR / "store_project"


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/3.1/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.environ.get("SECRET_KEY", "django-insecure-klanmxuengq839ng")

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = int(os.environ.get("DEBUG", default=0))

CORS_ALLOWED_ORIGINS = list(
    os.environ.get(
        "CORS_ALLOWED_ORIGINS",
        "http://localhost:8000 http://127.0.0.1:8000",
    ).split(" ")
)

# ATOMIC_REQUESTS used to be set here — deleted rather than moved (#571).
# Django only reads it per-database, from `DATABASES["default"]["ATOMIC_REQUESTS"]`
# (`BaseHandler.make_view_atomic` in django/core/handlers/base.py walks
# `connections.settings` and checks `settings_dict["ATOMIC_REQUESTS"]` for
# each alias); a bare module-level name of the same spelling is a different
# thing entirely, so this was always inert — no view has ever run inside a
# request-level transaction because of it. Moving it into `DATABASES["default"]`
# is NOT a harmless tidy-up: it would wrap every view in exactly such a
# transaction, committed only if the view returns without raising, and
# re-arm a whole class of bug for every swallowed failure anywhere in the
# request — a database error caught and swallowed deep inside a view marks
# the connection `needs_rollback`, and the request-level atomic then rolls
# the entire response back SILENTLY on exit while the view still answers
# 200. `store_project/meso/views.py::athlete_cell_write` had exactly this
# shape until #571 fixed it locally, by checking `connection.needs_rollback`
# from inside its own `transaction.atomic()` block before trusting its
# response — see that fix and `_cell_warn_reason_or_blank`'s docstring. Turning
# ATOMIC_REQUESTS on for real means finding and fixing every other view with
# a swallowed-failure pattern like it first; that has not been done, so do
# NOT re-add this under DATABASES.

ALLOWED_HOSTS = os.environ.get(
    "DJANGO_ALLOWED_HOSTS", "localhost 127.0.0.1 [::1]"
).split(" ")

# Required by Django for HTTPS POST/admin behind a TLS-terminating proxy.
# Space-separated, scheme-qualified, e.g. "https://mastering.fitness https://www.mastering.fitness".
CSRF_TRUSTED_ORIGINS = [
    origin for origin in os.environ.get("CSRF_TRUSTED_ORIGINS", "").split(" ") if origin
]

# Increase limit for forms with many fields (e.g., challenge admin with many records)
DATA_UPLOAD_MAX_NUMBER_FIELDS = 5000


# Application definition

INSTALLED_APPS = [
    "clearcache",
    "store_project.users.staff_passkey.PasskeyAdminConfig",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.humanize",  # allauth.mfa webauthn templates
    "django.contrib.sitemaps",
    "django.contrib.sites",
    "whitenoise.runserver_nostatic",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
    # 3rd party
    "allauth",
    "allauth.account",
    "allauth.mfa",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",
    "corsheaders",
    "django_q",
    "django_ses",
    "embed_video",
    "markdownx",
    "oauth2_provider",
    # Local
    "store_project.admin_honeypot",
    "store_project.cardio.apps.CardioConfig",
    "store_project.meso.apps.MesoConfig",
    "store_project.challenges.apps.ChallengesConfig",
    "store_project.exercises.apps.ExercisesConfig",
    "store_project.notifications.apps.NotificationsConfig",
    "store_project.pages.apps.PagesConfig",
    "store_project.payments.apps.PaymentsConfig",
    "store_project.products.apps.ProductsConfig",
    "store_project.users.apps.UsersConfig",
    "store_project.analytics.apps.AnalyticsConfig",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "store_project.users.staff_passkey.StaffPasskeyMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "store_project.meso.demo_accounts.DemoAccountMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [PROJECT_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "store_project.analytics.context_processors.google_analytics",
                "store_project.meso.context_processors.sandbox_status",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"


# Database
# https://docs.djangoproject.com/en/3.1/ref/settings/#databases

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("SQL_DATABASE", "postgres"),
        "USER": os.environ.get("SQL_USER", "postgres"),
        "PASSWORD": os.environ.get("SQL_PASSWORD", "postgres"),
        "HOST": os.environ.get("SQL_HOST", "localhost"),
        "PORT": os.environ.get("SQL_PORT", "5432"),
    }
}

# dj_database_url
if DATABASE_URL := os.environ.get("DATABASE_URL"):
    DATABASES["default"] = dj_database_url.config(conn_max_age=600, ssl_require=True)  # type: ignore


# Password validation
# https://docs.djangoproject.com/en/3.1/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",  # noqa: E501
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]


# Internationalization
# https://docs.djangoproject.com/en/3.1/topics/i18n/

LANGUAGE_CODE = "en-us"

TIME_ZONE = "UTC"

USE_I18N = True


USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/3.1/howto/static-files/

STATIC_URL = "/staticfiles/"
STATIC_ROOT = APP_DIR / "staticfiles"
MEDIA_URL = "/mediafiles/"
MEDIA_ROOT = APP_DIR / "mediafiles"
STATICFILES_DIRS = [
    PROJECT_DIR / "static",
]
STORAGES = {
    "default": {
        "BACKEND": "storages.backends.s3.S3Storage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}
AWS_STORAGE_BUCKET_NAME = "masterfit"
AWS_ACCESS_KEY_ID = get_env_var("AWS_ACCESS_KEY_ID")
AWS_SECRET_ACCESS_KEY = get_env_var("AWS_SECRET_ACCESS_KEY")
# Everything in the bucket is private (#819). Uploads carry no ACL, which S3
# stores as owner-only, and `.url` returns a signed link that works for an hour.
# `check_private_files` runs daily and fails if a file opens without one.
AWS_DEFAULT_ACL = None
AWS_QUERYSTRING_AUTH = True
AWS_QUERYSTRING_EXPIRE = 3600
# An upload whose name is taken gets a new name, so replacing a product's file
# always leaves the old one in the bucket to go back to.
AWS_S3_FILE_OVERWRITE = False


# Image types the markdown editor accepts.
MARKDOWNX_UPLOAD_CONTENT_TYPES = ("image/jpeg", "image/png", "image/gif")
# The editor's preview renders the way the pages do.
MARKDOWNX_MARKDOWNIFY_FUNCTION = "store_project.rendering.render_markdown"


# User Management

SITE_ID = 1
AUTH_USER_MODEL = "users.User"
LOGIN_URL = "/accounts/login/"
ACCOUNT_LOGOUT_REDIRECT_URL = "/accounts/login/"
ACCOUNT_LOGOUT_ON_GET = True
LOGIN_REDIRECT_URL = "/users/profile/"

ACCOUNT_USER_DISPLAY = "store_project.users.display.get_display_name"
# Tags every allauth-rendered message with its EmailKind for the staff
# deliverability dashboard (issue #514) -- see store_project.users.adapters.
ACCOUNT_ADAPTER = "store_project.users.adapters.AccountAdapter"
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*"]
ACCOUNT_SIGNUP_FORM_CLASS = "store_project.users.forms.SignupForm"
# The email-and-password form only: Turnstile, disposable domains, and one
# account per mailbox (store_project.users.signup). Google sign-up does not use
# these forms; it applies the mailbox rule in store_project.users.google_link.
# reset_password: also finds an account by the same mailbox when no account has
# the exact address, so anyone the sign-up form refuses can still get in.
ACCOUNT_FORMS = {
    "signup": "store_project.users.signup.AccountSignupForm",
    "reset_password": "store_project.users.signup.AccountResetPasswordForm",
}
ACCOUNT_UNIQUE_EMAIL = True
ACCOUNT_SESSION_REMEMBER = True
ACCOUNT_EMAIL_CONFIRMATION_EXPIRE_DAYS = 7
# Passkeys (WebAuthn). Staff/superusers must authenticate with one to reach
# /backside/ (see store_project/users/staff_passkey.py).
MFA_SUPPORTED_TYPES = ["webauthn", "recovery_codes"]
MFA_PASSKEY_LOGIN_ENABLED = True
MFA_FORMS = {"add_webauthn": "store_project.users.mfa_forms.AddPasskeyForm"}
STAFF_REQUIRE_PASSKEY = True
# Sign-in pages say that passwords were reset and link to "Forgot password".
# Set NEW_PASSWORD_NOTICE=false in the environment to remove it.
NEW_PASSWORD_NOTICE = os.environ.get("NEW_PASSWORD_NOTICE", "true").lower() in (
    "1",
    "true",
    "yes",
)
# signup: every sign-up POST from one address counts, including ones sent back
# for a typo or a weak password, so the hourly figure leaves room for a person
# who needs several tries, or a group signing up on one network (a gym's wifi). The
# daily figure caps a slow, steady stream from one address. IPv6 counts per /64.
# A limit hit renders templates/429.html (also used by the other allauth limits).
ACCOUNT_RATE_LIMITS = {
    "login_failed": "9/10m/ip,5/5m/key",
    "signup": "20/h/ip,60/d/ip",
}
SOCIALACCOUNT_QUERY_EMAIL = True
SOCIALACCOUNT_EMAIL_REQUIRED = True
SOCIALACCOUNT_STORE_TOKENS = False
# "Sign in with Google" when an account has the address but no Google login. Off:
# a page says so and offers a password reset. On: Google is linked and the person
# signed in, but only where that is safe (store_project.users.google_link).
# Use this, not allauth's SOCIALACCOUNT_EMAIL_AUTHENTICATION, which has none of
# those checks and would also link staff accounts.
GOOGLE_AUTO_LINK_EXISTING_ACCOUNTS = os.environ.get(
    "GOOGLE_AUTO_LINK_EXISTING_ACCOUNTS", "false"
).lower() in ("1", "true", "yes")
# Carries Google profile names into User.name when it is still empty, and handles
# Google logins whose address already has an account.
SOCIALACCOUNT_ADAPTER = "store_project.users.adapters.SocialAccountAdapter"
AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]
SOCIALACCOUNT_PROVIDERS = {
    "google": {
        "APP": {
            "client_id": get_env_var("GOOGLE_CLIENT_ID"),
            "secret": get_env_var("GOOGLE_CLIENT_SECRET"),
        },
        "SCOPE": [
            "profile",
            "email",
        ],
        "AUTH_PARAMS": {
            "access_type": "online",
        },
    },
}

# Payments

STRIPE_PUBLISHABLE_KEY = get_env_var("STRIPE_PUBLISHABLE_KEY")
STRIPE_SECRET_KEY = get_env_var("STRIPE_SECRET_KEY")

# Meso agent (Claude proposal engine — B6). Optional: empty key disables the
# agent endpoint (it returns 503) so the app boots and CI runs without creds.
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
MESO_AGENT_MODEL = os.environ.get("MESO_AGENT_MODEL", "claude-opus-4-8")
# Run the proposal job inline instead of enqueuing it on the django-q cluster
# (Phase 4). Off in real environments (the endpoint returns 202, the cluster runs
# the job, and the frontend polls); tests set it on for deterministic, worker-free
# runs.
MESO_AGENT_RUN_SYNC = os.environ.get("MESO_AGENT_RUN_SYNC", "false").lower() in (
    "1",
    "true",
    "yes",
)
# Demo/sandbox mode (issues #388/#389): swap the Claude client for a curated,
# deterministic one (``agent.fake.FakeDemoClient``) with no Anthropic call and no
# network — for a re-recordable walkthrough video or a public sandbox that must
# not require (or spend) a real API key. Checked before the API-key gate in
# ``get_default_client``, so it works even when ``ANTHROPIC_API_KEY`` is unset.
MESO_AGENT_FAKE = os.environ.get("MESO_AGENT_FAKE", "false").lower() in (
    "1",
    "true",
    "yes",
)

# Meso web push (athlete PWA — decision S3/S7). Optional: with no keys configured,
# push is a silent no-op (subscriptions are still stored, but nothing is sent) so
# the app boots and CI runs without VAPID creds — exactly like the delivery email
# skips an athlete with no address. ``MESO_VAPID_PUBLIC_KEY`` is the base64url
# applicationServerKey the browser subscribes with; ``MESO_VAPID_PRIVATE_KEY`` is
# the base64url (PKCS8 DER) signing key pywebpush uses; ``MESO_VAPID_SUBJECT`` is
# the ``mailto:``/URL contact the push service requires in the VAPID claim.
MESO_VAPID_PUBLIC_KEY = os.environ.get("MESO_VAPID_PUBLIC_KEY", "")
MESO_VAPID_PRIVATE_KEY = os.environ.get("MESO_VAPID_PRIVATE_KEY", "")
MESO_VAPID_SUBJECT = os.environ.get("MESO_VAPID_SUBJECT", "mailto:lance@lancegoyke.com")

# Meso billing (multi-coach SaaS — decision S6). A single **flat monthly Pro
# Price** (D14 — $19/mo, quantity 1): one recurring Stripe Price, USD. Empty until
# the owner creates the Product/Price; the subscribe view requires it before
# opening Checkout, so billing stays dormant (not broken) until it's configured.
# (Supersedes the D13 base+per-seat pair — per-seat billing was dropped for a flat
# plan; the free-tier seat *cap* stays, only the per-seat *charge* is gone.)
MESO_PRO_PRICE_ID = os.environ.get("MESO_PRO_PRICE_ID", "")
# The signing secret for the *billing* webhook endpoint (a separate Stripe
# endpoint from the products webhook, so its own secret). Empty until the
# endpoint is registered in Stripe; the webhook view rejects unsigned/unverifiable
# requests, so billing stays dormant (not broken) until this is set.
MESO_STRIPE_WEBHOOK_SECRET = os.environ.get("MESO_STRIPE_WEBHOOK_SECRET", "")
# Agent margin-alert threshold (agent-usage tracking Phase 3). A paying coach whose
# estimated monthly agent cost exceeds this fraction of their plan revenue is an
# early-warning "at risk" — the monthly ``meso-agent-margin-alert`` sweep emails the
# owner. Default 0.5 (50%); the ``meso_agent_margin_alert`` command's ``--threshold``
# overrides it. See ``docs/meso/agent-usage-plan.md``.
MESO_MARGIN_ALERT_THRESHOLD = os.environ.get("MESO_MARGIN_ALERT_THRESHOLD") or "0.5"
# Public, no-signup ephemeral sandbox (issue #389, Phase 1). ``/meso/demo/``
# mints a throwaway coach account seeded with demo data and logs the visitor in
# as it; this is how long the account (and its data) lives before the Phase 2
# expiry sweep reaps it. See docs/meso/public-sandbox-demo-plan.md.
MESO_SANDBOX_TTL_HOURS = int(os.environ.get("MESO_SANDBOX_TTL_HOURS", "48"))
# ...and how long one lasts if nothing happens after the page it opens on. That
# page reports in from the browser, so a person's demo gets the full lifetime.
MESO_SANDBOX_UNOPENED_TTL_HOURS = int(
    os.environ.get("MESO_SANDBOX_UNOPENED_TTL_HOURS", "2")
)
# 24h settle sweep (5b, meso/settle.py): how long a PENDING SessionLog with at
# least one logged set (typed or structured) sits with no athlete activity
# before the hourly sweep promotes it to DONE. See SessionLog.last_activity_at.
MESO_SETTLE_QUIET_HOURS = int(os.environ.get("MESO_SETTLE_QUIET_HOURS", "24"))
# #756: a BACKDATED log (a workout entered for a day that was already over) is
# not in-progress work, so it settles after this many quiet MINUTES instead.
MESO_SETTLE_BACKDATED_QUIET_MINUTES = int(
    os.environ.get("MESO_SETTLE_BACKDATED_QUIET_MINUTES", "60")
)
# Sandbox abuse controls (Phase 2). Each ``/meso/demo/`` visit mints real DB
# rows, so entry is bounded two ways: a per-IP creation rate (cache-counted,
# rolling hour) and a global cap on live sandboxes (the hourly expiry sweep
# frees slots as TTLs lapse). Past either bound the visitor gets a friendly
# "demo is busy" flash instead of a new sandbox.
MESO_SANDBOX_PER_IP_PER_HOUR = int(os.environ.get("MESO_SANDBOX_PER_IP_PER_HOUR", "5"))
MESO_SANDBOX_MAX_CONCURRENT = int(os.environ.get("MESO_SANDBOX_MAX_CONCURRENT", "100"))

# Emails a signed-in user can trigger to someone else's address (coach invites,
# resends, athlete requests), per account per hour.
MESO_INVITE_EMAILS_PER_USER_PER_HOUR = int(
    os.environ.get("MESO_INVITE_EMAILS_PER_USER_PER_HOUR", "60")
)
# Contact form messages (each sends two emails), per visitor address per hour.
CONTACT_PER_IP_PER_HOUR = int(os.environ.get("CONTACT_PER_IP_PER_HOUR", "10"))

# Client beacon (#509 slice 3) — how many browser-only events one signed-in
# user may post per rolling hour before `analytics.views.track_beacon` starts
# answering 429. Cache-counted per user, the same way sandbox entry is counted
# per IP. A real session posts one or two (an install, a permission answer), so
# this is a bound on a misbehaving or hostile page, not a budget anyone reaches.
ANALYTICS_BEACON_PER_USER_PER_HOUR = int(
    os.environ.get("ANALYTICS_BEACON_PER_USER_PER_HOUR", "60")
)

# Public walkthrough video (issue #415 follow-up to #388) — OFF by default
# (issue #454). The recording's quality wasn't good enough and it was
# confusing/repetitive with the other visuals already on the landing page
# (the hero shot + the how-it-works stills); the live, no-signup public
# sandbox at /meso/demo/ (issue #389) is the walkthrough we point cold
# visitors at now. The landing template's `{% if demo_video_url %}` gate is
# unchanged, so this is purely a default flip, not a removal — the
# recording/publishing tooling (`just record-demo`, `just
# publish-demo-video` / scripts/publish_demo_video.py) still works. To
# re-enable a future, better recording: `just record-demo && just
# publish-demo-video` (uploads the video + a poster frame to the
# `masterfit` S3 bucket), then set MESO_DEMO_VIDEO_URL (and optionally
# MESO_DEMO_VIDEO_POSTER_URL) in the environment. Each is a storage key such as
# meso/demo/meso-walkthrough.mp4, which the page turns into a signed link
# because the bucket is private (#819), or a full URL for a file hosted elsewhere.
MESO_DEMO_VIDEO_URL = os.environ.get("MESO_DEMO_VIDEO_URL", "")
MESO_DEMO_VIDEO_POSTER_URL = os.environ.get("MESO_DEMO_VIDEO_POSTER_URL", "")

# First-party usage events (#509, `store_project.analytics.track`). With this
# on, `track()` raises on a name outside `analytics.events.EventName`; off, it
# logs and drops the event. On in local dev (DEBUG) and under test so a typo
# fails at the line that made it; off in production so analytics can never
# fail a user's request.
ANALYTICS_STRICT_EVENT_NAMES = bool(DEBUG)

# Meso MCP connector: OAuth 2.1 authorization server (#754)
# ------------------------------------------------------------------------------
# A coach adds `<site>/meso/mcp` as a custom connector in claude.ai; Claude signs
# in through django-oauth-toolkit (`store_project.meso.connector.oauth`). See
# docs/meso/mcp-server-plan.md ("Connector (MCP) settings").
#
# Master switch. Off (the default) every URL this feature adds answers 404 and
# `authenticate_request` returns None; nothing else on the site changes.
MESO_MCP_ENABLED = os.environ.get("MESO_MCP_ENABLED", "false").lower() in (
    "1",
    "true",
    "yes",
)
# Rollout allowlist: comma-separated account emails; the single value `*` means
# everyone. Empty = nobody. Checked before consent and on every MCP request.
MESO_MCP_ALLOWED_EMAILS = [
    email.strip().lower()
    for email in os.environ.get("MESO_MCP_ALLOWED_EMAILS", "").split(",")
    if email.strip()
]
# The public origin the OAuth issuer, metadata documents and the MCP resource
# identifier (`<origin>/meso/mcp`) are built from. Explicit on purpose: behind a
# tunnel or proxy the request's Host/scheme can't be trusted to be the public
# one. Must be https in production, no path, no trailing slash.
MESO_MCP_PUBLIC_URL = (
    os.environ.get("MESO_MCP_PUBLIC_URL") or DOMAIN_URL.rstrip("/")
).rstrip("/")
# Anonymous Dynamic Client Registration budget, per client IP per rolling hour.
MESO_MCP_DCR_PER_IP_PER_HOUR = int(os.environ.get("MESO_MCP_DCR_PER_IP_PER_HOUR", "30"))
# Refused token requests, revoke requests and bearer tokens per client address per
# minute (each counted separately) before a warning is logged. Never blocks.
MESO_MCP_REFUSALS_LOGGED_PER_MINUTE = int(
    os.environ.get("MESO_MCP_REFUSALS_LOGGED_PER_MINUTE", "60")
)
# MCP tools/call budget per user per minute (fixed window, cache-counted).
MESO_MCP_CALLS_PER_MINUTE = int(os.environ.get("MESO_MCP_CALLS_PER_MINUTE", "60"))
# Logging. Python's root logger has no handler here, so an INFO record from a
# logger nobody configured is dropped. The MCP endpoint writes one INFO line per
# tool call (ids, tool, outcome, duration; no program content) on
# `meso.connector`; this makes sure it reaches stdout. No other logger changes.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "console": {"format": "%(asctime)s %(name)-12s %(levelname)-8s %(message)s"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "console"},
    },
    "loggers": {
        "meso.connector": {
            "level": "INFO",
            "handlers": ["console"],
            "propagate": False,
        },
    },
}
# Swappable-model settings the library reads with getattr defaults; defined so
# Django can resolve `oauth2_provider.Application` as a swappable FK target
# (meso.ConnectorAuthorisation).
OAUTH2_PROVIDER_APPLICATION_MODEL = "oauth2_provider.Application"

OAUTH2_PROVIDER = {
    # One scope; tokens are audience-bound to `<MESO_MCP_PUBLIC_URL>/meso/mcp`.
    "SCOPES": {
        "meso:templates": (
            "Create and read templates in your Meso library "
            "(no access to athletes or their training data)"
        ),
    },
    "DEFAULT_SCOPES": ["meso:templates"],
    # Authorization code + PKCE (S256 only), public clients.
    "PKCE_REQUIRED": True,
    "COMPLIANT_BCP_RFC9700_PKCE_METHOD": True,
    "COMPLIANT_BCP_RFC9700_PKCE_REQUIRED": True,
    "COMPLIANT_BCP_RFC9700_IMPLICIT_GRANT": True,
    "COMPLIANT_BCP_RFC9700_PASSWORD_GRANT": True,
    "COMPLIANT_BCP_RFC9700_TOKEN_STORAGE": True,
    "ALLOWED_REDIRECT_URI_SCHEMES": ["https", "http"],
    "ALLOW_LOCALHOST_LOOPBACK": True,
    "REQUEST_APPROVAL_PROMPT": "force",
    "AUTHORIZATION_CODE_EXPIRE_SECONDS": 60,
    # Access token 1 hour; refresh token rotates and dies 90 days after the
    # access token it is paired with expires (idle expiry, slides on refresh).
    "ACCESS_TOKEN_EXPIRE_SECONDS": 3600,
    "REFRESH_TOKEN_EXPIRE_SECONDS": 90 * 24 * 3600,
    "ROTATE_REFRESH_TOKEN": True,
    "REFRESH_TOKEN_GRACE_PERIOD_SECONDS": 0,
    # Metadata (RFC 8414 / 9728): the issuer is the explicit public origin.
    "OIDC_ISS_ENDPOINT": MESO_MCP_PUBLIC_URL,
    "OAUTH2_RESPONSE_TYPES_SUPPORTED": ["code"],
    "OAUTH2_GRANT_TYPES_SUPPORTED": ["authorization_code", "refresh_token"],
    "OAUTH2_TOKEN_ENDPOINT_AUTH_METHODS_SUPPORTED": ["none"],
    "OAUTH2_PROTECTED_RESOURCE_NAME": "Meso templates",
    # Dynamic Client Registration: anonymous, but the view in
    # `meso.connector.oauth.views` restricts redirect URIs and rate-limits it.
    "DCR_ENABLED": True,
    "DCR_REGISTRATION_PERMISSION_CLASSES": (
        "oauth2_provider.dcr.AllowAllDCRPermission",
    ),
    "DCR_REGISTRATION_TOKEN_EXPIRE_SECONDS": 24 * 3600,
    # Client ID Metadata Documents are deferred: DCR covers claude.ai and
    # Claude Code, and CIMD would let an anonymous /token/ request trigger an
    # outbound fetch and persist a client row.
    "CIMD_ENABLED": False,
    # Refuses a token for an authorization code whose grant was revoked.
    "OAUTH2_VALIDATOR_CLASS": (
        "store_project.meso.connector.oauth.validators.ConnectorValidator"
    ),
}

# Cloudflare Turnstile (contact and sign-up form bot protection)
# ------------------------------------------------------------------------------
# Replaces Google reCAPTCHA v2, whose checkbox is now solved in bulk for a
# fraction of a cent. Keys come from the Turnstile dashboard:
# https://dash.cloudflare.com/?to=/:account/turnstile
#
# The site key is public -- it ships in the HTML of the contact and sign-up
# pages. The secret
# key must only ever come from the environment. Verification fails closed when
# it is unset, so a misconfigured deploy rejects submissions rather than
# accepting everything (see store_project.pages.turnstile).
TURNSTILE_SITE_KEY = os.environ.get("TURNSTILE_SITE_KEY", "")
TURNSTILE_SECRET_KEY = os.environ.get("TURNSTILE_SECRET_KEY", "")
# ``or`` rather than a get() default: the key is present but blank in .env, and
# a blank endpoint would send verification to nowhere.
TURNSTILE_ENDPOINT = (
    os.environ.get("TURNSTILE_ENDPOINT")
    or "https://challenges.cloudflare.com/turnstile/v0/siteverify"
)

# The action the widget stamps onto its token (``data-action`` in contact.html),
# echoed back by siteverify so a token minted elsewhere cannot be replayed here.
TURNSTILE_ACTION = "contact"
# Same, for the sign-up form (data-action in account/signup.html).
TURNSTILE_SIGNUP_ACTION = "signup"

# Hostnames a challenge may legitimately have been served from. The sitekey is
# public, so anyone can embed the widget on their own page and farm solves --
# those tokens verify as success, and the hostname is the only thing that gives
# them away. Space-separated; defaults to ALLOWED_HOSTS, which is already the
# list of hosts this site answers to.
TURNSTILE_ALLOWED_HOSTNAMES = [
    hostname
    for hostname in os.environ.get("TURNSTILE_ALLOWED_HOSTNAMES", "").split(" ")
    if hostname
] or [host for host in ALLOWED_HOSTS if host != "*"]

# Disposable-mail domains refused at sign-up
# ------------------------------------------------------------------------------
# The list itself comes from the disposable-email-domains package (refresh it
# with `uv lock --upgrade-package disposable-email-domains`). These two
# space-separated settings adjust it without a release: BLOCKED adds domains,
# ALLOWED removes domains the list wrongly includes. Subdomains follow their
# parent. See store_project.users.signup.
SIGNUP_BLOCKED_EMAIL_DOMAINS = os.environ.get(
    "SIGNUP_BLOCKED_EMAIL_DOMAINS", ""
).split()
SIGNUP_ALLOWED_EMAIL_DOMAINS = os.environ.get(
    "SIGNUP_ALLOWED_EMAIL_DOMAINS", ""
).split()

# Mail providers that deliver name+tag@ to name@ (Gmail and Googlemail are
# always included). At these, a +tag variant of an existing account's address
# counts as the same mailbox at sign-up and at password reset; anywhere else
# name+tag@ may be someone else. Add more, space-separated, with
# SUBADDRESS_EMAIL_DOMAINS_EXTRA. See store_project.users.signup.
SUBADDRESS_EMAIL_DOMAINS = [
    # Microsoft
    "outlook.com",
    "hotmail.com",
    "live.com",
    "msn.com",
    # Apple
    "icloud.com",
    "me.com",
    "mac.com",
    # Fastmail
    "fastmail.com",
    "fastmail.fm",
    # Proton
    "proton.me",
    "protonmail.com",
    "protonmail.ch",
    "pm.me",
    # Mail.ru
    "mail.ru",
    "inbox.ru",
    "list.ru",
    "bk.ru",
    # Yandex
    "yandex.ru",
    "yandex.com",
    "ya.ru",
    *os.environ.get("SUBADDRESS_EMAIL_DOMAINS_EXTRA", "").split(),
]

# Cache

DEFAULT_CACHE_TIMEOUT = 604800  # one week

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_URL,
    }
}

# TLS Redis (e.g. Heroku Redis, which uses rediss:// with self-signed certs)
# needs relaxed certificate verification. A plain self-hosted redis:// must NOT
# receive this option or the connection errors, so gate it on the URL scheme.
if REDIS_URL.startswith("rediss://"):
    CACHES["default"]["OPTIONS"] = {"ssl_cert_reqs": None}  # type: ignore

SESSION_ENGINE = "django.contrib.sessions.backends.cache"
SESSION_CACHE_ALIAS = "default"


# django-ses event handling (#507).
#
# The "Tracking" configuration set publishes bounce/complaint/delivery/open/
# click events to SNS, which POSTs them to `django_ses.views.
# SESEventWebhookView` (mounted at `ses/events/` in `config.urls`). django-ses
# ships its own bounce/complaint handlers (connected by `DjangoSESConfig.
# ready()`) that blacklist a recipient after a permanent bounce or a
# complaint; `AWS_SES_USE_BLACKLIST` then makes `SESBackend` skip blacklisted
# recipients on send, so one hard bounce doesn't keep costing us sender
# reputation on repeat.
AWS_SES_ADD_BOUNCE_TO_BLACKLIST = True
AWS_SES_ADD_COMPLAINT_TO_BLACKLIST = True
AWS_SES_USE_BLACKLIST = True

# The SNS topic(s) the webhook accepts notifications from. django-ses's
# `SESEventWebhookView` verifies the SNS signature is genuinely Amazon's, but
# never checks *which* topic a message came from — without this, anyone with
# an AWS account could subscribe our webhook URL to their own topic and
# publish forged Bounce/Complaint events (each one blacklists a real
# recipient via `AWS_SES_USE_BLACKLIST` above) or flood the event table.
# `store_project.notifications.views.ScopedSESEventWebhookView` rejects any
# notification whose `TopicArn` isn't in this list. Comma-separated in the
# env var; fail-closed — an empty list rejects every notification.
AWS_SES_EVENT_TOPIC_ARNS = [
    arn.strip()
    for arn in os.environ.get("AWS_SES_EVENT_TOPIC_ARNS", "").split(",")
    if arn.strip()
]


# django-q2 — the app-managed scheduler / task queue.
#
# Broker is the Django ORM (the Postgres DB), deliberately NOT Redis: the
# shared box's Redis is small + `noeviction` (cache + sessions), so a task
# backlog there could starve logins. Task volume is tiny (a couple of daily
# invite sweeps today), so a DB-backed broker is more than adequate and keeps
# Redis pressure off. Periodic work lives in `django_q.Schedule` rows
# (registered by a data migration; editable in admin) and is executed by the
# `qcluster` process — one small worker in the production compose stack.
Q_CLUSTER = {
    "name": "fitness-store",
    "orm": "default",  # DB-backed broker (no Redis dependency)
    "workers": 1,  # low task volume — a single worker is plenty
    "timeout": 300,  # kill a task that runs longer than 5 min
    "retry": 600,  # must exceed `timeout` so a live task isn't double-run
    "max_attempts": 1,  # sweeps are idempotent; the next schedule retries
    "catch_up": False,  # after downtime, don't fire every missed run at once
    "poll": 4,  # ORM broker poll interval (s) — easy on the DB
    "save_limit": 250,  # cap retained successful-task rows
    "recycle": 50,  # fresh worker process about once a day (~50 tasks/day)
    # Replace the worker after a task that took it past 300 MB (value is in KB).
    # Must stay well above the ~180 MB every worker inherits at fork, or it
    # would be replaced after every task.
    "max_rss": 300 * 1024,
    "label": "Scheduled tasks",
}
