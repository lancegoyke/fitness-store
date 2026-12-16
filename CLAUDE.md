# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

This is a Django-based e-commerce platform for fitness products and services called "Mastering Fitness". The application uses a modular Django app structure with custom user authentication, Stripe payments, exercise database, challenges system, and content management.

## Development Commands

This project uses [just](https://github.com/casey/just) as a command runner. All commands should be run from the project root directory using `just <command>`.

### Environment Setup
```bash
# Development server (recommended)
just dev
# OR: just django (alias for dev)

# Development with Docker
just docker-dev
```

### Database Operations
```bash
just migrate
just makemigrations
just seed-database
just createsuperuser
```

### Testing and Code Quality
```bash
# Run tests
just test

# Test coverage
just test-coverage

# Code formatting and linting
just lint
just format
just format-unsafe  # Apply unsafe fixes
just check          # Run both lint and test
```

### Django Management
```bash
# Django shell
just shell

# Any Django management command
just manage <command> [args]
# Example: just manage collectstatic
```

### Services
```bash
# Start background services (DB, Redis, etc.)
just services

# Stop services
just stop-services
```

### Production Deployment
The app runs on a shared Hetzner box as a Docker Compose stack at
`/srv/fitness-store`, managed by the [`deploy`](https://github.com/lancegoyke/deploy)
CLI and fronted by a shared Caddy reverse proxy (auto Let's Encrypt TLS).

```bash
# Deploy to Hetzner: push to GitHub, then build + migrate + restart on the box
just deploy
```

Pushing to `main` also triggers a GitHub Actions deploy (after "Django CI"
passes). Full runbook — including the one-time migration, DNS, backups, and
rollback — lives in `docs/deploy-hetzner.md`.

### Legacy Commands (if not using just)
```bash
# Development server
uv run python app/manage.py runserver

# Database operations
uv run python app/manage.py migrate
uv run python app/manage.py seed_database

# Testing
uv run pytest
uv run ruff check
```

## Project Architecture

### Directory Structure
- `app/` - Main Django application directory
- `app/config/` - Django settings and main URL configuration
- `app/store_project/` - Main project package containing all Django apps
- `app/manage.py` - Django management script

### Key Django Apps
- `users` - Custom user model with UUID primary keys, points system, and Stripe integration
- `products` - Abstract Product base class for extensible e-commerce (Programs, Books)
- `exercises` - Exercise database with videos and alternatives
- `challenges` - Fitness challenges system with records tracking
- `payments` - Stripe Checkout integration
- `pages` - Markdown-powered CMS pages
- `cardio` - Self-generated cardio workout system
- `notifications` - Email notification system; also consumes SES send/delivery/open/click/bounce/complaint events (SNS → `ses/events/` webhook → `SentEmail`/`EmailEvent`) with a staff deliverability dashboard at `/backside/email/`
- `analytics` - Google Analytics integration

### Custom User Model
Located at `app/store_project/users/models.py:10`. Uses UUID primary keys, includes birthday, points system, sex field, and Stripe customer ID integration.

### Product System
Abstract base class at `app/store_project/products/models.py:39` with status fields (Public/Private/Draft), Stripe integration, and extensible for different product types (Programs, Books).

### Settings Configuration
- Base settings: `app/config/settings/base.py`
- Local development: `app/config/settings/local.py`
- Production: `app/config/settings/production.py`
- Test: `app/config/settings/test.py`

### Admin Interface
Django admin is accessible at `/backside/` (not `/admin/`) for security. The `/admin/` URL is a honeypot trap.

### Authentication
Uses django-allauth with email-only login, Google social login, passkeys, and custom user display functions.

## Key Technologies
- Django 5.2+ with PostgreSQL database
- Redis for caching and sessions
- django-q2 for scheduled/background tasks (ORM broker; `qcluster` worker runs
  the `django_q.Schedule` rows — see `docs/meso/scheduling-plan.md`)
- Stripe for payments
- AWS S3 for media storage
- WhiteNoise for static files
- docker-compose for development
- Hetzner (Docker Compose via the `deploy` CLI) for production deployment
- pytest for testing
- ruff for code formatting and linting

## Environment Variables
Local dev loads `.env` (via `load_dotenv()`); copy `.env.example` to `.env` for the
full, annotated list. Key variables needed for local development:
- `STRIPE_PUBLISHABLE_KEY` and `STRIPE_SECRET_KEY` (test mode)
- Database credentials for PostgreSQL (`SQL_PORT=5434` for the dev container)
- `REDIS_URL=redis://localhost:6334/0` (dev Redis; sessions live in the cache)
- Google social auth keys (`GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`)
- AWS credentials for S3 storage
- Optional Meso features: `ANTHROPIC_API_KEY` and `MESO_*` (all no-ops when unset)

## Testing Strategy
- Test files located in `tests/` subdirectories within each app
- Uses pytest with Django integration
- Factory Boy for test data generation
- Coverage reporting available via `coverage` package
