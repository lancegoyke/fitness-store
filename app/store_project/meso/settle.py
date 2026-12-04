"""24-hour settle sweep (5b, docs/meso/parse-at-commit-plan.md).

**Why.** 5a let a typed sub-line ("what you did") create a PENDING
``SessionLog`` with structured ``LoggedSet`` rows (``athlete_cell_write`` ->
``_upsert_parsed_set``, views.py), and the athlete finishes a session by tapping
"Finish session" (``athlete_log_session``, which writes status/date/notes only
and no longer any sets). But most Meso reads
are **DONE-only by design** — adherence, the persisted ``AthleteOneRm``,
coach ``session_results``, and the agent's grounding all filter on
``status=DONE``. A session the athlete actually did, but only ever typed into
sub-lines and never tapped "Finish session", was invisible to every one of those
— counted nowhere but the athlete's own page. This module is the fix: an
hourly sweep that promotes a PENDING log to DONE once it has gone quiet, on
the theory that "no more edits for a day" is as good a signal of "this
workout is finished" as the athlete tapping a button.

**What settles.** A ``SessionLog`` that is, ALL of:

1. ``status == PENDING``;
2. has at least one ``LoggedSet`` — parsed (typed) or structured (legacy
   history from the retired Set-row logger), the two are treated identically
   here, exactly as every DONE-only reader already treats them once a log is
   DONE;
3. ``last_activity_at <= now - MESO_SETTLE_QUIET_HOURS`` (bumped by both
   athlete write paths on a real edit — see their own docstrings/comments);
   a BACKDATED log (#756, ``SessionLog.is_backdated``: a workout entered for a
   day that was already over) uses the much shorter
   ``MESO_SETTLE_BACKDATED_QUIET_MINUTES`` (60) instead — nobody is mid-workout
   on a past day, so the 24h wait protects nothing;
4. is the **newest** log for its ``(session, athlete)`` pair, by
   ``-created_at`` — the same rule every read site already uses
   (``SessionLog.objects.filter(session=..., athlete=...).order_by
   ("-created_at").first()``). An older duplicate (however it got there) is
   dead weight, never the athlete's live record, and must never settle.

A notes-only / zero-set PENDING log never settles (rule 2) — there is nothing
for it to promote into a DONE-only read. Settling does not care whether the
session/plan is still reachable by the athlete (an archived plan, a
soft-deleted session, an ended coach link): the athlete did the work, and a
later cleanup elsewhere is a separate concern from "did this count".

**The lock contract.** ``settle_log`` takes the log's ``Plan`` row first, then
``Session.objects.select_for_update(of=("self",))`` on the exact session row,
matching both athlete write paths (``athlete_log_session`` and
``athlete_cell_write``, views.py). ``of=("self",)`` is load-bearing because
``Session.Meta.ordering`` joins ``SessionSlot``; locking that joined row would
invert the app-wide order against a restore. The shared Session lock lets all
three writers treat "read the newest log, maybe create/update it" as atomic
with respect to each other. Because the sweep's candidate list is built
*outside* any transaction, ``settle_log`` re-reads the log and re-checks every
rule once both locks are held; a stale candidate simply declines.

**Deliberately NOT here** (follow-ups, not this slice):

- no notification (push/email) telling the athlete/coach a session settled;
- no persisted "confirmed" snapshot distinct from ``SessionLog``/``LoggedSet``
  themselves (e.g. a ``PersonalRecord`` row) — PRs are still derived on read;
- (The structured Set-row logger this once left in place was retired in #578
  stage 4; typed-then-quiet and "Finish session" are the two ways a log
  completes.)
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Exists
from django.db.models import OuterRef
from django.db.models import Q
from django.db.models import Subquery
from django.utils import timezone

from store_project.analytics.events import EventName
from store_project.analytics.track import track

from . import one_rm as meso_one_rm
from . import tour as meso_tour
from .models import LoggedSet
from .models import Plan
from .models import Session
from .models import SessionLog
from .models import backdated_q
from .models import bump_plan_sync
from .models import newest_session_logs
from .models import not_backdated_q

logger = logging.getLogger(__name__)


def quiet_period():
    """How long a PENDING log must go untouched before it's eligible to settle."""
    return timedelta(hours=settings.MESO_SETTLE_QUIET_HOURS)


