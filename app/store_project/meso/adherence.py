"""Coach-facing adherence — cadence, not a per-week prescription percent.

Read-only aggregation over an athlete's own *done* ``SessionLog`` rows. It
lights up the roster's long-standing recency signal and ``activity`` feed
placeholders (``presenters`` flagged both as "Phase 2/3 concepts" awaiting
logged data).

Programs are date-less, so there is no "current week" to measure a percent
against (docs/meso/remove-current-week-plan.md §4a, decided 2026-07-18):
"cadence is more important to know because it can alert how much effort
they're putting in" than progress through a fixed denominator. The signal is
**recency** — how long since the athlete's last logged (done) session — plus a
secondary rolling volume count, both keyed off ``SessionLog.created_at`` (the
server-stamped log-write clock, always present and monotonic, unlike the
nullable athlete-entered ``date``) — EXCEPT for a BACKDATED log (#756), which
is keyed on its ``date`` instead. A backdated log is one whose ``date`` was
already over everywhere on Earth when it was written (``SessionLog.is_backdated``:
``date < created_at - 12h`` as a UTC date), i.e. a coach or athlete entering a
past workout; keying it on ``created_at`` would read a six-session backfill as
"trained just now". The 12h tolerance is deliberate: a US evening session dated
with the athlete's local day is NOT backdated, so ordinary logging is exactly as
before. Caveats: ``created_at``
is *write* time, so re-saving an old workout reads as fresh; any
recency-based signal penalizes an athlete who trains but doesn't log — a
coaching-culture tradeoff, not a code one; and ``athlete_log_session``
updates an existing (pending) ``SessionLog`` *in place* when it goes done —
``created_at`` is ``auto_now_add`` and keeps the row's ORIGINAL timestamp, so
a session logged pending days ago and only marked done today still orders
(and windows, for ``link_session_count``) by that original time, reading as
stale — or falling outside the 14-day window entirely — instead of today.
Closing this would need a separate written-at/completed-at timestamp, which
is out of scope for the ``created_at``-only design decided in §4a. The same
applies to a log that becomes backdated later (the coach moves its date back):
it simply starts reading on its ``date`` from then on.

Every query below is therefore split in two — non-backdated logs on
``created_at``, backdated logs on ``date`` — and the two are merged in Python
(``SessionLog.effective_at`` is the one definition of "when it counts"), which
keeps the SQL to plain comparisons that mean the same on SQLite and Postgres.

These are HISTORY reads, so they keep counting a log on a soft-deleted
session, but only the newest log of each ``(session, athlete)`` pair
(``SessionLog.objects.newest_per_pair()``, #575) — an older log of a pair
whose newest is pending counts as nothing.

Nothing here mutates state; it's a pure read layer the presenter formats.
"""

from datetime import timedelta
from datetime import timezone as dt_timezone

from django.db.models import F
from django.db.models import Q
from django.utils import timezone

from .models import CoachAthlete
from .models import Plan
from .models import SessionLog
from .models import backdated_q
from .models import not_backdated_q


def link_last_trained(link):
    """This link's athlete's most recent *done* ``SessionLog``, any live plan.

    The cadence signal's raw material: newest ``created_at`` wins, scanning
    every one of the link's **non-archived** plans (not just the newest one —
    a stale log on an older still-live plan is just as real a "last trained"
    as one on the newest). Archived plans are excluded, matching
    ``recent_logs`` / the old current-week anchor: their history is no longer
    something the athlete can see or add to, so it must not read as current
    cadence. Returns ``None`` when the link has no done logs at all (``link``
    itself may also be ``None`` — a convenience for callers that fetch it
    once and pass it straight through).
    """
    if link is None:
        return None
    base = (
        SessionLog.objects.newest_per_pair()
        .filter(
            session__week__mesocycle__plan__relationship=link,
            athlete=link.athlete,
            status=SessionLog.Status.DONE,
        )
        .exclude(session__week__mesocycle__plan__status=Plan.Status.ARCHIVED)
        .select_related("session__week__mesocycle__plan")
    )
    newest = _latest_by_effective_time(base, 1)
    return newest[0] if newest else None


