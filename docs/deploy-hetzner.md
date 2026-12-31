# Deploying Mastering Fitness on Hetzner

This app runs on a shared Hetzner box managed by the [`deploy`](https://github.com/lancegoyke/deploy)
CLI. The box already hosts other apps behind a single shared **Caddy** reverse
proxy (auto Let's Encrypt TLS). The other apps reach Caddy over the shared
`proxy` Docker network; this app's web container is instead on its own
`fitness-store-edge` network (Caddy joins both), so it shares no network with
the other apps. This app
ships its **own** Postgres 17 + Redis 7 containers; media stays on **AWS S3** and
email on **AWS SES** (unchanged from Heroku).

## Architecture

```
Internet ──443──▶ shared Caddy (caddy:2.10.2, /opt/caddy)
                     │ reverse_proxy fitness-store-web:8000  (fitness-store-edge network)
                     ▼
        ┌─────────── /srv/fitness-store (docker compose: fitness-store) ──────────┐
        │  web (gunicorn, WhiteNoise static)  ── postgres:17-alpine (volume)       │
        │                                     ── redis:7-alpine (AOF volume)        │
        └──────────────────────────────────────────────────────────────────────────┘
                     │ media → AWS S3 (bucket "masterfit")
                     │ email → AWS SES
```

Repo files that drive this:

| File | Purpose |
|------|---------|
| `Dockerfile` | builds the web image (uv → gunicorn, non-root) |
| `docker-entrypoint.sh` | runs `migrate` + `collectstatic` before gunicorn |
| `docker-compose.production.yml` | web + postgres + redis; web joins the external `fitness-store-edge` net as `fitness-store-web` (create once: `docker network create fitness-store-edge`; Caddy must be on it too) |
| `caddy/fitness-store.caddy` | Caddy site (placeholder `yourdomain.com` → real domain) |
| `.deployment.env` | deploy-tool overrides (COMPOSE_FILE, APP_USER, backup config) |
| `.env.example` | env contract; `deploy repo create` fills SECRET_KEY/DB_*/ALLOWED_HOSTS |

## One-time migration from Heroku (app `mastering-fitness`)

Domain stays `mastering.fitness`, so **no third-party reconfiguration is needed**
(Stripe webhook, Google OAuth, SES, Turnstile, the Sites row, and
`DOMAIN_URL` are all keyed on the domain, not the host). Only the DNS records move.

### 0. Prerequisites

- `deploy` CLI on PATH locally (it is); `ssh hetzner` works.
- `heroku login` done locally (so we can pull config + the DB).
- The box is provisioned (Caddy up at `/opt/caddy`, `/opt/deploy` present, `gh`
  authed on the box).
- A few minutes of write-freeze on Heroku during the final dump.

### 1. Provision the app on the box

```bash
deploy repo create --repo lancegoyke/fitness-store --domain mastering.fitness
```

This adds a GitHub deploy key, clones to `/srv/fitness-store`, creates the
`fitness_store` system user, scaffolds `/srv/fitness-store/.env` (auto-generated
`SECRET_KEY`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `ALLOWED_HOSTS=mastering.fitness`),
and installs + reloads the Caddy site. (DNS still points at Heroku, so no cert yet.)

### 2. Populate the server `.env` from Heroku config

The app raises at import if AWS/Stripe/OAuth keys are missing, so fill these
**before** the first deploy. Copy every app secret from Heroku **except** the
infra vars that the compose file owns.

Copy these (values from `heroku config:get <VAR> -a mastering-fitness`):

```
SECRET_KEY                 # overwrite the generated one to keep signed tokens valid
AWS_ACCESS_KEY_ID  AWS_SECRET_ACCESS_KEY
AWS_SES_ACCESS_KEY_ID  AWS_SES_SECRET_ACCESS_KEY
AWS_SES_REGION_NAME  AWS_SES_REGION_ENDPOINT  AWS_SES_CONFIGURATION_SET
STRIPE_PUBLISHABLE_KEY  STRIPE_SECRET_KEY  STRIPE_ENDPOINT_SECRET
GOOGLE_CLIENT_ID  GOOGLE_CLIENT_SECRET  GOOGLE_API_KEY
GOOGLE_ANALYTICS_GTAG_PROPERTY_ID
CORS_ALLOWED_ORIGINS  DOMAIN_URL  SENTRY_DSN
```

Set these three separately — they are **not** on Heroku. They replaced the old
`G_RECAPTCHA_*` keys when the contact form moved to Cloudflare Turnstile, and
their values come from the
[Turnstile dashboard](https://dash.cloudflare.com/?to=/:account/turnstile):

```
TURNSTILE_SITE_KEY           # public; 0x4AAAAAAEuD5W9Lpmi2nRbl for mastering.fitness
TURNSTILE_SECRET_KEY         # secret; never commit it
TURNSTILE_ALLOWED_HOSTNAMES  # "mastering.fitness www.mastering.fitness"
```

`TURNSTILE_ALLOWED_HOSTNAMES` is what rejects tokens farmed on someone else's
page; leaving it unset falls back to `DJANGO_ALLOWED_HOSTS`, which is usually
right but worth setting explicitly. Without `TURNSTILE_SECRET_KEY` the contact
form rejects every submission by design, so set it before the first deploy.

Do **not** copy: `DATABASE_URL`, `REDIS_URL` (compose provides them),
`DJANGO_ALLOWED_HOSTS`, `DJANGO_SETTINGS_MODULE`, `DEBUG`, `ENVIRONMENT`
(set in `docker-compose.production.yml`), `SCOUT_KEY`/`SCOUT_MONITOR`/`SCOUT_LOG_LEVEL`
(scout-apm has been removed — these have no effect), `CRYPTOGRAPHY_DONT_BUILD_RUST` (unused).
Keep the generated `DB_NAME`/`DB_USER`/`DB_PASSWORD`.

Set values with `deploy config set -a fitness-store KEY=VALUE` (or edit
`/srv/fitness-store/.env` directly via sudo). Confirm with `deploy config list -a fitness-store`.

#### Optional: Meso athlete web push (VAPID)

The Meso athlete PWA (athlete slice Phase 4b) can push delivery notifications to
the athlete's devices. It's **off until VAPID keys are set** — deploys and
migrations succeed without them; push simply stays dormant (subscriptions are
stored but nothing is sent, exactly like the delivery email skips a no-address
athlete). To turn it on, set:

```
MESO_VAPID_PUBLIC_KEY      # base64url applicationServerKey the browser subscribes with
MESO_VAPID_PRIVATE_KEY     # base64url PKCS8-DER signing key (pywebpush)
MESO_VAPID_SUBJECT         # mailto:lance@lancegoyke.com (push-service contact; default is this)
```

Generate a keypair once (the public/private pair stay paired forever — rotating
them invalidates every existing subscription, so generate once and keep it):

```bash
uv run python - <<'PY'
import base64
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import serialization
b64u = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
priv = ec.generate_private_key(ec.SECP256R1())
der = priv.private_bytes(serialization.Encoding.DER,
    serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
pub = priv.public_key().public_bytes(serialization.Encoding.X962,
    serialization.PublicFormat.UncompressedPoint)
print("MESO_VAPID_PUBLIC_KEY =", b64u(pub))
print("MESO_VAPID_PRIVATE_KEY =", b64u(der))
PY
```

Set both with `deploy config set` and restart. (The keys baked into
`config/settings/test.py` are test-only ephemeral keys — never reuse them.)

### 3. Migrate the Postgres data (≈14 MB, Postgres 17)

```bash
# On the box, bring up just the data stores so the DB exists.
ssh hetzner 'cd /srv/fitness-store && \
  docker compose -f docker-compose.production.yml up -d postgres redis'

# Locally: capture + download a final dump (freeze writes first to be safe).
heroku maintenance:on -a mastering-fitness
heroku pg:backups:capture -a mastering-fitness
heroku pg:backups:download -a mastering-fitness   # -> latest.dump (custom format)

# Ship it to the box and restore into the app DB (drop+recreate objects,
# ignore Heroku-only roles/ACLs).
scp latest.dump hetzner:/tmp/heroku.dump
ssh hetzner 'cd /srv/fitness-store && \
  DB=$(grep ^DB_NAME= .env | cut -d= -f2) && \
  U=$(grep ^DB_USER= .env | cut -d= -f2) && \
  docker compose -f docker-compose.production.yml exec -T postgres \
    pg_restore --no-owner --no-acl --clean --if-exists -U "$U" -d "$DB" < /tmp/heroku.dump ; \
  rm -f /tmp/heroku.dump'
```

A few `does not exist, skipping` notices during `--clean` of a fresh DB are
expected. Spot-check row counts afterward (e.g. `deploy shell -a fitness-store web
"python manage.py shell -c 'from django.contrib.auth import get_user_model as g; print(g().objects.count())'"`).
The `django_site` row already holds `mastering.fitness` (it came from the dump),
so allauth/order emails build correct links with no extra step.

### 4. First deploy

```bash
deploy deploy -a fitness-store        # git pull (no-op) -> build -> migrate -> up -d
deploy status -a fitness-store        # web should be (healthy)
```

The web container's healthcheck performs an internal HTTPS-style GET, so a
`healthy` status confirms the app serves 200 **before** any public traffic.

### 5. DNS cutover (the only outward-facing change)

1. Lower the TTL on `mastering.fitness` and `www.mastering.fitness` (ideally a
   day ahead) so the flip propagates fast.
2. Get the box IPv4: `ssh hetzner 'curl -s ifconfig.me'`.
3. At the DNS provider, replace the Heroku targets with the box IP:
   ```
   mastering.fitness.       A   <box-ipv4>
   www.mastering.fitness.   A   <box-ipv4>
   ```
   (Remove the old `herokudns.com` ALIAS/CNAME. DNS-only — no Cloudflare proxy.)
4. Watch Caddy issue the cert on first request:
   ```bash
   ssh hetzner 'sudo docker compose -f /opt/deploy/infra/caddy/docker-compose.yml \
     logs -f caddy | grep -i "obtain\|certificate"'
   ```

### 6. Verify, then stand down Heroku

- `curl -fsSI https://mastering.fitness/ | grep -i strict-transport-security`
- Log in (email + Google), load an exercise/program page, submit the
  contact form (Turnstile), and run a Stripe **test**-mode checkout to confirm the
  webhook reaches `https://mastering.fitness/payments/webhook/` and the
  confirmation email sends via SES.
- Leave Heroku in maintenance for a stability window, then scale down / delete the
  app and its add-ons once you're confident. Keep `heroku maintenance:on` until then.

## Day-2 operations

- **Deploy:** `just deploy` (push to GitHub, then `deploy deploy -a fitness-store`),
  or push to `main` and let the **Deploy** GitHub Action run after CI passes.
- **Logs:** `just prod-logs` (or `deploy logs -a fitness-store web -f`).
- **Backups:** A nightly cron under the box user `lance` runs the
  version-controlled wrapper [`scripts/backup.sh`](../scripts/backup.sh) (deployed
  to `/home/lance/fitness-store-backup/backup.sh`) at **03:00 UTC**:
  ```cron
  0 3 * * * /home/lance/fitness-store-backup/backup.sh >> /var/log/backups/fitness-store.log 2>&1
  ```
  The wrapper:
  1. runs the deploy tool's `project-backup.sh` (`pg_dump -Fc` →
     `/srv/fitness-store/backups/`, 14-day local retention);
  2. mirrors off-site with `rclone sync` to the **private** bucket
     `s3://lance-hetzner-db-backups/fitness-store/` (region `us-east-2`; rclone
     remote `hetzner-db-backups`, `env_auth` reusing the app's AWS creds). The
     bucket has all Block-Public-Access flags on;
  3. pings **healthchecks.io** (`/start`, then `/0` on success or `/<exit-code>`
     on failure) so a missed or failing run alerts (check "fitness-store nightly
     DB backup", schedule `0 3 * * *` UTC, 1h grace).

  The healthchecks ping URL is a secret and is **not** in this repo or the script —
  the wrapper reads it from `/home/lance/fitness-store-backup/healthchecks.url`
  (mode 600). Run on demand (monitored): `ssh hetzner /home/lance/fitness-store-backup/backup.sh`.
  Quick un-monitored dump: `just prod-backup` (`deploy backup run -a fitness-store`).
  Restore: `deploy backup restore -a fitness-store <dump>`.

### Media storage (#819)

Product files, cover images and the Meso demo recording live in the `masterfit`
S3 bucket. Everything in it is private. Pages link to files with signed URLs that
work for an hour, so nothing needs to be public.

- **Settings** (`config/settings/base.py`): uploads carry no ACL, links are
  signed, and an upload whose name is taken gets a new name. Replacing a product's
  file leaves the old one in the bucket, so a wrong upload can be undone by
  pointing the product back at it. The exception is `just publish-demo-video`,
  which replaces the demo recording on purpose.
- **Daily check:** `check_private_files` asks S3 for every stored file without
  credentials and fails unless each one is refused. django-q runs it daily and logs
  a failure as an error, which Sentry reports. Run it by hand with
  `deploy shell -a fitness-store web "python manage.py check_private_files"`. It
  asks for the current version of each file, which is the only one while the bucket
  has versioning off.
- **Block Public Access:** all four settings belong on. The app's AWS user can't
  read or change bucket settings, so use an admin login (AWS CloudShell works):
  ```bash
  aws s3api put-public-access-block --bucket masterfit \
    --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
  ```

### SES email events (#507)

- **Webhook:** `https://mastering.fitness/ses/events/` (plus the legacy
  `https://mastering.fitness/ses/bounce/` path, same guarded view) —
  signature-verified (`AWS_SES_VERIFY_EVENT_SIGNATURES` defaults on) and
  topic-restricted (`AWS_SES_EVENT_TOPIC_ARNS`, see below), mounted in every
  environment via `config.urls`. It parses each SNS notification and fans it
  out to `store_project.notifications.ses_events`, which writes `SentEmail`
  and `EmailEvent` rows (see `app/store_project/notifications/models.py`).
- **`AWS_SES_EVENT_TOPIC_ARNS`:** comma-separated list of SNS topic ARNs the
  webhook accepts notifications from — anything else gets a 400 before the
  signature is even checked (`ScopedSESEventWebhookView` in
  `store_project.notifications.views`; an empty list rejects everything).
  Find the ARN in the AWS console → SNS (region **us-east-2**) → the topic
  (`EmailOpens`) → **Details** panel, or from the URL: it's the
  `arn:aws:sns:us-east-2:<account-id>:<topic-name>` string. Set it in the
  server's `.env` (see `.env.example`); comma-separate if a second topic
  (e.g. a second SES region/account) is ever added.
- **SNS subscription:** in the AWS console → SNS (region **us-east-2**) →
  topic `EmailOpens` → **Create subscription** → protocol HTTPS, endpoint the
  webhook URL above. django-ses confirms the resulting
  `SubscriptionConfirmation` automatically — check `just prod-logs web` for
  "Received subscription confirmation" to verify it went through. A
  subscription from any other topic is rejected outright (see
  `AWS_SES_EVENT_TOPIC_ARNS` above) and never gets confirmed. Leave **Raw
  message delivery** disabled on the subscription — the webhook needs the
  standard SNS JSON envelope for signature verification and the `TopicArn`
  allow-list check, and raw bodies are rejected with 400.
- **SES configuration set:** SES → Configuration sets → `Tracking` → Event
  destinations → make sure **Send, Delivery, Open, Click, Bounce, Complaint**
  are selected (Reject, DeliveryDelay, and RenderingFailure are logged by the
  webhook but not stored yet — see `ses_events.py`).
- **Dashboard:** `/backside/email/` (superusers only) — totals, a per-kind
  breakdown, a per-day trend, recent events, bounce/complaint problems, and
  the current SES blacklist, with a recipient lookup (`?q=`) and a
  7/30/90-day window (`?days=`).
- **Blacklist:** a permanent bounce or a complaint auto-blacklists the
  recipient (django-ses's own signal handlers; `SESBackend` then skips
  blacklisted recipients on send). Clear one from the dashboard once the
  underlying problem is fixed (mailbox reactivated, complaint was a mistake)
  to let SES try that recipient again.
- **Migration tail:** keep the existing Gmail email subscription on the
  `EmailOpens` topic until the dashboard has matched it for a week, then
  remove it. Once the new HTTPS subscription is confirmed, the legacy
  `ses/bounce/` mount (mounted in every environment, in `config.urls`) can be
  removed.

## GitHub Actions auto-deploy

`.github/workflows/deploy.yml` triggers after a **Django CI** run on a push to
`main` (in this repository, not a fork) succeeds, and SSHes in to run the
on-box deploy. The job runs in the `production` GitHub environment. The box
pulls `origin/main` itself, so the job first checks that `main` is still the
commit CI tested: if newer commits touch anything Django CI tests, it skips and
lets their own CI run deploy. The CI key is a forced-command key on the box, so
the command string the job sends is ignored and the box always runs
`project-deploy.sh`. Secrets (repository or `production` environment):

- `DEPLOY_HOST` — box public IP / hostname (not the `hetzner` SSH alias)
- `DEPLOY_HOST_KEY` — the box's SSH host public key as `ssh-ed25519 AAAA...`
  (no hostname). The job pins it in `known_hosts`; there is no `ssh-keyscan`.
  Update it if the box's host key ever changes, or deploys will fail to connect.
- `DEPLOY_USER` — a **docker-capable** box user (e.g. `lance`); the deploy builds
  images on the box, which the scoped static-only `deploy` CI user cannot do
- `DEPLOY_SSH_KEY` — private half of a **dedicated** CI keypair whose public half
  is in that user's `~/.ssh/authorized_keys` (rotate independently of your personal key)

## Rollback

The deploy is a rebuild from `main`; to roll back, revert the commit (or
`git -C /srv/fitness-store checkout <good-sha>`) and `deploy deploy -a fitness-store`
again. Data is safe in the `postgres_data` volume; restore a dump with
`deploy backup restore` if needed.

A rollback does not reverse migrations, so a scheduled task the reverted code no
longer has would stay in the database and fail on each run. Before rolling back
past the migration that registered it, reverse that migration, which removes the
task and lets the next deploy add it back. For the daily file check (#819):

```bash
deploy shell -a fitness-store web "python manage.py migrate products 0005_auto_20210213_1911"
```