def backdated_quiet_period():
    """The short quiet period for a BACKDATED log (#756)."""
    return timedelta(minutes=settings.MESO_SETTLE_BACKDATED_QUIET_MINUTES)


def _backdated_cutoff_for(cutoff):
    """The backdated cutoff matching ``cutoff`` (same ``now``), when none is given."""
    return cutoff + quiet_period() - backdated_quiet_period()


def settleable_logs(cutoff, *, backdated_cutoff=None):
    """PENDING logs quiet since ``cutoff`` that are their pair's newest, with sets.

    ``Exists``/``Subquery`` rather than joins + ``distinct``: a join against
    ``sets`` would multiply rows per ``LoggedSet`` (needing a ``distinct``
    that's easy to get subtly wrong once another join is added later), and
    "the newest log for this (session, athlete) pair" isn't a per-row join
    predicate at all — it's "no other row for the same pair has a later
    ``created_at``", which is naturally a correlated subquery.

    The pair-newest ordering is the shared rule — see
    ``models.newest_session_logs`` for the ordering rationale and the full
    list of reads (including ``settle_log`` below) that share it. Without it,
    two logs sharing a ``created_at`` (the split-log rows #568 exists for;
    #699 now makes a second log impossible, so the tie-break guards legacy
    data) would sort ambiguously here, and this query could pick a
    different one of the pair than those other reads do, settling a log the
    athlete-facing surfaces never treat as current.

    ``cutoff`` is ``now - quiet_period()`` for an ordinary log;
    ``backdated_cutoff`` (default: the same ``now``'s
    ``now - backdated_quiet_period()``) applies to a BACKDATED log instead
    (#756). ``settle_log`` re-checks with the same two cutoffs.
    """
    if backdated_cutoff is None:
        backdated_cutoff = _backdated_cutoff_for(cutoff)
    newest_pk_for_pair = newest_session_logs(
        OuterRef("session"), OuterRef("athlete")
    ).values("pk")[:1]
    has_a_logged_set = LoggedSet.objects.filter(session_log=OuterRef("pk"))
    quiet_enough = (backdated_q() & Q(last_activity_at__lte=backdated_cutoff)) | (
        not_backdated_q() & Q(last_activity_at__lte=cutoff)
    )
    return (
        SessionLog.objects.filter(
            status=SessionLog.Status.PENDING,
            pk=Subquery(newest_pk_for_pair),
        )
        .filter(quiet_enough)
        .filter(Exists(has_a_logged_set))
    )