def _latest_by_effective_time(logs, limit):
    """The ``limit`` newest of ``logs`` by ``SessionLog.effective_at`` (#756).

    Two plain ordered queries — non-backdated by ``created_at``, backdated by
    ``date`` — each limited to ``limit`` (the top ``limit`` overall can only
    come from the top ``limit`` of one side), merged and re-sorted in Python.
    """
    live = list(logs.not_backdated().order_by("-created_at", "-pk")[:limit])
    past = list(logs.backdated().order_by("-date", "-created_at", "-pk")[:limit])
    # The key ends in ``created_at, pk`` exactly like the SQL ordering of the
    # backdated side (``-date, -created_at, -pk``), so two backdated logs on one
    # date pick the same winner whatever ``limit`` is.
    merged = sorted(
        [*live, *past],
        key=lambda log: (log.effective_at, log.created_at, log.pk),
        reverse=True,
    )
    return merged[:limit]


def link_recency_days(link):
    """Whole days since ``link_last_trained`` — the roster pill's tone input.

    ``0`` for a log written today; ``None`` when there's no done log yet
    (mirrors the old meter's hidden state — the roster shows "No sessions
    yet" rather than a misleading number).
    """
    log = link_last_trained(link)
    if log is None:
        return None
    if log.is_backdated:
        # A backfilled workout: whole days between today and its own date.
        return (timezone.now().astimezone(dt_timezone.utc).date() - log.date).days
    return (timezone.now() - log.created_at).days


def link_session_count(link, *, days=14):
    """Distinct DONE sessions this link's athlete logged in the last ``days``.

    The cadence signal's volume half (decision Option B): a plain count, not a
    percent — a date-less program exposes no prescribed weekly frequency to
    divide by, so there is no honest denominator to build a meter from. Same
    archived-plan exclusion as ``link_last_trained``. A session logged done
    more than once (the model allows dated history) counts once.
    """
    if link is None:
        return 0
    since = timezone.now() - timedelta(days=days)
    # A backdated log is windowed on its date (as a UTC date, against the same
    # cutoff's date); every other log on created_at, as before.
    in_window = (Q(created_at__gte=since) & not_backdated_q()) | (
        Q(date__gte=since.astimezone(dt_timezone.utc).date()) & backdated_q()
    )
    return (
        SessionLog.objects.newest_per_pair()
        .filter(
            session__week__mesocycle__plan__relationship=link,
            athlete=link.athlete,
            status=SessionLog.Status.DONE,
        )
        .filter(in_window)
        .exclude(session__week__mesocycle__plan__status=Plan.Status.ARCHIVED)
        .values("session_id")
        .distinct()
        .count()
    )


def recent_logs(coach, *, limit=8):
    """The coach's athletes' most recently completed sessions (newest first).

    Scoped to the coach's *active* links (an ended relationship's history drops
    off the feed, matching the roster's athlete list), to non-**archived** plans
    (an archived plan's sessions must not resurface), and to *done* logs only —
    the feed answers "who finished a session," not "who opened
    one." Ordered by ``SessionLog.effective_at``: when the log was written
    (``created_at``), so re-saving an old workout surfaces as fresh activity and
    the order never depends on the nullable workout ``date`` — except a BACKDATED
    log (#756), which sorts on its ``date`` so a backfill does not flood the top
    of the feed. The
    log's ``athlete`` is tied to the plan's own athlete: the write path always
    enforces this, but the model carries no DB constraint, so a stray mismatched
    row (admin / import) must not surface an unrelated name + a profile link the
    coach can't open. ``select_related`` the athlete + session so the presenter
    formats each event without a per-row query.
    """
    logs = (
        SessionLog.objects.newest_per_pair()
        .filter(
            status=SessionLog.Status.DONE,
            session__week__mesocycle__plan__relationship__coach=coach,
            session__week__mesocycle__plan__relationship__status=(
                CoachAthlete.Status.ACTIVE
            ),
            athlete=F("session__week__mesocycle__plan__relationship__athlete"),
        )
        .exclude(session__week__mesocycle__plan__status=Plan.Status.ARCHIVED)
        .select_related("athlete", "session")
    )
    return _latest_by_effective_time(logs, limit)