def settle_log(pk, *, cutoff, backdated_cutoff=None):
    """Settle one candidate log to DONE if it's still settleable under the lock.

    Returns whether it actually settled. See the module docstring for the
    lock contract and why every rule is re-checked here rather than trusted
    from the caller's candidate list. ``cutoff``/``backdated_cutoff`` are the
    same pair ``settleable_logs`` takes; the one that applies is chosen by the
    log's own ``is_backdated`` as read under the lock.
    """
    if backdated_cutoff is None:
        backdated_cutoff = _backdated_cutoff_for(cutoff)
    with transaction.atomic():
        lock_ids = (
            SessionLog.objects.filter(pk=pk)
            .values_list("session_id", "session__week__mesocycle__plan_id")
            .first()
        )
        if lock_ids is None:
            return False  # already gone (e.g. a history restore, an admin delete)
        session_id, plan_id = lock_ids

        # LOCK ORDER (#588) — read both ids together above, then take Plan
        # before Session, exactly like both athlete writers. A restore or hard
        # delete that wins the Plan row may remove either row while this waits;
        # treat that ordinary lost race as "nothing left to settle."
        if (
            Plan.objects.select_for_update(no_key=True).filter(pk=plan_id).first()
            is None
        ):
            return False
        if (
            Session.objects.select_for_update(of=("self",))
            .filter(pk=session_id)
            .first()
            is None
        ):
            return False

        # Re-read and re-verify EVERY settleable_logs() condition now that the
        # lock is held. The candidate list was built outside any transaction,
        # so anything could have happened to this exact row in the meantime: a
        # blur bumped `last_activity_at`, "Finish session" already completed it,
        # a newer log for this (session, athlete) pair now exists, or its sets
        # were cleared. Any of those means "not settleable, right now" — leave
        # the row exactly as it is and let the next hourly pass re-judge it on
        # its own, then-current merits.
        #
        # The log row itself is locked too (Session first, then the log — the
        # order the write paths take them in), and it must still belong to the
        # session we locked: `session_id` was read before that lock, and an
        # admin reassigning the log in between would leave us guarding the
        # wrong session while a blur on the new one edits it.
        log = (
            SessionLog.objects.filter(pk=pk)
            .select_related("session__week__mesocycle__plan", "athlete")
            .select_for_update(of=("self",))
            .first()
        )
        if log is None or log.session_id != session_id:
            return False
        # The shared newest-log rule — see models.newest_session_logs.
        newest = newest_session_logs(log.session_id, log.athlete_id).first()
        if newest is None or newest.pk != log.pk:
            return False
        if log.status != SessionLog.Status.PENDING:
            return False
        # The quiet period that applies is the log's own, read under the lock: a
        # coach moving the date back since the candidate list was built changes
        # which one it is, and must agree with `settleable_logs` (#756).
        if log.last_activity_at > (backdated_cutoff if log.is_backdated else cutoff):
            return False
        if not log.sets.exists():
            return False

        # Do NOT touch `last_activity_at` or `date` — this is a status flip
        # only, not an athlete edit, and both fields are meant to keep
        # recording the athlete's own activity/workout-day, not the sweep's.
        log.status = SessionLog.Status.DONE
        log.save(update_fields=["status"])
        # #709 PR 2: the flip changes what both screens show (status, "Logged"
        # chip), so it advances the plan's live-sync stamp. Sync-only: the
        # sweep is no edit, and ``modified`` orders the coach's working plan.
        # LOCK ORDER: the Plan row lock was taken first, above (#588).
        bump_plan_sync(plan_id)

        # Only THIS log's sets can have changed what DONE-only derivation sees
        # — refresh exactly the lifts they reference, not the whole session.
        # #708: ``lifts_for_sets`` covers each set's stamped lift (what it
        # counts toward) plus its anchor slot's CURRENT identity (what the
        # plan's cells look up), which differ after a swap/rename/link. The
        # ``select_related`` makes both ``lift``'s fallback and the anchor hop
        # free (#578 C1: ``anchor_slot`` survives a hard-deleted line-0 cell).
        sets = list(
            log.sets.select_related("exercise_slot", "prescription__exercise_slot")
        )
        meso_one_rm.refresh_one_rms(
            log.athlete,
            meso_one_rm.lifts_for_sets(sets),
            log.session.week.mesocycle.plan.unit,
        )

    # Outside the atomic block, like `athlete_log_session`'s own call to this:
    # a tour failure must never roll back a settle that already committed.
    try:
        meso_tour.advance_self_step_if_complete(log.athlete, "results")
    except Exception:
        logger.exception("meso settle: tour advance failed for SessionLog %s", pk)
    track(EventName.SESSION_COMPLETED, actor=log.athlete, subject=log, via="settle")
    return True


def settle_quiet_logs(now=None):
    """Settle every currently-quiet PENDING log; returns how many settled.

    The candidate pks are materialized up front (a plain list, no open
    transaction) precisely so one bad log's failure — caught here, not inside
    ``settle_log`` — can never wedge the rest of an hourly run.
    """
    now = now or timezone.now()
    cutoff = now - quiet_period()
    backdated_cutoff = now - backdated_quiet_period()
    pks = list(
        settleable_logs(cutoff, backdated_cutoff=backdated_cutoff).values_list(
            "pk", flat=True
        )
    )
    settled = 0
    for pk in pks:
        try:
            if settle_log(pk, cutoff=cutoff, backdated_cutoff=backdated_cutoff):
                settled += 1
        except Exception:
            logger.exception("meso settle: failed to settle SessionLog %s", pk)
            continue
    logger.info("Settled %d quiet PENDING log(s).", settled)
    return settled
