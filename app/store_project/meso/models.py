"""Tenancy, roles, and the coach↔athlete relationship spine for Meso.

This is the first real (DB-backed) slice of the Meso program designer, which
once ran entirely on a fixtures module (since retired now every screen is
DB-backed). See ``docs/archive/meso/persistence-plan.md`` (Phase 1) and
``docs/meso/decisions.md``.

Multi-coach SaaS (B1): every coach is an account, athletes are Users who log in
(B2), and the link between them is a many-to-many, athlete-consented
relationship (N1). Roles are marked by the presence of a ``CoachProfile`` /
``AthleteProfile`` rather than flags on the User model (N3).
"""

import datetime as _dt
import uuid
from collections import defaultdict
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.db import models
from django.db import router
from django.db import transaction
from django.db.models.functions import Now
from django.db.models.functions import TruncDate
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from . import parsing
from .lift_identity import Lift
from .names import clean_name


class Unit(models.TextChoices):
    KILOGRAMS = "kg", _("Kilograms")
    POUNDS = "lb", _("Pounds")


class InvalidTransition(Exception):
    """Raised when a CoachAthlete state-machine transition is not allowed."""


class CoachProfile(models.Model):
    """Marks a User as a coach; the presence of a row *is* being a coach (N3).

    Holds the coach's programming voice — the style tags and avoid-rules that
    the designer surfaces and (later) the agent is grounded on.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="coach_profile",
        verbose_name=_("User"),
    )
    display_name = models.CharField(_("Display name"), max_length=255, blank=True)
    programming_style = models.JSONField(
        _("Programming style"),
        default=list,
        blank=True,
        help_text=_(
            "List of short style tags, e.g. ['Compound-first', 'RPE-based load']."
        ),
    )
    avoid_rules = models.TextField(_("Avoid rules"), blank=True)
    default_unit = models.CharField(
        _("Default unit"), max_length=2, choices=Unit, default=Unit.POUNDS
    )
    tour_state = models.JSONField(
        _("Guided tour state"),
        default=dict,
        blank=True,
        help_text=_(
            "Guided demo onboarding tour progress (issue #430): "
            "{'step': <int>, 'status': 'active'|'dismissed'|'completed'}. "
            "An empty dict means the tour has never started."
        ),
    )
    created = models.DateTimeField(_("Time created"), auto_now_add=True)
    modified = models.DateTimeField(_("Time last modified"), auto_now=True)

    class Meta:
        verbose_name = "Coach profile"
        verbose_name_plural = "Coach profiles"

    def __str__(self):
        return self.display_name or self.user.display_name()


class SandboxSession(models.Model):
    """Marks a throwaway demo-sandbox coach account (issue #389).

    A logged-out visitor to ``/meso/demo/`` gets a real, logged-in throwaway
    coach ``User`` so every existing login-gated view / CSRF / scoping query
    just works (``docs/meso/public-sandbox-demo-plan.md``). This row is the
    marker the view-layer guards and the eventual expiry sweep key off —
    distinct from ``is_demo`` (relationship-scoped demo *data*, not a
    user-scoped sandbox *account*).
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sandbox_session",
    )
    created = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    source_ip = models.GenericIPAddressField(null=True, blank=True)

    def __str__(self):
        return f"Sandbox session for {self.user_id} (expires {self.expires_at})"


class TourEvent(models.Model):
    """One row per guided-tour funnel moment (issue #430 Phase 4 — analytics + polish).

    The ``analytics`` app is Google-Analytics-script-only — a context
    processor handing a GA property id to the template, no server-side event
    model at all (``store_project/analytics/context_processors.py``). A
    client-side GA/JS beacon would also fail the plan's own requirement that
    the funnel "can't be ad-blocked away". So this is a minimal, meso-local
    events table instead, recorded server-side at the tour's own endpoints
    (``tour.py``'s ``record_*`` helpers): one insert per event, no reads in
    the hot path. There's no dashboard yet — the owner reads this via the
    Django admin or a shell query for now (a follow-up).

    ``coach`` is ``SET_NULL`` (mirrors e.g. ``ExercisePrescription.exercise``):
    most tour activity happens on throwaway sandbox coaches the hourly expiry
    sweep deletes (``sandbox.expire_sandboxes``), and the funnel counts must
    survive that reap rather than vanishing with the row — a cascade here
    would silently erase most of the data this table exists to keep.
    """

    class Kind(models.TextChoices):
        STARTED = "started", _("Started")
        ADVANCED = "advanced", _("Step advanced")
        OPT_IN = "opt_in", _("Segment/self-action opt-in")
        DISMISSED = "dismissed", _("Dismissed")
        COMPLETED = "completed", _("Completed")
        SKIPPED = "skipped", _("Skipped (load everything)")

    class Variant(models.TextChoices):
        SANDBOX = "sandbox", _("Sandbox")
        SELF = "self", _("Real coach (self-coaching)")

    coach = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tour_events",
        verbose_name=_("Coach"),
    )
    kind = models.CharField(_("Kind"), max_length=16, choices=Kind)
    variant = models.CharField(_("Variant"), max_length=8, choices=Variant)
    step_key = models.CharField(
        _("Step key"),
        max_length=32,
        blank=True,
        help_text=_("The tour.STEPS key this event happened at/for, e.g. 'designer'."),
    )
    segment = models.CharField(
        _("Segment / action"),
        max_length=32,
        blank=True,
        help_text=_(
            "For opt_in events only: the demo segment (athletes/program/"
            "delivery/log) or self-variant action (roster_add_self/"
            "plan_create) that was opted into."
        ),
    )
    created = models.DateTimeField(_("Time created"), auto_now_add=True)

    class Meta:
        verbose_name = "Tour event"
        verbose_name_plural = "Tour events"
        ordering = ["-created"]
        indexes = [
            models.Index(fields=["kind", "created"]),
            models.Index(fields=["coach", "created"]),
        ]

    def __str__(self):
        detail = self.step_key or self.segment or "—"
        return f"{self.get_kind_display()} ({self.variant}) · {detail}"


class AthleteProfile(models.Model):
    """Cross-coach attributes that belong to the athlete, not to any one plan (D-b).

    Goals, training history, notes, and contraindications are global to the
    athlete and visible to every coach.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="athlete_profile",
        verbose_name=_("User"),
    )
    goals = models.TextField(_("Goals"), blank=True)
    unit = models.CharField(_("Unit"), max_length=2, choices=Unit, blank=True)
    training_started = models.DateField(_("Training started"), null=True, blank=True)
    notes = models.TextField(_("Notes"), blank=True)
    delivery_email_opt_out = models.BooleanField(
        _("Opted out of delivery emails"),
        default=False,
        help_text=_(
            "Set when the athlete unsubscribes from training-delivery emails "
            "(the email's List-Unsubscribe link). Web push is unaffected."
        ),
    )
    created = models.DateTimeField(_("Time created"), auto_now_add=True)
    modified = models.DateTimeField(_("Time last modified"), auto_now=True)

    class Meta:
        verbose_name = "Athlete profile"
        verbose_name_plural = "Athlete profiles"

    def __str__(self):
        return self.user.display_name()

    @property
    def training_months(self):
        """Whole months of training experience, or None if unknown."""
        if not self.training_started:
            return None
        today = timezone.localdate()
        months = (today.year - self.training_started.year) * 12 + (
            today.month - self.training_started.month
        )
        if today.day < self.training_started.day:
            months -= 1
        return max(months, 0)


class Contraindication(models.Model):
    """An injury/limitation that is global to the athlete — every coach sees it (D-b)."""

    athlete = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="contraindications",
        verbose_name=_("Athlete"),
    )
    text = models.CharField(_("Contraindication"), max_length=255)
    active = models.BooleanField(_("Active"), default=True)
    created_at = models.DateTimeField(_("Time created"), auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Contraindication"
        verbose_name_plural = "Contraindications"

    def __str__(self):
        return self.text

    @property
    def label(self):
        """Short badge form — the part before an em/en dash, e.g. 'L knee'."""
        return self.text.split("—")[0].split("–")[0].split(" - ")[0].strip()


class CoachAthleteQuerySet(models.QuerySet):
    def active(self):
        return self.filter(status=CoachAthlete.Status.ACTIVE)

    def billable(self):
        """Active links that count as a paid **seat** — excluding demo and self ones.

        A demo athlete (the one-click first-run demo, ``meso/demo.py``) is a real
        active link the coach manages on their roster, but it must not consume a
        paid seat or trip the paywall — so the billing accessors count seats off
        this, not ``active``. A coach's **self-link** (``is_self`` — programming
        for themselves, guided-tour Phase 0) is free for the same reason: it must
        never be what pushes them onto a paid plan.
        """
        return self.active().exclude(is_demo=True).exclude(is_self=True)

    def pending(self):
        return self.filter(status__in=CoachAthlete.PENDING_STATUSES)

    def waiting(self):
        """Links the athlete accepted but the coach has no seat for yet (#649)."""
        return self.filter(status=CoachAthlete.Status.ACCEPTED_WAITING)

    def closed(self):
        """Terminal-state links — declined or ended (the relationship history).

        These vanish from the active roster (only ``active()`` is shown), but the
        row + its ``ended_at``/``responded_at`` timestamp + the archived plans all
        persist, so a coach can review past athletes and re-invite them.
        """
        return self.filter(status__in=CoachAthlete.CLOSED_STATUSES)

    def for_coach(self, user):
        """Links where ``user`` is the coach (i.e. the coach's athletes)."""
        return self.filter(coach=user)

    def for_athlete(self, user):
        """Links where ``user`` is the athlete (i.e. the athlete's coaches)."""
        return self.filter(athlete=user)


class CoachAthlete(models.Model):
    """The load-bearing relationship: a coach programming for an athlete (N1).

    Many-to-many and athlete-consented — an athlete may work with several
    coaches, and either party can end the link. Relationships require the other
    party's acceptance, so a row carries a small state machine (see ``invite`` /
    ``request`` / ``accept`` / ``decline`` / ``end``).
    """

    class Status(models.TextChoices):
        PENDING_COACH_INVITE = "pending_coach_invite", _("Pending athlete acceptance")
        PENDING_ATHLETE_REQUEST = (
            "pending_athlete_request",
            _("Pending coach acceptance"),
        )
        ACTIVE = "active", _("Active")
        # The athlete accepted, but the coach's plan has no seat for them yet
        # (#649). Neither active (no seat, no program access) nor pending (the
        # athlete's answer is in); it flips to ACTIVE when the coach upgrades.
        ACCEPTED_WAITING = "accepted_waiting", _("Accepted, waiting on coach's plan")
        DECLINED = "declined", _("Declined")
        ENDED = "ended", _("Ended")

    class InvitedBy(models.TextChoices):
        COACH = "coach", _("Coach")
        ATHLETE = "athlete", _("Athlete")

    PENDING_STATUSES = (Status.PENDING_COACH_INVITE, Status.PENDING_ATHLETE_REQUEST)
    # Statuses a fresh invite/request may reopen from.
    CLOSED_STATUSES = (Status.DECLINED, Status.ENDED)
    # How long after a coach ends a link it can be restored without a re-invite
    # (#651); past that the coach re-invites and the athlete re-accepts.
    RESTORE_WINDOW = timedelta(days=30)

    coach = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="athlete_links",
        verbose_name=_("Coach"),
    )
    athlete = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="coach_links",
        verbose_name=_("Athlete"),
    )
    status = models.CharField(_("Status"), max_length=32, choices=Status.choices)
    invited_by = models.CharField(
        _("Invited by"), max_length=8, choices=InvitedBy.choices
    )
    label = models.CharField(
        _("Coach's label for the athlete"), max_length=255, blank=True, default=""
    )
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    # A demo relationship (the coach-scoped first-run demo, ``meso/demo.py``):
    # shown on the roster like any athlete, but not a billable seat and removable
    # in one click. Real relationships are never demo.
    is_demo = models.BooleanField(_("Demo relationship"), default=False)
    # A self-coaching relationship (guided-tour Phase 0): the coach on their own
    # roster, programming for themselves. A real link — plans, delivery, and
    # logging all work against the coach's real account — but never a billable
    # seat (mirroring ``is_demo``). The only row allowed with coach == athlete,
    # and ``unique(coach, athlete)`` caps a user at one.
    is_self = models.BooleanField(_("Self-coaching relationship"), default=False)
    created_at = models.DateTimeField(_("Time created"), auto_now_add=True)
    responded_at = models.DateTimeField(_("Time responded"), null=True, blank=True)
    ended_at = models.DateTimeField(_("Time ended"), null=True, blank=True)
    # Who ended an ``ended`` link (#651): only a coach-ended link is restorable
    # without a fresh invite. Blank for links that were never ended, and for
    # links ended before this column existed.
    ended_by = models.CharField(
        _("Ended by"), max_length=8, choices=InvitedBy.choices, blank=True, default=""
    )
    # The plans ``end()`` archived, as ``{plan_id: status_before}`` (#651), so a
    # restore can put back exactly those plans in exactly the state they were in.
    # Plans already archived before the end are never listed. Cleared on restore
    # and whenever the link is reopened by a fresh invite.
    ended_archived_plans = models.JSONField(
        _("Plans archived by ending"), default=dict, blank=True
    )

    objects = CoachAthleteQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Coach-athlete link"
        verbose_name_plural = "Coach-athlete links"
        constraints = [
            models.UniqueConstraint(
                fields=["coach", "athlete"], name="unique_coach_athlete"
            ),
            # coach == athlete iff ``is_self`` — a self-link is the one sanctioned
            # same-user row (guided-tour Phase 0), and ``is_self`` can never be
            # smuggled onto a two-party relationship.
            models.CheckConstraint(
                condition=(
                    models.Q(coach=models.F("athlete"), is_self=True)
                    | (~models.Q(coach=models.F("athlete")) & models.Q(is_self=False))
                ),
                name="coach_athlete_distinct_unless_self",
            ),
        ]

    def __str__(self):
        return f"{self.coach.display_name()} → {self.athlete.display_name()} ({self.status})"

    # -- state machine ----------------------------------------------------

    @classmethod
    def invite(cls, *, coach, athlete):
        """Coach invites an athlete → ``pending_coach_invite`` (awaiting athlete).

        See ``_open`` for the caller-held parent-lock contract.
        """
        return cls._open(
            coach=coach,
            athlete=athlete,
            status=cls.Status.PENDING_COACH_INVITE,
            invited_by=cls.InvitedBy.COACH,
        )

    @classmethod
    def request(cls, *, athlete, coach):
        """Athlete requests a coach → ``pending_athlete_request`` (awaiting coach).

        See ``_open`` for the caller-held parent-lock contract.
        """
        return cls._open(
            coach=coach,
            athlete=athlete,
            status=cls.Status.PENDING_ATHLETE_REQUEST,
            invited_by=cls.InvitedBy.ATHLETE,
        )

    @classmethod
    def add_self(cls, user):
        """The coach adds *themselves* as an athlete → immediately ``active``.

        Self-coaching (guided-tour Phase 0): there's no consent to gather from
        yourself, so the link skips the invite dance and lands straight on
        ``active`` with ``is_self`` set — the one row the same-user check
        constraint sanctions. Idempotent: ``unique(coach, athlete)`` caps a user
        at one self-link, an open one is returned unchanged, and a previously
        ended one reopens (its archived plans stay archived, like any re-invite).
        Never a billable seat (``billable()`` excludes ``is_self``).

        See ``_open`` for the caller-held parent-lock contract.
        """
        link, created = cls.objects.get_or_create(
            coach=user,
            athlete=user,
            defaults={
                "status": cls.Status.ACTIVE,
                "invited_by": cls.InvitedBy.COACH,
                "is_self": True,
                "responded_at": timezone.now(),
            },
        )
        if not created and link.status != cls.Status.ACTIVE:
            link.status = cls.Status.ACTIVE
            link.responded_at = timezone.now()
            link.ended_at = None
            link.ended_by = ""
            link.ended_archived_plans = {}
            link.save(
                update_fields=[
                    "status",
                    "responded_at",
                    "ended_at",
                    "ended_by",
                    "ended_archived_plans",
                ]
            )
        return link

    @classmethod
    def _open(cls, *, coach, athlete, status, invited_by):
        """Create the link, or reopen a previously declined/ended one.

        ``unique(coach, athlete)`` means there is at most one row per pair, so a
        re-invite reopens the existing row with a fresh token and status. An
        already-active or already-pending link is returned unchanged.

        CALLER MUST hold the parent ``User`` row locks (decisions.md § Row-lock
        order); this helper does not take them, on purpose.
        """
        if coach == athlete:
            raise InvalidTransition("A user cannot coach themselves.")
        link, created = cls.objects.get_or_create(
            coach=coach,
            athlete=athlete,
            defaults={"status": status, "invited_by": invited_by},
        )
        if not created and link.status in cls.CLOSED_STATUSES:
            link.status = status
            link.invited_by = invited_by
            link.token = uuid.uuid4()
            link.responded_at = None
            link.ended_at = None
            link.ended_by = ""
            link.ended_archived_plans = {}
            link.save(
                update_fields=[
                    "status",
                    "invited_by",
                    "token",
                    "responded_at",
                    "ended_at",
                    "ended_by",
                    "ended_archived_plans",
                ]
            )
        return link

    def accept(self, waiting=False):
        """Recipient accepts a pending link → ``active``.

        ``waiting=True`` records the acceptance when the coach has no seat for
        the athlete (#649): the link lands on ``accepted_waiting`` — not a seat,
        no program access — and flips to active when the coach upgrades.
        """
        if self.status not in self.PENDING_STATUSES:
            raise InvalidTransition(f"Cannot accept a link that is {self.status}.")
        self.status = self.Status.ACCEPTED_WAITING if waiting else self.Status.ACTIVE
        self.responded_at = timezone.now()
        self.save(update_fields=["status", "responded_at"])
        return self

    def decline(self):
        """Recipient declines a pending link → ``declined``.

        Also how a coach dismisses a waiting acceptance (#649).
        """
        declinable = (*self.PENDING_STATUSES, self.Status.ACCEPTED_WAITING)
        with transaction.atomic():
            # #679: the in-memory status can lag the row — ``activate_waiting``
            # flips a waiting link ACTIVE from another request, and an
            # unconditional write here would silently overwrite that seat with
            # DECLINED (leaving its plans live). Lock the link and judge the
            # fresh status, like ``end()`` does. Link row only: the callers
            # hold no User lock, and this is the first lock they take.
            fresh = CoachAthlete.objects.select_for_update(no_key=True).get(pk=self.pk)
            if fresh.status not in declinable:
                raise InvalidTransition(
                    f"Cannot decline a link that is {fresh.status}."
                )
            self.status = fresh.status
            was_waiting = self.status == self.Status.ACCEPTED_WAITING
            self.status = self.Status.DECLINED
            self.responded_at = timezone.now()
            self.save(update_fields=["status", "responded_at"])
            if was_waiting:
                self._activate_waiting_after_commit()
        return self

    def _activate_waiting_after_commit(self):
        """Seat the coach's next waiting athlete once this change commits (#659).

        The one place a seat-opening transition (end, a waiting row leaving)
        reaches ``activate_waiting``: after the surrounding transaction commits,
        never failing the request, and taking the locks in the documented order
        inside ``activate_waiting`` itself. Restore is not a seat opener.
        """
        from store_project.meso.billing.activation import _activate_after_commit

        coach_id = self.coach_id
        transaction.on_commit(lambda: _activate_after_commit(coach_id))

    def end(self, by=None):
        """Either party ends an active link → ``ended``.

        Ending archives this coach's plans for the athlete (never deletes), and
        leaves the athlete's other coaches untouched (D-c). The relationship
        and its plans move together, so a failed archive cannot leave an ended
        link pointing at live plans (#592). ``by`` ("coach"/"athlete") and the
        ``{plan_id: status_before}`` of exactly the plans archived are recorded
        so a coach-ended link can be restored (#651).
        """
        endable = (self.Status.ACTIVE, self.Status.ACCEPTED_WAITING)
        if self.status not in endable:
            raise InvalidTransition(f"Cannot end a link that is {self.status}.")
        with transaction.atomic():
            # A stale instance must not overwrite who ended the link (#651): the
            # in-memory status above can lag a concurrent end. A waiting link
            # (#659: the athlete leaving) ends like an active one, with no plans.
            if not CoachAthlete.objects.filter(pk=self.pk, status=self.status).exists():
                raise InvalidTransition("Cannot end a link that is no longer active.")
            to_archive = list(self.plans.exclude(status=Plan.Status.ARCHIVED))
            self.status = self.Status.ENDED
            self.ended_at = timezone.now()
            self.ended_by = by or ""
            self.ended_archived_plans = {str(p.pk): p.status for p in to_archive}
            self.save(
                update_fields=[
                    "status",
                    "ended_at",
                    "ended_by",
                    "ended_archived_plans",
                ]
            )
            Plan.objects.filter(pk__in=[p.pk for p in to_archive]).update(
                status=Plan.Status.ARCHIVED
            )
            # A seat just opened (#659).
            self._activate_waiting_after_commit()
        return self

    @property
    def can_restore(self):
        """A coach-ended, real, still-in-window link may be restored (#651)."""
        return (
            self.status == self.Status.ENDED
            and self.ended_by == self.InvitedBy.COACH
            and not self.is_self
            and not self.is_demo
            and self.ended_at is not None
            and self.ended_at >= timezone.now() - self.RESTORE_WINDOW
        )

    @property
    def is_active(self):
        return self.status == self.Status.ACTIVE

    @property
    def is_pending(self):
        return self.status in self.PENDING_STATUSES

    @property
    def is_waiting(self):
        return self.status == self.Status.ACCEPTED_WAITING

    @property
    def is_closed(self):
        """Terminal state — declined or ended (a row the history surface shows)."""
        return self.status in self.CLOSED_STATUSES

    @property
    def closed_at(self):
        """When the link entered its terminal state, or ``None`` while open.

        An ended link carries ``ended_at``; a declined one carries ``responded_at``
        (``decline`` stamps it). Used to order and label the relationship history.
        """
        if self.status == self.Status.ENDED:
            return self.ended_at
        if self.status == self.Status.DECLINED:
            return self.responded_at
        return None

    def recipient(self):
        """The party whose acceptance the link is waiting on (None if not pending)."""
        if self.status == self.Status.PENDING_COACH_INVITE:
            return self.athlete
        if self.status == self.Status.PENDING_ATHLETE_REQUEST:
            return self.coach
        return None

    def initiator(self):
        """The party who opened a pending link (None if not pending).

        The mirror of ``recipient()``: a coach invite is initiated by the coach,
        an athlete request by the athlete. The initiator is who may *withdraw* a
        pending link, as the recipient is who may accept/decline it.
        """
        if self.status == self.Status.PENDING_COACH_INVITE:
            return self.coach
        if self.status == self.Status.PENDING_ATHLETE_REQUEST:
            return self.athlete
        return None

    def working_plan(self):
        """This relationship's current program (most-recent non-archived).

        The plan the designer reopens, or ``None`` when the coach hasn't built
        one yet.
        """
        return (
            self.plans.exclude(status=Plan.Status.ARCHIVED)
            .order_by("-modified")
            .first()
        )

    def effective_unit(self):
        """The athlete override, coach default, or kilograms as a final fallback."""
        athlete_profile = getattr(self.athlete, "athlete_profile", None)
        if athlete_profile and athlete_profile.unit:
            return athlete_profile.unit
        coach_profile = getattr(self.coach, "coach_profile", None)
        if coach_profile and coach_profile.default_unit:
            return coach_profile.default_unit
        return Unit.KILOGRAMS

    def create_plan(self, *, title="New program", goal="", unit=None, status=None):
        """Create an individual program rooted at this relationship, with a scaffold.

        A starter ``Plan`` plus ``Plan.scaffold``'s minimal-but-usable tree, so
        the designer opens onto an editable, deliverable grid. ``unit`` defaults
        to this relationship's effective unit; ``status`` to a draft.
        """
        if unit is None:
            unit = self.effective_unit()
        plan = Plan.objects.create(
            relationship=self,
            title=title,
            goal=goal,
            status=status or Plan.Status.DRAFT,
            unit=unit,
        )
        plan.scaffold()
        return plan


class CoachInviteQuerySet(models.QuerySet):
    def for_coach(self, user):
        """Invites this coach sent."""
        return self.filter(coach=user)

    def pending(self):
        return self.filter(status=CoachInvite.Status.PENDING)

    def claimable(self):
        """Pending invites whose TTL hasn't run out (a null clock never expires)."""
        return self.filter(status=CoachInvite.Status.PENDING).filter(
            models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=timezone.now())
        )

    def overdue(self):
        """Pending invites past their TTL — the sweep's input (excludes null clocks)."""
        return self.filter(
            status=CoachInvite.Status.PENDING,
            expires_at__lte=timezone.now(),
        )

    def outstanding(self):
        """Not-yet-answered invites the coach roster surfaces (pending **or** expired)."""
        return self.filter(
            status__in=[CoachInvite.Status.PENDING, CoachInvite.Status.EXPIRED]
        )

    def due_for_reminder(self):
        """Pending invites in their reminder window that haven't been nudged yet.

        A claim link nearing its TTL — within ``INVITE_REMINDER_LEAD`` of
        ``expires_at`` but not yet past due — for which no reminder has gone out.
        A null-clock legacy invite never expires, so never needs a reminder
        (excluded by the clock filter). The ``meso_remind_expiring_invites``
        sweep's input; ``mark_reminded`` stamps each so a later sweep skips it
        (one reminder per arming cycle).
        """
        now = timezone.now()
        return self.filter(
            status=CoachInvite.Status.PENDING,
            reminder_sent_at__isnull=True,
            expires_at__isnull=False,
            expires_at__gt=now,
            expires_at__lte=now + CoachInvite.INVITE_REMINDER_LEAD,
        )


class CoachInvite(models.Model):
    """A coach's email invitation to an athlete who may not have an account yet (N4).

    The pre-relationship onboarding artifact. ``CoachAthlete.athlete`` is a
    non-null FK, so it can't represent an invite to someone who isn't a ``User``
    yet — rather than make the load-bearing relationship model nullable, the email
    invite lives here. The coach invites an *email*; we send a tokened claim link;
    whoever follows it while authenticated calls ``accept`` to **materialize** —
    and immediately activate — a ``CoachAthlete`` link.

    Distinct from ``CoachAthlete.invite`` (a peer invite between two existing
    Users awaiting the recipient's acceptance): this is email-addressed and
    **bearer-token-claimed**. The claim link is a 122-bit secret delivered to the
    invited inbox; we do not require the claiming user's email to equal the
    invited email (email-only login coexists with social providers, so a new
    athlete may sign up under a different address). The coach sees who accepted on
    the roster and can ``end`` the link if it's wrong. See
    ``docs/archive/meso/invites-plan.md``.
    """

    #: How long a fresh claim link stays valid before it must be resent (N4 P3).
    INVITE_TTL = timedelta(days=14)

    #: How far ahead of ``expires_at`` an invite earns a reminder email (N4 P4).
    INVITE_REMINDER_LEAD = timedelta(days=3)

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        ACCEPTED = "accepted", _("Accepted")
        DECLINED = "declined", _("Declined")
        REVOKED = "revoked", _("Revoked")
        EXPIRED = "expired", _("Expired")

    coach = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sent_invites",
        verbose_name=_("Coach"),
    )
    email = models.EmailField(_("Email"))
    label = models.CharField(
        _("Coach's label for the athlete"), max_length=255, blank=True, default=""
    )
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    status = models.CharField(
        _("Status"), max_length=16, choices=Status.choices, default=Status.PENDING
    )
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="claimed_invites",
        verbose_name=_("Accepted by"),
    )
    accepted_link = models.ForeignKey(
        "CoachAthlete",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("Accepted link"),
    )
    created_at = models.DateTimeField(_("Time created"), auto_now_add=True)
    responded_at = models.DateTimeField(_("Time responded"), null=True, blank=True)
    expires_at = models.DateTimeField(
        _("Expires at"),
        null=True,
        blank=True,
        help_text=_(
            "When the claim link stops working. Null = never expires "
            "(legacy invites predating the TTL)."
        ),
    )
    reminder_sent_at = models.DateTimeField(
        _("Reminder sent at"),
        null=True,
        blank=True,
        help_text=_(
            "When the expiry-reminder email went out. Null = not yet reminded "
            "this arming cycle; cleared on resend."
        ),
    )

    objects = CoachInviteQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Coach invite"
        verbose_name_plural = "Coach invites"
        constraints = [
            # At most one *pending* invite per (coach, email); a re-invite reuses
            # the open row. Closed invites (accepted/declined/revoked) don't block
            # a fresh one.
            models.UniqueConstraint(
                fields=["coach", "email"],
                condition=models.Q(status="pending"),
                name="unique_pending_coach_invite",
            ),
        ]

    def __str__(self):
        return f"{self.coach.display_name()} → {self.email} ({self.status})"

    @staticmethod
    def normalize_email(email):
        """Trim + lowercase so dedup and the partial-unique constraint agree."""
        return (email or "").strip().lower()

    def save(self, *args, **kwargs):
        self.email = self.normalize_email(self.email)
        super().save(*args, **kwargs)

    @classmethod
    def _default_expiry(cls):
        return timezone.now() + cls.INVITE_TTL

    @classmethod
    def open_for(cls, *, coach, email, label=""):
        """Open a pending invite for ``email``, reusing the coach's open row if any.

        Returns ``(invite, created)``. The email is normalized so a differently
        cased re-invite resolves to the same row (the partial-unique constraint
        enforces one pending invite per ``(coach, email)``). A fresh invite is
        stamped with a TTL (``_default_expiry``). An **outstanding** row — pending
        or expired — for the same address is reused rather than orphaned: if it's
        no longer claimable (expired or past due) it is *re-armed* (``resend`` —
        new token + reset clock); a still-live link is returned untouched. A
        previously *answered* invite (accepted/declined/revoked) does not block a
        fresh one.

        See ``CoachAthlete._open`` for the caller-held parent-lock contract.
        """
        email = cls.normalize_email(email)
        label = clean_name(label)
        invite = (
            cls.objects.filter(coach=coach, email=email)
            .filter(status__in=[cls.Status.PENDING, cls.Status.EXPIRED])
            .order_by("-created_at")
            .first()
        )
        if invite is not None:
            if not invite.is_claimable:
                invite.resend()
            if label and invite.label != label:
                invite.label = label
                invite.save(update_fields=["label"])
            return invite, False
        # No outstanding row — create one. ``get_or_create`` keeps the create
        # race-safe against the partial-unique constraint.
        return cls.objects.get_or_create(
            coach=coach,
            email=email,
            status=cls.Status.PENDING,
            defaults={"expires_at": cls._default_expiry(), "label": label},
        )

    @property
    def is_pending(self):
        return self.status == self.Status.PENDING

    @property
    def is_expired(self):
        """True once the TTL has elapsed (a null clock never expires)."""
        return self.expires_at is not None and self.expires_at <= timezone.now()

    @property
    def is_claimable(self):
        """A pending invite still within its TTL — the only state a claim accepts."""
        return self.is_pending and not self.is_expired

    @property
    def needs_reminder(self):
        """Single-invite mirror of ``due_for_reminder`` — is a reminder due now?

        A claimable invite (pending, not yet expired) with a real clock, nearing
        ``expires_at`` (within ``INVITE_REMINDER_LEAD``) and not yet reminded this
        cycle. A null clock never expires, so never qualifies.
        """
        if not self.is_claimable or self.reminder_sent_at is not None:
            return False
        if self.expires_at is None:
            return False
        return self.expires_at <= timezone.now() + self.INVITE_REMINDER_LEAD

    def mark_reminded(self):
        """Stamp that an expiry reminder went out (bookkeeping, not a transition).

        A reminded invite drops out of ``due_for_reminder`` so the sweep won't
        nudge it again this arming cycle; ``resend`` clears the stamp.
        """
        self.reminder_sent_at = timezone.now()
        self.save(update_fields=["reminder_sent_at"])
        return self

    def accept(self, user, *, waiting=False):
        """A claiming user accepts → an **active** ``CoachAthlete`` link.

        ``waiting=True`` (#649) materializes it as ``accepted_waiting`` instead —
        the coach has no seat for the athlete yet.

        The claim *is* the athlete's acceptance, so the materialized link goes
        straight to active. Idempotent against an already-active link, and resolves
        a pre-existing pending peer link to active. Raises ``InvalidTransition`` if
        the invite is no longer pending, or if the claimer is the coach (a user
        cannot coach themselves). The invite label wins when the claim creates or
        reopens the link, or fills an empty label, but not over an active link's
        existing label.
        """
        if not self.is_pending:
            raise InvalidTransition(f"Cannot accept an invite that is {self.status}.")
        if self.is_expired:
            # The link's TTL ran out; flip it to expired and refuse — never
            # materialize a link from a stale token (the claim view's backstop).
            # Keep this OUTSIDE the materialization transaction below: the
            # InvalidTransition must not roll this durable aging write back
            # with the work it prevents (#592).
            self.expire()
            raise InvalidTransition("Cannot accept an invite that has expired.")
        if user == self.coach:
            raise InvalidTransition("A coach cannot accept their own invite.")
        with transaction.atomic():
            existing = (
                CoachAthlete.objects.filter(coach=self.coach, athlete=user)
                .values_list("status", flat=True)
                .first()
            )
            opens_link = existing is None or existing in CoachAthlete.CLOSED_STATUSES
            link = CoachAthlete.invite(coach=self.coach, athlete=user)
            if link.is_pending:
                link.accept(waiting=waiting)
            invite_label = clean_name(self.label)
            # A link may already be active through another path, with a label the
            # coach edited since this email was sent; a stale claim must not revert
            # it. Creating or reopening is a fresh deliberate act, so its invite
            # label wins even over one preserved across end/reopen. An empty label
            # is still a gap worth filling; that can refill a deliberately cleared
            # label, but is less harmful than replacing a name the coach typed.
            if invite_label and (opens_link or not clean_name(link.label)):
                link.label = invite_label
                link.save(update_fields=["label"])
            self.status = self.Status.ACCEPTED
            self.accepted_by = user
            self.accepted_link = link
            self.responded_at = timezone.now()
            self.save(
                update_fields=[
                    "status",
                    "accepted_by",
                    "accepted_link",
                    "responded_at",
                ]
            )
        return link

    def decline(self):
        """The recipient declines a pending invite → ``declined``."""
        if not self.is_pending:
            raise InvalidTransition(f"Cannot decline an invite that is {self.status}.")
        self.status = self.Status.DECLINED
        self.responded_at = timezone.now()
        self.save(update_fields=["status", "responded_at"])
        return self

    def revoke(self):
        """The coach cancels an outstanding invite → ``revoked``.

        Works on a pending **or expired** invite — a coach dismissing a dead
        invite off their roster is the same gesture as cancelling a live one. An
        already-answered invite (accepted/declined/revoked) can't be revoked.
        """
        if self.status not in (self.Status.PENDING, self.Status.EXPIRED):
            raise InvalidTransition(f"Cannot revoke an invite that is {self.status}.")
        self.status = self.Status.REVOKED
        self.responded_at = timezone.now()
        self.save(update_fields=["status", "responded_at"])
        return self

    def expire(self):
        """A past-due pending invite ages out → ``expired`` (the sweep / lazy aging).

        Distinct from ``revoke`` (a coach's deliberate cancel): expiry is the TTL
        running out. Only a pending invite that is actually past due can expire —
        the caller (``accept`` backstop, claim view, ``meso_expire_invites``)
        already knows it's overdue, but the guard keeps the transition honest.
        """
        if not self.is_pending:
            raise InvalidTransition(f"Cannot expire an invite that is {self.status}.")
        if not self.is_expired:
            raise InvalidTransition("Cannot expire an invite that is not past due.")
        self.status = self.Status.EXPIRED
        self.save(update_fields=["status"])
        return self

    def resend(self):
        """Re-arm an outstanding invite: a fresh token + a reset TTL.

        The explicit *resend* action — and the re-arm path ``open_for`` uses. A
        **new token** rotates the secret so the previously emailed link dies (per
        the Phase-3 decision); the clock resets and an expired invite returns to
        pending so it's claimable again. The reminder stamp is cleared so the
        fresh cycle re-earns a reminder near its new expiry. Only an outstanding
        invite (pending or expired) can be resent — an answered one
        (accepted/declined/revoked) is terminal; a fresh invite goes through
        ``open_for`` instead.
        """
        if self.status not in (self.Status.PENDING, self.Status.EXPIRED):
            raise InvalidTransition(f"Cannot resend an invite that is {self.status}.")
        self.token = uuid.uuid4()
        self.status = self.Status.PENDING
        self.expires_at = self._default_expiry()
        self.responded_at = None
        self.reminder_sent_at = None
        self.save(
            update_fields=[
                "token",
                "status",
                "expires_at",
                "responded_at",
                "reminder_sent_at",
            ]
        )
        return self


class CoachSubscription(models.Model):
    """A coach's billing state — a thin local mirror of Stripe (S6 billing, Phase 1).

    Meso is a multi-coach SaaS (B1); the coach pays (D1). This 1:1-with-the-coach
    row holds just enough to **gate a request without calling Stripe** (D8): the
    status, the Stripe ids (null until a card is actually collected), the mirrored
    period/trial clocks, and the last seat ``quantity`` synced to Stripe (a cache,
    not the truth). Stripe is the source of truth; this is the fast local read.

    Two product knobs gate off one predicate, ``is_active`` (D10): the **seat
    cap** (∞ active athletes when active, else ``FREE_SEAT_LIMIT``) and the **AI
    agent** (paid-only — the Claude agent has real per-call cost, so the free tier
    gets none). A ``comped`` status (D12) means the owner and the seeded demo
    coaches are never paywalled.

    The **trial is local** (D3): a no-card 14-day trial is just ``status=trialing``
    + a ``trial_end`` clock — Stripe is untouched until the coach actually
    subscribes. A lapsed trial reads inactive immediately (``is_active`` checks the
    clock); a Phase-2 qcluster sweep flips the persisted status back to ``free``.
    A coach who subscribes *during* that local trial gets a **Stripe trial**
    instead (#555): Checkout is given ``subscription_data.trial_end`` = the local
    clock, so Stripe creates the subscription ``trialing`` rather than charging
    immediately. That row still reads ``status=trialing`` locally, but now carries
    a ``stripe_subscription_id`` — ``is_stripe_trial`` is the predicate that tells
    the two apart, and ``has_live_stripe_subscription`` folds it into "this coach
    already has a real Stripe subscription, don't open a second Checkout." See
    ``docs/meso/billing-plan.md``.

    Phase 1 is this model + the ``billing/access.py`` accessor + the local trial +
    the comped seed/admin — **no Stripe and nothing enforced** (the Stripe
    Checkout/Portal/webhook land in Phase 2; the invite/agent choke points wire
    the gates in at Phase 3). See ``docs/meso/billing-plan.md``.
    """

    #: Free-tier seat cap — active athletes a non-paying coach may hold (open
    #: value, rec 1). Beyond this a free coach must start a trial or subscribe.
    FREE_SEAT_LIMIT = 1

    #: No-card local trial length, in days (open value, rec 14 — matches the
    #: invite TTL cadence).
    TRIAL_DAYS = 14

    #: Free-tier AI-agent allowance — agent runs a non-paying coach may make per
    #: calendar month (open value, set to 5). The Phase-5 metered refinement of the
    #: old binary free=no-agent gate (D4): a free coach gets a taste of the Claude
    #: agent before paying; beyond this the agent endpoint 402s. A run = an
    #: ``AgentProposalBatch`` (the batch table is the ledger — see ``billing/access.py``).
    FREE_AGENT_ALLOWANCE = 5

    #: Paid-tier (flat plan) AI-agent allowance — agent runs a trialing/active coach
    #: may make per calendar month (D14, set to 150). Under the **flat monthly Pro
    #: plan** the agent is the only per-run cost, so a generous-but-bounded cap keeps
    #: worst-case COGS per coach knowable (cap × ~$0.10) instead of open-ended; the
    #: agent-usage tracking measures real spend so this can be tuned from data. Only a
    #: ``comped`` coach (owner/demo) is uncapped. See ``docs/meso/billing-plan.md``.
    PAID_AGENT_ALLOWANCE = 150

    class Status(models.TextChoices):
        FREE = "free", _("Free")
        TRIALING = "trialing", _("Trialing")
        ACTIVE = "active", _("Active")
        PAST_DUE = "past_due", _("Past due")
        CANCELED = "canceled", _("Canceled")
        COMPED = "comped", _("Comped")

    #: Statuses that grant full (unlimited) access — the single gating predicate
    #: (a trialing row is only *really* active while its clock holds; see
    #: ``is_active``).
    ACTIVE_STATUSES = (Status.TRIALING, Status.ACTIVE, Status.COMPED)

    #: Statuses where a *real, current, paying-or-about-to-pay* Stripe subscription
    #: exists — active or temporarily past_due (a failed payment, not yet
    #: canceled). Deliberately excludes ``trialing``: even when it carries a
    #: ``stripe_subscription_id`` (a Stripe trial, #555) the coach hasn't paid
    #: yet, and ``agent_usage_report`` uses this tuple for revenue/``is_paid`` —
    #: counting a trial as paid would be false COGS/margin accounting. A Stripe
    #: trial is instead its own predicate (``is_stripe_trial``); the stale-event
    #: guard and the double-checkout guard use ``has_live_stripe_subscription``,
    #: which folds both together. ``canceled`` is a dead subscription (its ids
    #: are kept only for history). Used to decide whether to touch Stripe (seat
    #: sync) and to protect the tracked subscription from stale events for a
    #: different id.
    LIVE_STRIPE_STATUSES = (Status.ACTIVE, Status.PAST_DUE)

    coach = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="coach_subscription",
        verbose_name=_("Coach"),
    )
    status = models.CharField(
        _("Status"), max_length=16, choices=Status.choices, default=Status.FREE
    )
    stripe_subscription_id = models.CharField(
        _("Stripe subscription id"),
        max_length=255,
        blank=True,
        default="",
        help_text=_("Null until the coach actually subscribes (enters a card)."),
    )
    stripe_item_id = models.CharField(
        _("Stripe subscription item id"),
        max_length=255,
        blank=True,
        default="",
        help_text=_("The per-seat subscription line item — for seat-quantity updates."),
    )
    stripe_base_item_id = models.CharField(
        _("Stripe base subscription item id"),
        max_length=255,
        blank=True,
        default="",
        help_text=_(
            "The flat base ($9.99/mo) line item, fixed at quantity 1 (S6 Phase 6). "
            "Seat sync only resizes the per-seat item, never this one."
        ),
    )
    trial_end = models.DateTimeField(
        _("Trial ends at"),
        null=True,
        blank=True,
        help_text=_("Set locally when the no-card trial starts; null = never trialed."),
    )
    current_period_end = models.DateTimeField(
        _("Current period ends at"),
        null=True,
        blank=True,
        help_text=_("Mirrored from Stripe for paid coaches."),
    )
    cancel_at = models.DateTimeField(
        _("Scheduled to end at"),
        null=True,
        blank=True,
        help_text=_(
            "Mirrored from Stripe: when a cancelled subscription ends (Stripe's "
            "cancel_at, or the period end when cancel_at_period_end is set). Null "
            "= not scheduled to end."
        ),
    )
    quantity = models.PositiveIntegerField(
        _("Synced seat quantity"),
        default=0,
        help_text=_("Last seat count synced to Stripe — a cache, not the truth."),
    )
    created = models.DateTimeField(_("Time created"), auto_now_add=True)
    modified = models.DateTimeField(_("Time last modified"), auto_now=True)

    class Meta:
        verbose_name = "Coach subscription"
        verbose_name_plural = "Coach subscriptions"

    def __str__(self):
        return f"{self.coach.display_name()} ({self.status})"

    # -- derived gating predicate ----------------------------------------

    @property
    def is_stripe_trial(self):
        """True for a ``trialing`` row that already has a Stripe subscription (#555).

        A coach who clicks Subscribe during their local no-card trial gets a real
        Stripe subscription created ``trialing`` (Checkout is given
        ``subscription_data.trial_end`` = the local clock) — Stripe, not the local
        clock, ends this trial. Distinguishes that from the ordinary no-card local
        trial, which never has a ``stripe_subscription_id``.
        """
        return self.status == self.Status.TRIALING and bool(self.stripe_subscription_id)

    @property
    def has_live_stripe_subscription(self):
        """True when a *real* Stripe subscription exists for this coach (#555).

        ``LIVE_STRIPE_STATUSES`` (active/past_due) plus a Stripe trial
        (``is_stripe_trial``) — used wherever code must not open a second
        Checkout session or let a stale webhook event for another subscription
        id take over: a Stripe-trial coach already has one, even though they
        haven't been charged yet.
        """
        return bool(self.stripe_subscription_id) and (
            self.status in self.LIVE_STRIPE_STATUSES or self.is_stripe_trial
        )

    @property
    def is_trial_expired(self):
        """True once a local trial's clock has run out (never fires off-trial).

        A null clock never expires (defensive — ``start_trial`` always sets one),
        mirroring the invite slice's "null clock never expires" semantics. A
        **Stripe trial** (#555) never expires here either — once Stripe is
        tracking the trial (``stripe_subscription_id`` set), Stripe ends it and
        the webhook mirrors that; the local clock must never lock out a coach
        whose card is already on file.
        """
        return (
            self.status == self.Status.TRIALING
            and self.trial_end is not None
            and self.trial_end <= timezone.now()
            and not self.stripe_subscription_id
        )

    @property
    def is_active(self):
        """The single access predicate — full (unlimited) access right now.

        Trialing/active/comped grant access, **except** a *local* trialing row
        whose clock has lapsed (the status flip to ``free`` is the Phase-2
        sweep's job, but the gate is correct the instant the trial ends — lazy
        expiry). A Stripe trial (#555) is exempt from that lazy expiry —
        ``is_trial_expired`` never fires once Stripe is tracking it.
        """
        return self.status in self.ACTIVE_STATUSES and not self.is_trial_expired

    # -- state machine ----------------------------------------------------

    def start_trial(self):
        """Begin the no-card local trial → ``trialing`` (free → trialing only).

        Single-use: a row that has ever trialed (``trial_end`` set, even after it
        lapsed back to ``free``) can't re-arm a second free trial. No Stripe is
        touched — the trial is pure local state until a card is collected.

        Blanks any leftover ``stripe_subscription_id``/``stripe_item_id``
        (#555 P2-2) and ``cancel_at`` (adversarial review of #556): a FREE row
        can carry a dead Stripe id — and a stale scheduled-end date — through
        an admin edit (e.g. a canceled subscriber reset to free by hand)
        without this a fresh trial would read as ``is_stripe_trial`` and
        never lazily expire on the local clock, or would show "Pro until" a
        date that has nothing to do with this trial.
        """
        if self.status != self.Status.FREE:
            raise InvalidTransition(f"Cannot start a trial from {self.status}.")
        if self.trial_end is not None:
            raise InvalidTransition("This coach has already used their free trial.")
        self.status = self.Status.TRIALING
        self.trial_end = timezone.now() + timedelta(days=self.TRIAL_DAYS)
        self.stripe_subscription_id = ""
        self.stripe_item_id = ""
        self.cancel_at = None
        self.save(
            update_fields=[
                "status",
                "trial_end",
                "stripe_subscription_id",
                "stripe_item_id",
                "cancel_at",
                "modified",
            ]
        )
        return self

    def expire_trial(self):
        """A past-due local trial lapses → ``free`` (the Phase-2 sweep / lazy aging).

        Only a trialing row that is actually past due can expire; ``trial_end`` is
        preserved so the trial stays single-use (a lapsed coach can't re-trial).
        ``cancel_at`` is cleared (adversarial review of #556) so a lapsed
        trial can't carry forward a stale scheduled-end date into whatever
        this row becomes next.
        """
        if self.status != self.Status.TRIALING:
            raise InvalidTransition(f"Cannot expire a trial that is {self.status}.")
        if not self.is_trial_expired:
            raise InvalidTransition("Cannot expire a trial that is not past due.")
        self.status = self.Status.FREE
        self.cancel_at = None
        self.save(update_fields=["status", "cancel_at", "modified"])
        return self

    @classmethod
    def comp(cls, coach):
        """Mark a coach ``comped`` — unlimited, no Stripe (D12). Idempotent upsert.

        For the owner and seeded demo coaches, who are never paywalled.
        ``cancel_at`` is reset to ``None`` (adversarial review of #556): a row
        comped over a subscription that was scheduled to end must not keep
        showing "Pro until" that date once it's comped and unlimited.
        """
        sub, _ = cls.objects.update_or_create(
            coach=coach, defaults={"status": cls.Status.COMPED, "cancel_at": None}
        )
        return sub

    @classmethod
    def start_trial_for(cls, coach):
        """Get-or-create the coach's row and start their trial (the view entry point)."""
        # Lazy import (#509): ``analytics.track`` imports ``meso.sandbox``, which
        # imports ``meso.models`` — a module-level import here would be circular.
        from store_project.analytics.events import EventName
        from store_project.analytics.track import track

        # Two concurrent callers could both read a ``free`` row and both start
        # the trial, recording ``subscription_started`` twice (#540). Lock in
        # ``billing.webhooks._lock_mirror``'s order (the row if it exists, else
        # the coach's user row, then re-read) so this can't deadlock against a
        # webhook delivery. ``start_trial``'s own status check is the re-check:
        # the loser raises ``InvalidTransition``, which both callers handle.
        # Both row mutexes are ``no_key`` (#611): that still excludes competing
        # trial starts, while the User fallback does not block the commit-time
        # FK KEY SHARE of a concurrent insert (e.g. ``comp``'s row).
        with transaction.atomic():
            sub = cls.objects.select_for_update(no_key=True).filter(coach=coach).first()
            if sub is None:
                get_user_model().objects.select_for_update(no_key=True).filter(
                    pk=coach.pk
                ).first()
                sub, _ = cls.objects.select_for_update(no_key=True).get_or_create(
                    coach=coach
                )
            sub.start_trial()
        # subscription_started analytics: one choke point for both
        # ``billing_start_trial`` and ``start_coaching``'s ``plan=trial``. Only
        # the winner of a concurrent start gets here (#540).
        track(
            EventName.SUBSCRIPTION_STARTED,
            actor=coach,
            subject=sub,
            via="trial",
            status=sub.status,
        )
        return sub


# ---------------------------------------------------------------------------
# Program schema (Phase 2; reshaped to a fixed lineup in the P0 schema cutover)
#
# The periodized plan a coach builds for an athlete:
#
#   Plan → Mesocycle → SessionSlot (fixed day)  ─┐
#                    → Week ────────────────────┼→ Session (week × day instance)
#                    → SessionSlot → ExerciseSlot (fixed row) → Prescription (cell = row × week)
#
# ``SessionSlot``/``ExerciseSlot`` are the mesocycle's fixed lineup — the day and
# exercise-row *identity*, shared across every week of the block. ``Prescription``
# is a per-week cell of freeform TEXT (Phase 2a spreadsheet parity: ``line`` 0 =
# the prescription, lines 1+ = optional sub-rows) plus the one-week ``skipped``
# exception; structure is derived on demand by ``parsing.parse_prescription``.
# Its resolving properties (``name``/``exercise``/``exercise_id``/``tags``)
# delegate to the slot, so read sites keep working unchanged.
# ``ExerciseSlot``/``Prescription`` together replace the old per-week
# ``ExercisePrescription`` row (retired). ``ExerciseSlot.exercise`` links to the
# catalog ``Exercise`` when one matches and falls back to free text otherwise
# (the B4 hybrid). Owned per coach↔athlete relationship (D-a) so each coach
# programs independently. The shape is driven by what the designer
# (``static/js/meso.js``) renders; see ``serializers.serialize_plan`` for the
# mapping back to that shape.
# ---------------------------------------------------------------------------


class PlanQuerySet(models.QuerySet):
    def for_coach(self, user):
        """Plans this coach owns through an *active* relationship (N2/D-a)."""
        return self.filter(
            relationship__coach=user,
            relationship__status=CoachAthlete.Status.ACTIVE,
        )

    def for_athlete(self, user):
        """Plans across all of the athlete's active coaches."""
        return self.filter(
            relationship__athlete=user,
            relationship__status=CoachAthlete.Status.ACTIVE,
        )

    def editable_by(self, user):
        """Plans this coach may open + edit in the designer.

        The designer + autosave surface: plans coached over an *active*
        relationship (``for_coach``), plus the coach's own template plans
        (parity plan §3.4 — a template is edited in the same grid, no second
        editor). Kept as its own gate because the designer endpoints all
        route through it.
        """
        return self.filter(
            models.Q(
                relationship__coach=user,
                relationship__status=CoachAthlete.Status.ACTIVE,
            )
            | models.Q(is_template=True, owner=user)
        )

    def active(self):
        return self.filter(status=Plan.Status.ACTIVE)


def bump_plan_sync(plan_id, *, modified=None):
    """Advance a plan's ``sync_version`` by one (#709 PR 2); returns nothing.

    One atomic ``UPDATE ... SET sync_version = sync_version + 1`` so concurrent
    writers never lose a bump. A ``modified`` timestamp, when given, is stamped
    in the same statement (``_touch_plan``); the athlete-side bumps (Finish, notes,
    settle) leave it alone because ``modified`` orders the coach's "working
    plan" redirect and an athlete tapping Finish must not reorder that.

    LOCK ORDER: this UPDATE takes the Plan row's FOR NO KEY UPDATE lock, so it
    belongs to the Plan step of Plan -> Session -> Prescription (decisions.md,
    "Row-lock order"). Every caller inside a transaction already holds the
    Plan lock (``select_for_update(no_key=True)`` or ``record_plan_action``)
    before it runs, which makes this a re-entrant no-op for the lock; the one
    autocommit caller (``plan_deliver`` via ``_touch_plan``) holds no other row
    lock, so it cannot invert the order either. Never call it
    BEFORE taking that lock in a path that goes on to lock a Session or
    Prescription: it would acquire the Plan row late, after a lower-order lock.
    """
    updates = {"sync_version": models.F("sync_version") + 1}
    if modified is not None:
        updates["modified"] = modified
    Plan.objects.filter(pk=plan_id).update(**updates)


def read_plan_sync(plan_id):
    """The plan's current ``sync_version`` (one small query), or 0 if gone.

    Serializers read this BEFORE any row they return, so a write that commits
    mid-serialization can only pair NEW rows with an OLD stamp (harmless: the
    next poll refetches). The reverse, OLD rows under a NEW stamp, would tell a
    client "you're current" about a payload that predates the write (#718).
    """
    return (
        Plan.objects.filter(pk=plan_id).values_list("sync_version", flat=True).first()
        or 0
    )


class Plan(models.Model):
    """A periodized training plan rooted at one coach↔athlete ``relationship`` (D-a).

    A **template** plan (parity plan §3.4) is a ``Plan`` with
    ``is_template=True``, no ``relationship`` (no athlete), and an ``owner`` —
    the coach whose library it belongs to. Templates are edited in the same
    designer grid as any plan; "new from template" / batch-deliver is a deep
    copy (``duplicate_for``).
    """

    class Status(models.TextChoices):
        DRAFT = "draft", _("Draft")
        ACTIVE = "active", _("Active")
        ARCHIVED = "archived", _("Archived")

    relationship = models.ForeignKey(
        CoachAthlete,
        on_delete=models.CASCADE,
        related_name="plans",
        verbose_name=_("Relationship"),
        null=True,
        blank=True,
    )
    # Template plans (parity plan §3.4): a reusable program with no athlete.
    # ``owner`` is the coach whose template library it belongs to; regular
    # relationship plans leave it NULL (their coach rides the relationship).
    is_template = models.BooleanField(_("Template"), default=False)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="template_plans",
        verbose_name=_("Owner"),
        null=True,
        blank=True,
    )
    # The pending invite a template was written for (#643): "write the program
    # now, start it once they accept". A hint for the accept email and the
    # roster's one-click "Start <title>" — the invite holds no program. No DB-
    # level FK (same call as ``Event.actor``): a
    # constraint would take a KEY SHARE lock on the invite row at every
    # template insert's COMMIT, against the accept path that locks the invite
    # (decisions.md § Row-lock order). SET_NULL still runs in Python on delete.
    for_invite = models.ForeignKey(
        "CoachInvite",
        on_delete=models.SET_NULL,
        db_constraint=False,
        null=True,
        blank=True,
        related_name="written_templates",
        verbose_name=_("Written for invite"),
    )
    title = models.CharField(_("Title"), max_length=255)
    # Goals/focus are per-plan (D-b); the athlete's contraindications stay global.
    goal = models.CharField(_("Goal"), max_length=255, blank=True)
    status = models.CharField(
        _("Status"), max_length=16, choices=Status, default=Status.DRAFT
    )
    unit = models.CharField(
        _("Unit"), max_length=2, choices=Unit, default=Unit.KILOGRAMS
    )
    created = models.DateTimeField(_("Time created"), auto_now_add=True)
    modified = models.DateTimeField(_("Time last modified"), auto_now=True)
    # Live-sync change stamp (#709 PR 2). Bumped with ``F() + 1`` in the same
    # transaction as every write either screen can see (see ``bump_plan_sync``),
    # so the coach's designer and the athlete's logger can poll one integer and
    # fetch the full payload only when it moved. ``modified`` can't do this job:
    # it is only touched by designer edits and has timestamp resolution, so two
    # writes in the same tick are indistinguishable.
    sync_version = models.PositiveBigIntegerField(
        _("Sync version"), default=0, db_default=0
    )

    objects = PlanQuerySet.as_manager()

    class Meta:
        ordering = ["-created"]
        verbose_name = "Plan"
        verbose_name_plural = "Plans"
        constraints = [
            # A template plan has no relationship — it belongs to its owner's
            # library, not to an athlete (parity plan §3.4).
            models.CheckConstraint(
                condition=(
                    models.Q(is_template=False) | models.Q(relationship__isnull=True)
                ),
                name="template_plan_has_no_relationship",
            ),
        ]

    def __str__(self):
        athlete = self.athlete
        if athlete is None:
            # Template plans (and any relationship-less row) have no athlete
            # to name — fall back to the bare title rather than crash.
            return f"{self.title} (template)" if self.is_template else self.title
        return f"{self.title} ({athlete.display_name()})"

    @property
    def coach(self):
        """The coach who owns this plan.

        Via the relationship for a regular plan; a template plan's coach is
        its ``owner``. May be ``None`` for a relationship-less row with no
        owner — callers beware.
        """
        if self.relationship_id is None:
            return self.owner
        return self.relationship.coach

    @property
    def athlete(self):
        """The plan's athlete."""
        if self.relationship_id is None:
            return None
        return self.relationship.athlete

    @property
    def is_demo(self):
        """Whether this plan belongs to a demo relationship (``CoachAthlete.is_demo``).

        Analytics events about a plan record this at write time (#509): "Remove
        demo data" deletes the plan, and the dashboard still has to leave the
        coach's demo work out. A template plan has no relationship, so never.
        """
        return self.relationship_id is not None and self.relationship.is_demo

    def is_editable_by(self, user):
        """Whether ``user`` (a coach) may open + edit this plan in the designer.

        Editable by its coach over an *active* relationship; a template plan
        is editable by its ``owner`` (no relationship required, §3.4). Mirrors
        ``PlanQuerySet.editable_by`` for a single fetched plan.
        """
        if self.is_template:
            return self.owner_id == user.id
        return (
            self.relationship_id is not None
            and self.relationship.coach_id == user.id
            and self.relationship.is_active
        )

    def scaffold(self, *, days=2):
        """Seed a minimal-but-usable starter tree onto this (bare) plan.

        One block, the current week, and ``days`` fixed training-day slots each
        with a starter exercise-row slot and its week-1 cell — so the designer
        opens onto an editable, deliverable grid rather than an empty shell
        (there is no add-mesocycle / add-week UI yet, and a day needs a row to
        edit). Used by ``CoachAthlete.create_plan``. Returns ``self``.
        """
        mesocycle = Mesocycle.objects.create(
            plan=self, name="Block 1", order=0, week_count=4
        )
        week = Week.objects.create(
            mesocycle=mesocycle,
            index=1,
            phase="Accum",
            volume=70,
            intensity=65,
        )
        for day in range(1, days + 1):
            slot = SessionSlot.objects.create(
                mesocycle=mesocycle, day_number=day, name=f"Day {day}", order=day - 1
            )
            Session.objects.create(week=week, session_slot=slot)
            exercise_slot = ExerciseSlot.objects.create(
                session_slot=slot, name="New exercise", order=0
            )
            Prescription.objects.create(exercise_slot=exercise_slot, week=week)
        return self

    def duplicate_for(self, relationship, *, title=None, status=None):
        """Deep-copy this plan's live program tree onto another relationship.

        The batch-deliver primitive (parity plan §3.1): each recipient gets an
        **independent, live-editable copy** — no link back to the source, no
        shared rows, so editing one client's program never touches another's.
        Copies only the *live* tree (soft-deleted weeks/days/rows stay behind);
        every cell's whole line stack — text, ``skipped``, sub-lines — comes
        across verbatim. ``delivered_at`` resets — the copy is undelivered
        until a deliver stamps it. Returns the new ``Plan``.
        """
        copy = Plan.objects.create(
            relationship=relationship,
            title=title or self.title,
            goal=self.goal,
            status=status or Plan.Status.DRAFT,
            unit=self.unit,
        )
        self._copy_tree_into(copy)
        return copy

    def save_as_template(self, owner, *, title=None):
        """Copy this plan into ``owner``'s template library.

        Templates are coach-authored programs only: the shared tree copy skips
        athlete-authored cells and never copies logs, delivery rows, or delivery
        stamps.
        """
        copy = Plan.objects.create(
            owner=owner,
            relationship=None,
            is_template=True,
            title=title or self.title,
            goal=self.goal,
            status=Plan.Status.ACTIVE,
            unit=self.unit,
        )
        self._copy_tree_into(copy)
        return copy

    def _copy_tree_into(self, copy):
        """Copy this plan's live programming tree into an already-created plan."""
        for mesocycle in self.mesocycles.order_by("order"):
            meso_copy = Mesocycle.objects.create(
                plan=copy,
                name=mesocycle.name,
                order=mesocycle.order,
                week_count=mesocycle.week_count,
            )
            live_slots = list(
                mesocycle.session_slots.filter(deleted_at__isnull=True).order_by(
                    "order", "day_number"
                )
            )
            slot_map = {}
            for slot in live_slots:
                slot_map[slot.pk] = SessionSlot.objects.create(
                    mesocycle=meso_copy,
                    day_number=slot.day_number,
                    name=slot.name,
                    bias=slot.bias,
                    order=slot.order,
                )
            exercise_map = {}
            live_exercise_slots = list(
                ExerciseSlot.objects.filter(
                    session_slot__in=live_slots, deleted_at__isnull=True
                ).order_by("order")
            )
            for row in live_exercise_slots:
                exercise_map[row.pk] = ExerciseSlot.objects.create(
                    session_slot=slot_map[row.session_slot_id],
                    exercise=row.exercise,
                    name=row.name,
                    order=row.order,
                    tags=list(row.tags or []),
                    tempo=row.tempo,
                    rest=row.rest,
                    note=row.note,
                )
            live_weeks = list(
                mesocycle.weeks.filter(deleted_at__isnull=True).order_by("index")
            )
            week_map = {}
            for week in live_weeks:
                week_map[week.pk] = Week.objects.create(
                    mesocycle=meso_copy,
                    index=week.index,
                    phase=week.phase,
                    volume=week.volume,
                    intensity=week.intensity,
                    is_deload=week.is_deload,
                )
            Session.objects.bulk_create(
                [
                    Session(
                        week=week_map[session.week_id],
                        session_slot=slot_map[session.session_slot_id],
                    )
                    for session in Session.objects.filter(
                        week__in=live_weeks,
                        session_slot__in=live_slots,
                        deleted_at__isnull=True,
                    )
                ]
            )
            Prescription.objects.bulk_create(
                [
                    Prescription(
                        exercise_slot=exercise_map[cell.exercise_slot_id],
                        week=week_map[cell.week_id],
                        line=cell.line,
                        text=cell.text,
                        skipped=cell.skipped,
                    )
                    for cell in Prescription.objects.filter(
                        week__in=live_weeks,
                        exercise_slot__in=live_exercise_slots,
                        athlete_authored=False,
                    )
                ]
            )
        return copy


class Mesocycle(models.Model):
    """A training block within a plan — one bar in the macrocycle rail."""

    plan = models.ForeignKey(
        Plan,
        on_delete=models.CASCADE,
        related_name="mesocycles",
        verbose_name=_("Plan"),
    )
    name = models.CharField(_("Name"), max_length=255)
    order = models.PositiveIntegerField(_("Order"), default=0)
    # Planned length; Week rows are only materialized for blocks being designed.
    week_count = models.PositiveIntegerField(_("Week count"), default=4)

    class Meta:
        ordering = ["order"]
        verbose_name = "Mesocycle"
        verbose_name_plural = "Mesocycles"
        constraints = [
            models.UniqueConstraint(
                fields=["plan", "order"], name="unique_mesocycle_order"
            ),
        ]

    def __str__(self):
        return self.name

    def append_week(self):
        """Materialize the next week in this block — a new column, not a clone.

        Since the P0 fixed-lineup cutover, ``SessionSlot``/``ExerciseSlot`` are
        block-level identity **shared** across every week, so a new week never
        deep-copies sessions/exercise rows — it just adds a ``Session`` instance
        per live slot and ``Prescription`` cells per live exercise slot, with the
        row's freeform *text* (the whole line stack — prescription line plus any
        sub-lines, Phase 2a) carried forward from the latest live week as a
        starting point the coach then tweaks. Each new cell starts clean —
        ``skipped`` (a one-week exception) is never carried forward. The new
        week is live and visible to the athlete at once (2d, edits are live):
        adding a future week is a pure grid append with no pointer to move.
        ``week_count`` grows to stay >= the highest materialized index so the
        periodization rail stays honest. Returns the new ``Week``.

        A genuinely degenerate block — no weeks AND no slots yet — seeds one
        starter day (mirroring ``Plan.scaffold``) so the result is immediately
        editable. That is *not* the same thing as "no source week": since
        ``SessionSlot``/``ExerciseSlot`` are block-level identity that
        survives a week's soft delete (P0 fixed-lineup cutover), a block can
        have live slots with every one of its weeks soft-deleted — reachable
        because ``week_delete`` only guards the *plan's* last live week, not
        the block's (docs/meso/remove-current-week-plan.md §4b). Seeding a
        fresh starter day on top of those surviving slots would leave the old
        live slots with no session/cell in any live week — an orphaned block
        next to a redundant "Day 1." So the starter-day seed is gated on the
        slots, not the source week: a block with live slots always reuses
        them, whether or not it currently has a source week to carry text
        from.

        The source is the latest **live** week (a soft-deleted week is not a
        template to build from), but the new week's ``index`` is one past the
        highest index over **all** weeks, deleted included — a soft-deleted
        week keeps its ``(mesocycle, index)`` row, so indexing off only the
        live weeks could collide with it under ``unique_week_index``.

        """
        source = self.weeks.filter(deleted_at__isnull=True).order_by("-index").first()
        max_index = self.weeks.aggregate(m=models.Max("index"))["m"] or 0
        next_index = max_index + 1
        week = Week.objects.create(
            mesocycle=self,
            index=next_index,
            phase=source.phase if source else "",
            volume=source.volume if source else 0,
            intensity=source.intensity if source else 0,
            is_deload=source.is_deload if source else False,
        )
        live_slots = list(
            self.session_slots.filter(deleted_at__isnull=True).order_by(
                "order", "day_number"
            )
        )
        if source is None and not live_slots:
            slot = SessionSlot.objects.create(
                mesocycle=self, day_number=1, name="Day 1", order=0
            )
            Session.objects.create(week=week, session_slot=slot)
            exercise_slot = ExerciseSlot.objects.create(
                session_slot=slot, name="New exercise", order=0
            )
            Prescription.objects.create(exercise_slot=exercise_slot, week=week)
        else:
            Session.objects.bulk_create(
                [Session(week=week, session_slot=slot) for slot in live_slots]
            )
            # The whole line stack carries forward (Phase 2a): line 0's
            # prescription text plus any sub-lines (the RPE row, cues) — the
            # coach then tweaks the new column. ``skipped`` (a one-week
            # exception) never carries. No source week (the emptied-but-slots-
            # survive edge case above) means there's nothing to carry forward
            # at all — ``source_cells`` just stays empty and every cell below
            # falls through to its blank default.
            source_cells = defaultdict(dict)
            if source is not None:
                for cell in Prescription.objects.filter(
                    week=source, exercise_slot__deleted_at__isnull=True
                ):
                    source_cells[cell.exercise_slot_id][cell.line] = cell.text
            live_exercise_slots = ExerciseSlot.objects.filter(
                session_slot__in=live_slots, deleted_at__isnull=True
            )
            new_cells = []
            for exercise_slot in live_exercise_slots:
                lines = source_cells.get(exercise_slot.pk) or {0: ""}
                for line, text in lines.items():
                    new_cells.append(
                        Prescription(
                            exercise_slot=exercise_slot,
                            week=week,
                            line=line,
                            text=text,
                        )
                    )
            if new_cells:
                Prescription.objects.bulk_create(new_cells)
        if week.index > self.week_count:
            self.week_count = week.index
            self.save(update_fields=["week_count"])
        return week


class SessionSlot(models.Model):
    """The fixed DAY definition, shared across every week of a mesocycle.

    The P0 fixed-lineup cutover: a training day's identity (name/bias/order)
    used to live per-week on ``Session`` and get deep-copied on every
    ``append_week``; it now lives once here, at the block level. A ``Session``
    is just this slot's per-week instance (a thin join row anchoring logging).
    """

    mesocycle = models.ForeignKey(
        Mesocycle,
        on_delete=models.CASCADE,
        related_name="session_slots",
        verbose_name=_("Mesocycle"),
    )
    day_number = models.PositiveIntegerField(_("Day number"))
    name = models.CharField(_("Name"), max_length=255, blank=True)
    bias = models.CharField(_("Bias"), max_length=255, blank=True)
    order = models.PositiveIntegerField(_("Order"), default=0)
    # Soft delete (designer framework Phase 0) — see ``Week.deleted_at``. Because
    # this row is now the day's *only* identity (shared across weeks), deleting
    # it removes the day from the whole block at once — see ``soft_delete``.
    deleted_at = models.DateTimeField(
        _("Deleted at"), null=True, blank=True, default=None
    )

    class Meta:
        ordering = ["order", "day_number"]
        verbose_name = "Session slot"
        verbose_name_plural = "Session slots"

    def __str__(self):
        return f"Day {self.day_number} · {self.name}".rstrip(" ·")

    def soft_delete(self):
        """Remove this day from the whole block: stamp self + cascade.

        A ``SessionSlot`` is block-wide identity, so deleting it is a
        block-wide removal (the new fixed-lineup semantics — this is not the
        same as the old per-week ``Session`` delete). Cascades to this slot's
        live ``ExerciseSlot`` rows and every week's ``Session`` instance of this
        day, mirroring ``Week.soft_delete``'s convention. Returns ``self``.
        """
        now = timezone.now()
        self.deleted_at = now
        self.save(update_fields=["deleted_at"])
        self.exercise_slots.filter(deleted_at__isnull=True).update(deleted_at=now)
        self.sessions.filter(deleted_at__isnull=True).update(deleted_at=now)
        return self


class ExerciseSlot(models.Model):
    """The fixed EXERCISE row, shared across every week of a mesocycle.

    A table row's identity — catalog link/free-text name/tags — used to live
    per-week on ``ExercisePrescription`` and get deep-copied on every
    ``append_week``; it now lives once here. The per-week numbers (and rare
    one-week exceptions) live on the ``Prescription`` cell instead.
    """

    session_slot = models.ForeignKey(
        SessionSlot,
        on_delete=models.CASCADE,
        related_name="exercise_slots",
        verbose_name=_("Session slot"),
    )
    exercise = models.ForeignKey(
        "exercises.Exercise",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="meso_exercise_slots",
        verbose_name=_("Catalog exercise"),
    )
    name = models.CharField(_("Name"), max_length=255)
    order = models.PositiveIntegerField(_("Order"), default=0)
    # Tags describe identity, so they live here (moved off the old
    # per-week ``ExercisePrescription.tags``).
    tags = models.JSONField(_("Tags"), default=list, blank=True)
    # Spreadsheet-parity per-EXERCISE columns (Phase 2a, plan §2.2 / D2):
    # Tempo (``201``/``ISO``/``DYN``) and Rest (``60s``/``2-3m``/``PRN``) are
    # per-row in every template generation, not per-week — they moved here off
    # the old per-week cell. ``note`` is the per-exercise instructions/cues
    # column (the templates' merged Coach Comment — "where the how-to lives").
    tempo = models.CharField(_("Tempo"), max_length=64, blank=True)
    rest = models.CharField(_("Rest"), max_length=64, blank=True)
    note = models.TextField(_("Instructions"), blank=True)
    # Soft delete (designer framework Phase 0) — see ``Week.deleted_at``. Removes
    # this exercise row from the whole block at once (all weeks).
    deleted_at = models.DateTimeField(
        _("Deleted at"), null=True, blank=True, default=None
    )

    class Meta:
        ordering = ["order"]
        verbose_name = "Exercise slot"
        verbose_name_plural = "Exercise slots"

    def __str__(self):
        return self.name

    @property
    def is_catalog_linked(self):
        """True when this row is backed by a catalog ``Exercise`` (B4 hybrid)."""
        return self.exercise_id is not None

    def soft_delete(self):
        """Remove this exercise row from the whole block (all weeks at once).

        No cascade needed: a ``Prescription`` cell has no ``deleted_at`` of its
        own — it is live only while both its slot and its week are live, so
        hiding this slot hides every week's cell for it via the join. Returns
        ``self``.
        """
        self.deleted_at = timezone.now()
        self.save(update_fields=["deleted_at"])
        return self


class Week(models.Model):
    """One week within a mesocycle — a column in the designer's week strip."""

    mesocycle = models.ForeignKey(
        Mesocycle,
        on_delete=models.CASCADE,
        related_name="weeks",
        verbose_name=_("Mesocycle"),
    )
    index = models.PositiveIntegerField(_("Week number"))
    phase = models.CharField(_("Phase"), max_length=64, blank=True)
    volume = models.PositiveIntegerField(_("Volume"), default=0)
    intensity = models.PositiveIntegerField(_("Intensity"), default=0)
    is_deload = models.BooleanField(_("Deload"), default=False)
    # When the coach last sent the deliver nudge (2d: a notify marker +
    # snapshot timestamp, never a visibility gate — the athlete sees live weeks
    # regardless).
    delivered_at = models.DateTimeField(_("Delivered at"), null=True, blank=True)
    # Soft delete (designer framework Phase 0): a week is *live* iff this is
    # None. The delete endpoint stamps only this row — children are hidden by
    # serializers/lookups filtering live rows at each level of the walk, not by
    # a cascading write, so an independently-deleted child stays deleted if a
    # later undo restores this week. See docs/archive/meso/designer-framework-plan.md.
    deleted_at = models.DateTimeField(
        _("Deleted at"), null=True, blank=True, default=None
    )

    class Meta:
        ordering = ["index"]
        verbose_name = "Week"
        verbose_name_plural = "Weeks"
        constraints = [
            models.UniqueConstraint(
                fields=["mesocycle", "index"], name="unique_week_index"
            ),
        ]

    def __str__(self):
        return f"{self.mesocycle.name} · Wk {self.index}"

    def soft_delete(self):
        """Stamp this week deleted, cascading to its ``Session`` instances.

        A ``Session`` is now a real (week, ``SessionSlot``) join row, so — per
        the P0 fixed-lineup cascade rules — soft-deleting a week also stamps its
        sessions (its ``Prescription`` cells carry no ``deleted_at`` of their own
        and are hidden via the join to this dead week regardless). Returns
        ``self``.
        """
        now = timezone.now()
        self.deleted_at = now
        self.save(update_fields=["deleted_at"])
        self.sessions.filter(deleted_at__isnull=True).update(deleted_at=now)
        return self


class Session(models.Model):
    """A training day *within a week* — a column in the designer grid.

    THINNED by the P0 fixed-lineup cutover: this is now just a (week ×
    ``SessionSlot``) instance, anchoring logging (``SessionLog``). Identity
    (day_number/name/bias/order) delegates to the slot via properties so
    existing read sites (``session.name`` etc.) keep working unchanged.
    """

    week = models.ForeignKey(
        Week,
        on_delete=models.CASCADE,
        related_name="sessions",
        verbose_name=_("Week"),
    )
    session_slot = models.ForeignKey(
        SessionSlot,
        on_delete=models.CASCADE,
        related_name="sessions",
        verbose_name=_("Session slot"),
    )
    # Soft delete (designer framework Phase 0) — see ``Week.deleted_at``.
    deleted_at = models.DateTimeField(
        _("Deleted at"), null=True, blank=True, default=None
    )

    class Meta:
        ordering = ["session_slot__order", "session_slot__day_number"]
        verbose_name = "Session"
        verbose_name_plural = "Sessions"
        constraints = [
            models.UniqueConstraint(
                fields=["week", "session_slot"], name="unique_session_week_slot"
            ),
        ]

    def __str__(self):
        return f"Day {self.day_number} · {self.name}".rstrip(" ·")

    @property
    def day_number(self):
        return self.session_slot.day_number

    @property
    def name(self):
        return self.session_slot.name

    @property
    def bias(self):
        return self.session_slot.bias

    @property
    def order(self):
        return self.session_slot.order

    def cells(self):
        """This week's live line-0 (prescription) cells for this day, in row order.

        Replaces the old ``session.prescriptions`` related manager: a cell
        lives iff its ``ExerciseSlot`` is live (the week is already pinned by
        ``self.week``, which is assumed live — callers already filter weeks).
        Line 0 only — one cell per exercise row, which is what every "a row's
        cell this week" caller (logging, snapshots, reorder id-sets) means;
        the freeform sub-lines (Phase 2a) come from ``line_cells``.
        """
        return (
            Prescription.objects.filter(
                week=self.week,
                exercise_slot__session_slot=self.session_slot,
                exercise_slot__deleted_at__isnull=True,
                line=0,
            )
            .select_related("exercise_slot")
            .order_by("exercise_slot__order")
        )

    def line_cells(self):
        """This week's live sub-line cells (line >= 1) for this day, stack order.

        The freeform per-week sub-rows beneath each prescription (Phase 2a,
        plan §2.3/§2.6): RPE rows, cues, logged deviations. Blank-text rows
        are kept (a cleared sub-line is a blank cell, not a deleted row) —
        serializers drop them at render time.
        """
        return (
            Prescription.objects.filter(
                week=self.week,
                exercise_slot__session_slot=self.session_slot,
                exercise_slot__deleted_at__isnull=True,
                line__gte=1,
            )
            .select_related("exercise_slot")
            .order_by("exercise_slot__order", "line")
        )

    def trainable_cells(self):
        """This week's cells the athlete actually trains — excludes one-week skips.

        The week-at-a-time display/logging surfaces (the designer program grid, the
        athlete session + logger, results) render only trainable rows: a ``skipped``
        cell is "not trained this week" and must not appear as a loggable blank row
        (the P1 multi-week table renders it as an em-dash instead). ``cells()`` still
        returns every cell for structure-preserving logic (snapshots).
        """
        return self.cells().filter(skipped=False)


class Prescription(models.Model):
    """A CELL = one ``ExerciseSlot`` row × one ``Week`` × one ``line`` of text.

    The spreadsheet-parity cutover (Phase 2a, docs/meso/spreadsheet-parity-plan.md
    §2): a cell stops being seven structured fields and becomes ONE freeform
    ``text`` string (``4 x 6, RPE 9, 225`` / ``3 x 12-15`` / ``AMRAP`` — whatever
    the coach types). Structure is *derived on demand* by
    ``parsing.parse_prescription`` — never persisted as truth.

    ``line`` orders a vertical stack of per-week cells within an exercise row:
    line 0 is the sets/reps prescription, lines 1+ are optional freeform
    sub-rows (the templates' per-week RPE row, logged execution, an in-cell
    substitution, a note — §2.3/§2.6; nothing is hardcoded to "RPE"). Each
    (line × week) cell is independently filled or empty; the old structured
    ``swap_*``/per-week ``note`` collapse into these sub-lines as plain text.

    ``skipped`` survives as the one structured per-week exception (§2.1): the
    em-dash "not trained this week" cell, which athlete surfaces must exclude
    from logging — distinct from the row not existing at all.

    There is deliberately **no** ``deleted_at`` here: a cell lives iff its slot
    *and* its week are both live; clearing a sub-line = blanking its ``text``
    (spreadsheet semantics), not deleting the row — keeps undo simple.

    Identity is entirely the slot's now (the one-week ``swap_*`` override is
    gone — a substitution is text in a sub-line): the resolving properties
    below just delegate, keeping read sites (``one_rm`` keying,
    ``_exercise_key``, …) working unchanged.
    """

    exercise_slot = models.ForeignKey(
        ExerciseSlot,
        on_delete=models.CASCADE,
        related_name="cells",
        verbose_name=_("Exercise slot"),
    )
    week = models.ForeignKey(
        Week,
        on_delete=models.CASCADE,
        related_name="cells",
        verbose_name=_("Week"),
    )
    # Position in the exercise's vertical stack: 0 = the prescription line,
    # 1+ = freeform sub-rows (RPE, cues, logged deviations, …).
    line = models.PositiveIntegerField(_("Line"), default=0)
    text = models.TextField(_("Text"), blank=True)
    # Per-week exception: this week's cell is a deliberate skip (renders as an
    # em-dash), distinct from the row not existing at all. Applies to the
    # exercise × week, so it is only ever meaningful on line 0.
    skipped = models.BooleanField(_("Skipped"), default=False)
    # This line (line >= 1) is a PERFORMANCE record, not a coach cue: the text
    # is a set somebody logged (Phase 4a, #709). Every reader that treats
    # athlete data as athlete data (the delivery diff, results targets, fill,
    # the athlete page's ``sub_lines``) keys on this flag, so a coach-entered
    # set line is performance to all of them too. It does NOT say who typed it
    # — ``entered_by_coach`` does. A line is one of three kinds:
    #
    #   cue                 athlete_authored=False  (the coach's plan or note)
    #   athlete set line    athlete_authored=True,  entered_by_coach=False
    #   coach set line      athlete_authored=True,  entered_by_coach=True
    #
    # An athlete-entered line stays OUT of the coach's undo/redo snapshot
    # machinery: an athlete's freeform sub-line write records no ``PlanAction``,
    # and a coach undo/redo must never overwrite or hard-delete it
    # (``history.py``). Existing cells are coach cues, so the default is
    # ``False`` and no backfill is needed.
    athlete_authored = models.BooleanField(_("Athlete authored"), default=False)
    # Who typed a performance line: the coach, logging the set for the athlete
    # (#709). Only meaningful together with ``athlete_authored=True`` — a row
    # with this set and ``athlete_authored=False`` (an old container in a
    # rolling deploy can write one) is a plain cue. A coach set line is the
    # coach's own entry, so undo/redo treats it like any coach edit until the
    # athlete edits it; the athlete's edit flips this back to ``False`` and the
    # line becomes theirs. ``db_default`` so an old container inserting a
    # Prescription without the column doesn't fail.
    entered_by_coach = models.BooleanField(
        _("Entered by coach"), default=False, db_default=False
    )
    # The client token of the new-line write that last saved this cell (#709),
    # or "". A new-line write that collides is relocated to the next free line;
    # if its response is lost the client replays it, and without this the
    # replay would relocate again and land the same text on a second line.
    # Both write endpoints look the token up first and, on a match, answer with
    # this cell and write nothing. A save that changes the text clears it,
    # unless the save carries that same token (an edit of the line that write
    # made); a restore puts back the token recorded with the restored state
    # (snapshots recorded before #726 carry none, and then an unchanged line
    # keeps its token) (#726). Never matched on text: three identical sets are
    # normal.
    client_token = models.CharField(
        _("Client token"), max_length=64, blank=True, default="", db_default=""
    )

    class Meta:
        ordering = ["exercise_slot__order", "line"]
        verbose_name = "Prescription"
        verbose_name_plural = "Prescriptions"
        constraints = [
            models.UniqueConstraint(
                fields=["exercise_slot", "week", "line"],
                name="unique_cell_slot_week_line",
            ),
        ]

    def __str__(self):
        return self.name

    @property
    def is_athlete_entered(self):
        """A performance line the athlete typed (the coach may not overwrite it)."""
        return self.athlete_authored and not self.entered_by_coach

    @property
    def is_coach_set(self):
        """A performance line the coach logged on the athlete's behalf (#709)."""
        return self.athlete_authored and self.entered_by_coach

    def parsed(self):
        """Best-effort derived structure for this cell's text (never raises)."""
        from .parsing import parse_prescription

        return parse_prescription(self.text)

    @property
    def name(self):
        """The row's name — always the slot's (identity is never per-week now)."""
        return self.exercise_slot.name

    @property
    def exercise(self):
        return self.exercise_slot.exercise

    @property
    def exercise_id(self):
        return self.exercise_slot.exercise_id

    @property
    def tags(self):
        """Identity tags always come from the slot — never per-week."""
        return list(self.exercise_slot.tags or [])

    @property
    def is_catalog_linked(self):
        """True when this row is backed by a catalog ``Exercise`` (B4)."""
        return self.exercise_id is not None


# ---------------------------------------------------------------------------
# Logging (models now, athlete-facing UI in a later slice)
#
# Defined here so results/`last`-load derivation has a home; the logging UI and
# PWA land with the athlete slice.
# ---------------------------------------------------------------------------


# The one ordering that answers "which log is THE current one for a
# (session, athlete) pair" (#567/#568/#579). Since #699 the database allows
# only one log per pair, so this ordering is a guard for legacy data, not a
# live need. Shared by ``newest_session_logs``, ``newest_session_log_ids`` and
# the correlated subquery below so it can't drift.
NEWEST_LOG_ORDER = ("-created_at", "-pk")


def _newest_log_pk_subquery(session_ref, athlete_ref):
    """A scalar subquery: the pk of the newest ``SessionLog`` for one pair.

    ``session_ref``/``athlete_ref`` are the ``OuterRef``s naming the pair on the
    outer query. The newest log is chosen over ALL the pair's logs regardless
    of status; a caller's status filter is applied on top of that choice, never
    inside it. The rule lives here once, for both ``SessionLogQuerySet.
    newest_per_pair`` and ``LoggedSetQuerySet.on_newest_log``.

    Since #699 the database guarantees one log per pair, so this normally
    picks the only one; the newest-log ordering is a guard for legacy data.
    """
    return models.Subquery(
        SessionLog.objects.filter(session_id=session_ref, athlete_id=athlete_ref)
        .order_by(*NEWEST_LOG_ORDER)
        .values("pk")[:1]
    )


# #756 — recording a workout on a past date.
#
# ``TIME_ZONE`` is UTC and there is no per-user zone, so the server cannot know
# an athlete's local day. Two deliberately coarse, zone-free bounds stand in:
#
# * A date is in the FUTURE only when it is later than ``now + 14h`` (UTC+14 is
#   the furthest-ahead zone): "a day that has not started anywhere on Earth".
#   A US athlete's evening, when the server's own "today" is already tomorrow,
#   is therefore never rejected.
# * A log is BACKDATED only when its ``date`` was already over EVERYWHERE on
#   Earth when the log was written: ``date < (created_at - 12h)`` as a UTC date
#   (UTC-12 is the furthest-behind zone). A US evening session dated with the
#   athlete's local day is NOT backdated, so it keeps counting as training
#   "now" for cadence, the PR toast and the settle sweep.
FUTURE_DATE_TOLERANCE = timedelta(hours=14)
BACKDATED_TOLERANCE = timedelta(hours=12)


def latest_allowed_log_date(now=None):
    """The latest workout date a client may post: ``(now + 14h)`` as a UTC date."""
    return (
        ((now or timezone.now()) + FUTURE_DATE_TOLERANCE)
        .astimezone(_dt.timezone.utc)
        .date()
    )


def _backdated_threshold():
    """``(created_at - 12h)`` as a UTC date, as a queryset expression.

    Simple on both backends: a datetime minus a constant interval, truncated to
    a date in UTC (Postgres: ``(created_at - interval) AT TIME ZONE 'UTC'`` cast
    to ``date``; SQLite: Django's registered ``django_datetime_cast_date``).
    """
    return TruncDate(
        models.ExpressionWrapper(
            models.F("created_at") - BACKDATED_TOLERANCE,
            output_field=models.DateTimeField(),
        ),
        tzinfo=_dt.timezone.utc,
    )


def backdated_q():
    """``Q`` for ``SessionLog.is_backdated`` (#756): dated, and before the threshold."""
    return models.Q(date__isnull=False, date__lt=_backdated_threshold())


def not_backdated_q():
    """``Q`` for the complement of ``backdated_q`` (undated, or within tolerance).

    Spelled out rather than ``~backdated_q()`` so a NULL ``date`` is plainly
    "not backdated" and never falls out of the result via SQL's three-valued NOT.
    """
    return models.Q(date__isnull=True) | models.Q(date__gte=_backdated_threshold())


class SessionLogQuerySet(models.QuerySet):
    def create_for_pair(self, session, athlete, **fields):
        """Insert the pair's log, or return the one that already exists (#699).

        ``meso_sessionlog_one_per_athlete_session`` makes a second log for a
        ``(session, athlete)`` pair impossible. Both athlete write paths hold
        the ``Session`` row lock and read ``newest_session_logs`` first, so the
        second of two racing athlete writes waits and then finds the first's
        log; this fallback covers writers that do NOT take that lock (admin,
        seed/demo) when their row is already committed. It cannot cover one
        still in flight: an admin add of the same pair, uncommitted while an
        athlete's first write holds the ``Session`` lock, makes this INSERT
        wait on the unique index while the admin's commit-time FK check waits
        on that lock, and Postgres aborts one side with a deadlock error
        (staff-only, same instant; no row is doubled or lost). The insert runs in its
        own savepoint so a lost race does not poison the caller's transaction,
        and the loser adopts the winner's row rather than raising or doubling.

        The locked writers that can meet an unlocked admin/seed insert include
        ``prescription_skip``'s un-skip and the undo/redo re-derives (#719).
        """
        try:
            with transaction.atomic():
                return self.create(session=session, athlete=athlete, **fields)
        except IntegrityError:
            existing = newest_session_logs(session, athlete).first()
            if existing is None:
                raise
            return existing

    def backdated(self):
        """Logs whose ``date`` was already over everywhere when they were written.

        The queryset form of ``SessionLog.is_backdated`` (#756); an undated log
        is never backdated.
        """
        return self.filter(backdated_q())

    def not_backdated(self):
        """Every other log: undated, or dated within the 12h tolerance."""
        return self.filter(not_backdated_q())

    def newest_per_pair(self):
        """Only the logs that are the newest for their ``(session, athlete)`` pair.

        One log per pair is a database guarantee since #699; the newest-log
        choice stays as a guard for legacy data.
        """
        return self.filter(
            pk=_newest_log_pk_subquery(
                models.OuterRef("session_id"), models.OuterRef("athlete_id")
            )
        )


class SessionLog(models.Model):
    """An athlete's record of having trained a planned session."""

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        DONE = "done", _("Done")

    # RESTRICT (#700): a hard delete of the session (or anything above it)
    # refuses while it holds this log; the athlete's own account delete still
    # takes it via ``athlete``. See ``LoggedSet.exercise_slot``.
    session = models.ForeignKey(
        Session,
        on_delete=models.RESTRICT,
        related_name="logs",
        verbose_name=_("Session"),
    )
    athlete = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="meso_session_logs",
        verbose_name=_("Athlete"),
    )
    date = models.DateField(_("Date"), null=True, blank=True)
    status = models.CharField(
        _("Status"), max_length=16, choices=Status, default=Status.PENDING
    )
    notes = models.TextField(_("Notes"), blank=True)
    created_at = models.DateTimeField(_("Time created"), auto_now_add=True)
    # 24h settle sweep (5b, settle.py). Bumped by both athlete write paths
    # (a typed sub-line blur, "Finish session") on a REAL edit —
    # never on an untouched re-blur — so the sweep can tell "still being
    # worked on" from "quietly abandoned". BOTH defaults matter: `db_default`
    # keeps an INSERT from OLD code (a rolling deploy's outgoing web
    # container, or a dev DB someone switches back to `main` on) from
    # failing on a NOT-NULL column it doesn't know to set; `default` gives a
    # freshly-built ORM instance a Python-side value without a round trip.
    # Existing rows get the migration's own NOW(), so a pre-5b pending log
    # settles one quiet period after deploy — by design, no backfill.
    last_activity_at = models.DateTimeField(
        _("Last activity"), default=timezone.now, db_default=Now()
    )
    # #719: True while a COACH action is the only reason this log exists, i.e.
    # a coach action (a grid write, an un-skip re-derive) created it and the
    # athlete has not touched it since (a real edit of theirs, or any post to
    # the log endpoint, clears it). A coach action may reap an empty log only
    # when this is set: an athlete-started or
    # athlete-dated log is theirs even with no sets and no notes. `db_default`
    # for the same rolling-deploy reason as `last_activity_at`; existing rows
    # read False ("the athlete's"), so a coach path never reaps one.
    opened_by_coach = models.BooleanField(
        _("Opened by coach"), default=False, db_default=False
    )

    objects = SessionLogQuerySet.as_manager()

    class Meta:
        ordering = ["-date", "-created_at"]
        verbose_name = "Session log"
        verbose_name_plural = "Session logs"
        constraints = [
            models.UniqueConstraint(
                fields=["session", "athlete"],
                name="meso_sessionlog_one_per_athlete_session",
            )
        ]

    def __str__(self):
        return f"{self.athlete.display_name()} · {self.session}"

    @property
    def is_backdated(self):
        """Whether the workout date was over everywhere when the log was written.

        ``date < (created_at - 12h)`` as a UTC date (#756); the property form of
        ``SessionLogQuerySet.backdated``. Backdated logs are keyed on their
        ``date`` by cadence, skip the PR toast, and settle after a short quiet
        period. An undated log is never backdated.
        """
        if self.date is None:
            return False
        created = self.created_at or timezone.now()
        threshold = (created - BACKDATED_TOLERANCE).astimezone(_dt.timezone.utc).date()
        return self.date < threshold

    @property
    def effective_at(self):
        """When the workout counts as having happened, for cadence and feeds.

        A backdated log reads as its ``date`` (start of that UTC day); every
        other log stays on ``created_at``, the server-stamped write clock.
        """
        if self.is_backdated:
            return _dt.datetime.combine(self.date, _dt.time.min, _dt.timezone.utc)
        return self.created_at


# ---------------------------------------------------------------------------
# Delivery / lightweight versioning (Phase 4; reframed by 2d)
#
# Delivering a week stamps ``Week.delivered_at`` and records a ``WeekDelivery``
# snapshot of the week at that moment. Since 2d (parity plan §3.3) delivery is
# a one-time notify + history record — never a visibility gate (the athlete
# sees every edit live). The snapshots are retention/history: they feed the
# deliver screen's optional "changes since last delivery" diff and, later, the
# PR engine's prescribed-vs-performed record.
# ---------------------------------------------------------------------------


class WeekDelivery(models.Model):
    """A snapshot of a week at the moment a coach delivered it to the athlete."""

    week = models.ForeignKey(
        Week,
        on_delete=models.CASCADE,
        related_name="deliveries",
        verbose_name=_("Week"),
    )
    delivered_at = models.DateTimeField(_("Delivered at"))
    payload = models.JSONField(_("Payload"), default=dict, blank=True)
    created_at = models.DateTimeField(_("Time created"), auto_now_add=True)

    class Meta:
        ordering = ["-delivered_at"]
        verbose_name = "Week delivery"
        verbose_name_plural = "Week deliveries"

    def __str__(self):
        return f"{self.week} · delivered {self.delivered_at:%Y-%m-%d}"


# ---------------------------------------------------------------------------
# Agent proposals (Phase 1 of the agent slice — B6)
#
# The agent is a *proposal engine behind the existing review gate*: it writes
# ``ProposedChange`` rows grouped into an ``AgentProposalBatch``; the coach still
# approves (apply lands in Phase 2). Proposals are inert until then, so writing
# them is safe. See ``docs/archive/meso/agent-plan.md``.
# ---------------------------------------------------------------------------


class AgentProposalBatch(models.Model):
    """One agent run: the coach's instruction + the batch of edits it proposed.

    The batch is also the **per-run usage ledger** (agent-usage tracking v1): one
    Claude call today, so the token usage + estimated cost live right on the row
    (``docs/meso/agent-usage-plan.md`` U1). ``coach`` (who pays) + ``plan`` (→
    athlete) + ``model`` were already the attribution; the usage/cost
    columns and the ``trigger`` / ``billing_status`` snapshots close the gap so a
    later report can split COGS (paid) vs CAC (free/trial) and find the heavy seats.
    """

    class Status(models.TextChoices):
        # The agent run happens off the request thread (Phase 4): a batch starts
        # DRAFTING, then the background job flips it to PENDING (ready for review)
        # or FAILED (with the reason in ``error``).
        DRAFTING = "drafting", _("Drafting")
        PENDING = "pending", _("Pending review")
        FAILED = "failed", _("Failed")
        APPLIED = "applied", _("Applied")
        DISMISSED = "dismissed", _("Dismissed")

    class Trigger(models.TextChoices):
        # What kicked off the run — a slicing dimension for the usage report.
        # ``eval`` runs (the golden corpus) are excluded from cost reporting.
        MANUAL = "manual", _("Manual")
        DRAFT = "draft", _("Draft with AI")
        EVAL = "eval", _("Eval")

    plan = models.ForeignKey(
        Plan,
        on_delete=models.CASCADE,
        related_name="proposal_batches",
        verbose_name=_("Plan"),
    )
    # The block the coach was viewing when they kicked off this run (§4b,
    # docs/meso/remove-current-week-plan.md) — captured once at request time
    # and frozen here, because grounding + validation run in a BACKGROUND JOB
    # and apply happens on a LATER coach request; nothing downstream can re-read
    # a live "current" pointer across that time gap without risking a different
    # answer each time (or, post-``is_current``, silently defaulting to block 1
    # while the coach works block 2 — the exact regression this field fixes).
    # ``SET_NULL`` IS LOAD-BEARING: this batch is also the usage/cost ledger
    # (agent-usage tracking v1), so deleting a block must never cascade into
    # deleting billing history. ``null=True`` additionally covers legacy rows
    # (created before this field existed) and any caller that doesn't pin a
    # block (the eval harness, direct/test callers) — those degrade to the
    # empty-block grounding guard, never to a silent earliest-live re-derivation.
    mesocycle = models.ForeignKey(
        "Mesocycle",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="proposal_batches",
        verbose_name=_("Block"),
    )
    coach = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="meso_proposal_batches",
        verbose_name=_("Coach"),
    )
    instruction = models.TextField(_("Instruction"))
    summary = models.TextField(_("Agent summary"), blank=True)
    # The Claude model id the batch was produced with (eval/debugging).
    model = models.CharField(_("Model"), max_length=64, blank=True)
    status = models.CharField(
        _("Status"), max_length=16, choices=Status, default=Status.PENDING
    )
    # Why a background run failed — surfaced to the coach via the status poll.
    error = models.TextField(_("Error"), blank=True)
    created_at = models.DateTimeField(_("Time created"), auto_now_add=True)

    # -- agent-usage tracking (per-run cost attribution; v1) -------------
    # Token usage captured from the Claude call (``agent.client.RunUsage``). Zero
    # for a run that made no API call (a scripted/test client) or one that failed
    # before the SDK returned. Cache writes ≈ 1.25× input, cache reads ≈ 0.1×.
    input_tokens = models.PositiveIntegerField(_("Input tokens"), default=0)
    output_tokens = models.PositiveIntegerField(_("Output tokens"), default=0)
    cache_creation_input_tokens = models.PositiveIntegerField(
        _("Cache-write input tokens"), default=0
    )
    cache_read_input_tokens = models.PositiveIntegerField(
        _("Cache-read input tokens"), default=0
    )
    # Completed Claude calls in this run — 0 until one returns (a scripted/failed
    # run never overcounts), 1 today on success; >1 once multi-turn lands.
    api_calls = models.PositiveIntegerField(_("API calls"), default=0)
    # Anthropic ``_request_id`` (tracing / support escalation) + the stop reason
    # (``max_tokens`` truncation, ``refusal``, …) for diagnostics.
    request_id = models.CharField(_("Anthropic request id"), max_length=128, blank=True)
    stop_reason = models.CharField(_("Stop reason"), max_length=32, blank=True)
    # Wall-clock latency of the Claude call (null until measured / on early failure).
    duration_ms = models.PositiveIntegerField(_("Duration (ms)"), null=True, blank=True)
    # tokens × per-model rate, computed at write time so a later price change can't
    # rewrite history. An internal *estimate* — the Anthropic invoice is the truth.
    # Null when the model isn't in the rate table (don't guess; the report flags it).
    estimated_cost_usd = models.DecimalField(
        _("Estimated cost (USD)"),
        max_digits=10,
        decimal_places=6,
        null=True,
        blank=True,
    )
    # Slicing dimensions snapshotted at run time (lossy to reconstruct later).
    trigger = models.CharField(
        _("Trigger"), max_length=16, choices=Trigger.choices, default=Trigger.MANUAL
    )
    # The coach's billing tier when the run fired (free/trialing/active/comped/…) —
    # the COGS-vs-CAC split for the usage report. Blank for legacy rows.
    billing_status = models.CharField(
        _("Billing status at run time"), max_length=16, blank=True
    )

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Agent proposal batch"
        verbose_name_plural = "Agent proposal batches"

    def __str__(self):
        return f"Proposal for {self.plan.title} ({self.changes.count()} changes)"


class ProposedChange(models.Model):
    """A single program edit the agent proposes, awaiting coach approval.

    The structured targets (``session``/``prescription``) are validated to belong
    to the batch's plan before persistence (``agent.validation``). The display
    fields mirror the prototype's review badges; ``payload`` is reserved for the
    apply step (Phase 2).
    """

    class Kind(models.TextChoices):
        SWAP = "swap", _("Swap")
        PROGRESS = "progress", _("Progress")
        VOLUME = "volume", _("Volume")
        DELOAD = "deload", _("Deload")
        # Introduce a NEW exercise row into a session (no row to edit) — the verb
        # that lets the agent draft a program onto a bare scaffold.
        ADD = "add", _("Add")

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        APPROVED = "approved", _("Approved")
        REJECTED = "rejected", _("Rejected")

    batch = models.ForeignKey(
        AgentProposalBatch,
        on_delete=models.CASCADE,
        related_name="changes",
        verbose_name=_("Batch"),
    )
    kind = models.CharField(_("Kind"), max_length=16, choices=Kind)
    session = models.ForeignKey(
        Session,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="proposed_changes",
        verbose_name=_("Session"),
    )
    prescription = models.ForeignKey(
        Prescription,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="proposed_changes",
        verbose_name=_("Prescription"),
    )
    day_label = models.CharField(_("Day label"), max_length=128, blank=True)
    title = models.CharField(_("Title"), max_length=255)
    before = models.CharField(_("Before"), max_length=255, blank=True)
    after = models.CharField(_("After"), max_length=255, blank=True)
    rationale = models.TextField(_("Rationale"), blank=True)
    honors = models.CharField(_("Honors"), max_length=255, blank=True)
    # The exercise a swap introduces — what the contraindication backstop checks.
    introduces_exercise = models.CharField(
        _("Introduces exercise"), max_length=255, blank=True
    )
    # Reserved for the apply step (Phase 2): the structured edit to perform.
    payload = models.JSONField(_("Payload"), default=dict, blank=True)
    status = models.CharField(
        _("Status"), max_length=16, choices=Status, default=Status.PENDING
    )
    order = models.PositiveIntegerField(_("Order"), default=0)
    created_at = models.DateTimeField(_("Time created"), auto_now_add=True)

    class Meta:
        ordering = ["order", "created_at"]
        verbose_name = "Proposed change"
        verbose_name_plural = "Proposed changes"

    def __str__(self):
        return self.title


def _line_shows(line, logged_set):
    """Does ``line``'s current text render exactly this performance?"""
    return parsing.performed_text_shows(
        line.text, reps=logged_set.reps, load=logged_set.load, rpe=logged_set.rpe
    )


def line_shows_a_set(line, rows):
    """Is ``line``'s current text showing any of ``rows``?

    A sub-line renders one line of text, so it stands in for one performance;
    the question is whether some row anchored to it (``source_line``) still
    matches that text. Two rows CAN sit behind one line (#578 C2's orphan
    twin: a NULL-prescription row beside its replacement, both with the same
    ``source_line`` and values), which is why this asks "does any row show"
    rather than "which row": no caller needs a winner, so there is no
    tie-break to keep.
    """
    return any(row.source_line_id == line.pk and _line_shows(line, row) for row in rows)


def parsed_set_is_hidden(logged_set):
    """Is this set already on screen as its own sub-line's text (5a §6)?

    Hidden means "already shown by its own line", so ``athlete_session`` leaves
    it out of an exercise's read-only ``logged_readonly`` history.

    **Define the rule ONCE.** Visibility and any delete scoped by it have to
    agree exactly, and every time they were expressed separately they drifted: keying on
    ``source_line`` alone hid a set whose text the coach had replaced (invisible
    yet still counting); scoping a delete to ``source_line__isnull=True`` wiped
    rows a coach rewrite had made visible, and then let the client repost one
    and DUPLICATE it; and keying on ``athlete_authored`` double-displayed
    whenever a rewrite kept the same text or an undo restored it.
    ``_sub_lines`` renders every sub-line regardless of who owns it, so
    ownership was never the question — only whether the text still shows this
    performance.

    Not a queryset ``Q``: the test re-parses text, which SQL cannot express.
    Callers filter in Python so every surface shares this one predicate.
    """
    line = logged_set.source_line
    if line is None:
        return False
    # No sibling tie-break needed, because ``_upsert_parsed_set`` declines to
    # mint a same-valued twin ON ONE LINE, so two LIVE parsed rows can never
    # both match this text. One exception, and since #578 C1 it is NOT inert:
    # the upsert's reuse lookups are scoped by ``prescription``, so a row whose
    # ``prescription`` already went NULL is passed over and a fresh row minted
    # beside it. Both rows carry this ``source_line`` and are hidden by the
    # same text — this predicate never filtered on ``prescription`` — but
    # before C1 the NULL row was ALSO invisible to every derivation (each
    # filtered ``prescription__isnull=False``), so the pair was an inert twin:
    # one row shown, one row silently uncounted. C1 gave the NULL row its own
    # ``exercise_slot``, so both rows now COUNT — the artifact is a
    # double-count, not an inert twin, deferred to C2 (see ``views.py``'s
    # matching comment in ``_upsert_parsed_set`` and ``presenters.py``).
    return _line_shows(line, logged_set)


def hidden_parsed_set_pks(rows):
    """Which of ``rows`` a sub-line's own text is currently showing.

    The set-wise form of ``parsed_set_is_hidden``: each row is judged by its
    own line, nothing is grouped or ranked. Callers that hold a whole log's
    sets (``presenters.athlete_session``'s ``logged_readonly``; the typed
    path's backing-set reads) use this.
    """
    return {row.pk for row in rows if parsed_set_is_hidden(row)}


def sub_line_warn_reason(
    cell, *, loggable=True, backing_sets=None, elsewhere_sets=None
):
    """WHY this athlete sub-line should be tinted (5a §8), or ``None``.

    Four reasons, and every surface has to give the same answer or the tint
    flickers — the cell-write response clearing it only for a reload to put it
    back:

    1. ``"unresolved"`` — the text is shaped like a set attempt but won't
       resolve (``225 x``);
    2. ``"skipped"``/``"too-long"`` — it resolves but can't be stored, because
       ``loggable`` is False (the row isn't accepting sets at all) or a value
       is longer than the column;
    3. ``"unlogged"`` — it resolves and SHOULD have a row, but none exists
       anywhere. Asking after the row covers every cause at once (skipped when
       typed and later unskipped, a coach line that was never parsed, a
       database error the tolerance guard swallowed) where checking any single
       cause covers only that one;
    4. ``"elsewhere"`` (#572) — it resolves, no row backs it on THIS day, but
       one of ``elsewhere_sets`` does: the performance is already logged, on
       the day this exercise was moved away from. The tint is the same; the
       reason is not, and the CLIENT has to tell them apart.
       ``_lineNeedsSending`` re-posts a warned line whose text hasn't changed
       — that is how set-shaped text typed while the row was skipped gets its
       set once the coach un-skips — but doing it for this reason posts a line
       whose performance already exists, and ``_upsert_parsed_set`` mints a
       SECOND ``LoggedSet`` for it on the new day while the old day's row
       stays. So merely focusing and leaving a line tinted by a coach's
       cross-day drag duplicated the set. ``elsewhere_sets`` is the athlete's
       rows for this cell on any OTHER session; callers that don't pass it get
       ``"unlogged"``, which is the reason that keeps today's repost — the
       safe default, since a repost that mints a missing row is the behavior
       this rule exists for.

    ``backing_sets`` lets a caller pass rows it already has in memory; without
    it the rows are looked up. Reuses ``_line_shows`` via ``line_shows_a_set``,
    so "backed by its own line" means one thing across the slice: the line is
    backed when its text is showing a row anchored to it (``source_line``) —
    otherwise a line a coach undo restored was tinted "not logged as a set"
    while the set it was showing sat right there.

    **The fallback query (no ``backing_sets``) is a safety net, not the real
    answer.** A ``Prescription`` cell alone names an exercise × week × line —
    not a ``SessionLog``, and not even an athlete — so there is no way to scope
    it to "the one log this actually means". Both real callers
    (``athlete_session``, ``_cell_warn_reason_or_blank``) always pass ``backing_sets``
    from the one log they each already read; this branch exists only so a
    future caller that forgets to isn't unboundedly wrong. #568: it used to
    have NO scope at all (just ``LoggedSet.objects.filter(source_line=cell)``),
    so it could match a row on *any* ``SessionLog`` in the database — another athlete's, a
    legacy older log for the same (session, athlete) (impossible since #699),
    or, for legacy data: a slot moved by the retired ``prescription_move`` endpoint, the day it moved FROM. Scoped now to
    the cell's own day — the ``Session`` where ``week=cell.week`` and
    ``session_slot=cell.exercise_slot.session_slot`` — via
    ``session_log__session__week``/``session_log__session__session_slot_id``,
    which at least confines a wrong answer to one plan's one day instead of
    the whole database. It still can't narrow to one athlete's log, so a
    caller that never passes ``backing_sets`` (none exists today) would still
    read across every athlete training this same day.

    Deliberate consequence of the day-scoping (#568): after a move, a line
    whose set was logged on the OLD day now reads as unlogged/tinted on the
    new one — true for every parsed row. The cell travels with the ``ExerciseSlot``; the
    ``LoggedSet`` stays on the old day's log. That is the call this fix takes,
    not an oversight: a set is either backed by THIS day's log or it isn't,
    and "isn't" is what actually happened.
    """
    reason = parsing.cell_warn_reason(cell.text, loggable=loggable)
    if reason is not None:
        return reason
    if not parsing.performed_is_set(cell.text):
        return None
    rows = (
        backing_sets
        if backing_sets is not None
        else LoggedSet.objects.filter(
            source_line=cell,
            session_log__session__week=cell.week,
            session_log__session__session_slot_id=cell.exercise_slot.session_slot_id,
        )
    )
    if line_shows_a_set(cell, rows):
        return None
    # The same question, asked of the rows this cell left behind on another
    # day. Not a bare "does any row exist": the line has to still be SHOWING
    # that performance for a re-post to be a duplicate of it, which is exactly
    # what ``line_shows_a_set`` tests.
    if elsewhere_sets and line_shows_a_set(cell, elsewhere_sets):
        return "elsewhere"
    return "unlogged"


def newest_session_logs(session, athlete, *, status=None):
    """Every ``SessionLog`` for one ``(session, athlete)`` pair, newest first.

    Answers "which log is THE current one for this athlete's attempt at this
    session". Six call sites spelled this ordering out by hand (#567/#568); a
    seventh, ``presenters.session_results``, asked the same question and
    answered it differently (``-date, -created_at``, no tie-break at all), so
    the coach's results screen and the athlete's own page could read different
    logs for one session (#579). One selector, so the ORDERING cannot drift
    again.

    Since #699 the database guarantees one log per ``(session, athlete)``;
    the newest-log ordering remains as a guard for legacy data.

    That is all this promises, and the limit is deliberate: sharing the
    ordering is not the same as always landing on the same row.
    ``session_results`` passes ``status=DONE`` and ``athlete_session`` passes
    no status at all, so a pair holding a DONE log and a NEWER pending one
    still, correctly, gives the coach the DONE one and the athlete the pending
    one. A pending draft is not feedback yet; that difference is a filter, not
    an ordering, and it is the reads' own business.

    Ordered by ``-created_at``, not ``-date``. ``SessionLog.date`` is
    athlete-supplied — ``views.athlete_log_session`` accepts an explicit date
    from the payload and only stamps today when none is given — so a log
    written LATER can carry an EARLIER workout date. Ordering by ``-date``
    first (as ``presenters.session_results`` used to) lets that older-dated,
    newer log lose to a truly older one; ``-created_at`` always answers "which
    write actually happened last", which is the question every one of these
    reads is asking. ``-pk`` breaks a tie on a shared ``created_at`` (#568) —
    exactly what the (now closed, #699) split-log race produced, two rows
    created in the same transaction-committed instant — so a caller can't have
    the database hand back either row nondeterministically from one call to
    the next.

    Returns the ordered queryset, not a single row, so a caller can still
    layer its own ``select_related``/``prefetch_related``/``values`` before
    slicing (``.first()``, or ``.values("pk")[:1]`` inside a ``Subquery``).
    ``session`` and ``athlete`` take whatever ``filter(session=...)``/
    ``filter(athlete=...)`` already accepts — a model instance, a raw pk, or
    an ``OuterRef`` — because ``settle.settleable_logs`` correlates this
    against an outer query with ``OuterRef`` while every other caller passes
    ids or instances.

    ``status`` is an optional extra filter (``presenters.session_results``
    wants DONE only — a pending draft isn't feedback yet); left ``None``, no
    status filter is applied.

    Shared by: ``presenters.athlete_session``, ``presenters.session_results``,
    ``views.athlete_log_session``, ``views._upsert_parsed_set``,
    ``views._cell_warn_reason_or_blank``, ``settle.settleable_logs``,
    ``settle.settle_log``.

    Deliberately NOT shared by ``presenters._profile_results`` or
    ``views._coach_latest_logged_session``. Those answer a different question
    — the athlete's newest DONE log ACROSS many sessions — not one pair's
    rows, so there is no single-pair tie for ``-pk`` to break, and ``-date`` is
    the right primary key for THAT question. ``serializers.serialize_recent_logs``
    and ``adherence.*`` list many logs by ``-date``/``-created_at`` but use
    ``SessionLog.objects.newest_per_pair()`` (the same rule, as a filter) so a
    pair's older log is never listed or counted beside its newest (#575).
    """
    logs = SessionLog.objects.filter(session=session, athlete=athlete)
    if status is not None:
        logs = logs.filter(status=status)
    return logs.order_by(*NEWEST_LOG_ORDER)


def newest_session_log_ids(session_ids, athlete):
    """``{session_id: newest log pk}`` for one athlete, in one query.

    The batched form of ``newest_session_logs(session, athlete)`` (first row
    wins): it MUST keep the same ``-created_at, -pk`` ordering, so a grid that
    asks "which log is current" for many sessions at once lands on the same
    row the athlete's own page does. A session with no log is absent.
    """
    if athlete is None or not session_ids:
        return {}
    newest = {}
    rows = (
        SessionLog.objects.filter(session_id__in=list(session_ids), athlete=athlete)
        .order_by(*NEWEST_LOG_ORDER)
        .values_list("session_id", "pk")
    )
    for session_id, pk in rows:
        newest.setdefault(session_id, pk)
    return newest


# A generous ceiling on a set's number — no real session has this many sets.
# #570: lives HERE, not in views.py, because three places must agree on one
# number and ``presenters.py`` cannot import from ``views.py`` (views already
# imports presenters — a cycle). ``views._upsert_parsed_set``'s collision
# renumbering (``views._first_free_set_number``) is bounded by it, so a typed
# set never climbs past it. (The structured logger's ``_clean_logged_sets`` and
# ``presenters._set_rows`` also used it; both were removed with that logger,
# #578 stage 4.) ``views.py`` re-exports this under its old name (``from .models import
# MAX_LOGGED_SET_NUMBER``) so existing callers and tests that spell it
# ``views.MAX_LOGGED_SET_NUMBER`` keep working.
MAX_LOGGED_SET_NUMBER = 50


class LoggedSetQuerySet(models.QuerySet):
    def on_newest_log(self):
        """Only the sets on the newest ``SessionLog`` of their ``(session, athlete)`` pair."""
        return self.filter(
            session_log_id=_newest_log_pk_subquery(
                models.OuterRef("session_log__session_id"),
                models.OuterRef("session_log__athlete_id"),
            )
        )

    def performance_history(self, athlete):
        """THE definition of "the athlete's logged sets" for anything that counts them.

        1RM, PRs, the last-logged labels, the agent's recent logs and the
        #572 ``elsewhere`` warn reason all read this, so they cannot disagree
        about what the athlete has done (#575, #578 stage 3). The rule:

        - A set on a session/week/exercise slot the coach later soft-deleted
          STILL counts (no ``deleted_at`` filter, on purpose).
        - A set on a log that is not the newest for its ``(session, athlete)``
          pair never counts (``NEWEST_LOG_ORDER``).

        The newest log is chosen over ALL the pair's logs whatever their
        status. Status, unit and plan scoping are the caller's filters, applied
        on top, so a DONE-only read of a pair whose newest log is PENDING sees
        nothing for that pair.
        """
        return self.filter(session_log__athlete=athlete).on_newest_log()

    def anchored(self):
        """The rows whose ``anchor_slot`` resolves, with both hops fetched."""
        return self.filter(
            models.Q(exercise_slot__isnull=False) | models.Q(prescription__isnull=False)
        ).select_related("exercise_slot", "prescription__exercise_slot")


class LoggedSet(models.Model):
    """A single set the athlete logged against a prescription."""

    session_log = models.ForeignKey(
        SessionLog,
        on_delete=models.CASCADE,
        related_name="sets",
        verbose_name=_("Session log"),
    )
    # #578 C1: the durable identity a logged set is anchored to. Unlike
    # ``prescription`` (below), app code only ever *soft*-deletes an
    # ``ExerciseSlot`` (``deleted_at``): the designer's own delete/undo paths
    # never hard-delete it, so this FK doesn't go stale the way
    # ``prescription`` can (#577, #581).
    #
    # RESTRICT (#700): logs outlive structure. A hard delete of this slot, or
    # of anything it hangs from (its day, block, plan, coach link or coach
    # account), raises ``RestrictedError`` while an athlete's set still points
    # here, instead of deleting the set with it. ``SessionLog.session`` is
    # RESTRICT for the same reason, which also covers a legacy moved slot
    # (the retired ``prescription_move``) whose sets sit on another day's log.
    # RESTRICT, not PROTECT: Django lets a restricted row go when the same
    # delete also reaches it through a CASCADE path, so deleting the athlete's
    # OWN account still takes their sets (``SessionLog.athlete`` →
    # ``session_log``, both CASCADE). ``clear_demo`` and the sandbox reap rely
    # on that: their logs belong to users the same delete removes. See
    # ``docs/meso/decisions.md``, "Logs outlive structure (#700)".
    #
    # Admin: a model's own delete page lists the restricted rows and refuses
    # (Django's "protected related objects" page). An inline delete calls
    # ``obj.delete()`` straight from ``BaseModelFormSet.save_existing_objects()``
    # with no confirmation page, so a refusal there would be an unhandled
    # ``RestrictedError`` (a 500): every structure inline a log hangs below is
    # ``can_delete = False`` (``admin.py``).
    #
    # One more edge, worth stating rather than discovering by incident: after
    # a code ROLLBACK with migration 0050 still applied, old code's delete
    # collector doesn't know about this FK at all. An admin hard-delete of an
    # ``ExerciseSlot`` with surviving ``LoggedSet`` rows then fails LOUDLY at
    # COMMIT on this deferred constraint, rather than silently corrupting
    # anything. (A rollback past #700 alone is quieter: ``on_delete`` is
    # Python-side, migration 0067 emits no SQL, and old code simply cascades
    # again.)
    #
    # ``null=True`` is transitional, not permanent: it lets the column be added
    # without a table rewrite and lets the backfill migration (0051) *report*
    # rows it can't fill rather than guess. See ``anchor_slot`` below for the
    # matching transitional read-side fallback.
    exercise_slot = models.ForeignKey(
        ExerciseSlot,
        on_delete=models.RESTRICT,
        null=True,
        blank=True,
        related_name="logged_sets",
        verbose_name=_("Exercise slot"),
    )
    # The line-0 cell this set was logged against. Kept — and still written on
    # every create alongside ``exercise_slot`` — so a code rollback mid-deploy
    # leaves the old ``prescription``-reading derivations working; C2 narrows
    # the typed line's key and a later PR drops this pointer once the anchor
    # above is the only reader. SET_NULL survives a hard delete (#577, #581),
    # which is exactly the failure mode ``exercise_slot`` closes.
    prescription = models.ForeignKey(
        Prescription,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="logged_sets",
        verbose_name=_("Prescription"),
    )
    set_number = models.PositiveIntegerField(_("Set number"), default=1)
    reps = models.CharField(_("Reps"), max_length=32, blank=True)
    load = models.CharField(_("Load"), max_length=32, blank=True)
    unit = models.CharField(
        _("Unit"), max_length=2, choices=Unit, default=Unit.KILOGRAMS
    )
    # #708: the lift this set was performed as, stamped at write time like
    # ``unit`` (#600) — the anchor slot's catalog FK and the name the coach saw
    # on the row at that moment. History reads group by it (``lift`` below,
    # ``lift_identity.py``), so an agent swap or a coach rename of the shared
    # slot changes the plan from then on and leaves what was performed alone.
    # ``exercise_name`` NULL means UNSTAMPED: a row old code wrote during a
    # rolling deploy (it doesn't know these columns). ``lift`` falls back to
    # the anchor slot's live identity for it — exactly the pre-#708 reading —
    # and that fallback is permanent, not transitional. One loud edge, as with
    # ``exercise_slot`` after 0050: old code serving against this schema (the
    # deploy window, or a rollback) doesn't know this FK, so an admin delete of
    # a catalog ``Exercise`` some stamp points at fails at COMMIT on the
    # deferred constraint instead of nulling it.
    exercise = models.ForeignKey(
        "exercises.Exercise",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="meso_logged_sets",
        verbose_name=_("Catalog exercise (as logged)"),
    )
    exercise_name = models.CharField(
        _("Exercise name (as logged)"), max_length=255, null=True, blank=True
    )
    rpe = models.CharField(_("RPE"), max_length=32, blank=True)
    # Parse-at-commit (5a, docs/meso/parse-at-commit-plan.md §4). Points at the
    # athlete-authored sub-line cell (line >= 1) whose freeform text
    # ``parse_performed`` classified into this set. NULL = a structured-logger
    # origin (legacy history: the Set-row logger that wrote these was retired
    # in #578 stage 4, so only existing rows remain). Triple duty:
    # discriminator (the retired logger's delete scoped around parsed rows),
    # de-dup link (presenters suppress one display channel), and idempotency key
    # (``(session_log, source_line)`` — a re-blur deletes-then-recreates rather
    # than appending). SET_NULL on a hard-deleted sub-line intentionally
    # orphans the set as structured-origin-like (it survives, ``prescription``
    # still points at line-0).
    source_line = models.ForeignKey(
        Prescription,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="parsed_sets",
        verbose_name=_("Source line"),
    )
    # #719: True when this row was derived from a line the COACH entered (a
    # coach set line, #709). A coach path (a grid write, an undo/redo, an
    # un-skip) may delete only such rows, never one the athlete entered — and
    # the line alone can't tell them apart: a pre-#709 reclaim's survivor, or a
    # row whose line the athlete's stale page blanked while the row was
    # skipped, sits on a line the coach now shows with the same text.
    entered_by_coach = models.BooleanField(
        _("Entered by coach"), default=False, db_default=False
    )
    objects = LoggedSetQuerySet.as_manager()

    class Meta:
        ordering = ["set_number"]
        verbose_name = "Logged set"
        verbose_name_plural = "Logged sets"

    def __str__(self):
        return f"Set {self.set_number}"

    def save(self, *args, **kwargs):
        """Keep ``exercise_slot`` mirroring ``prescription.exercise_slot``.

        The invariant is: while there IS a ``prescription``, ``exercise_slot``
        mirrors ``prescription.exercise_slot`` — not merely "fill it once if
        it's blank" — and it outlives ``prescription`` once that FK goes NULL
        (a hard delete, #577/#581). A fill-when-blank guard converges once and
        then silently diverges the moment ``prescription`` is RE-POINTED at a
        different slot on an already-anchored row — e.g. a staffer opens
        ``LoggedSetInline``, retypes the row's ``prescription`` raw-id from one
        slot to another, and Saves: the old guard was False (the anchor was
        already set) and the row would commit with two pointers permanently
        disagreeing. Re-deriving whenever ``prescription`` is live is what
        makes that re-point correctly re-file the set, rather than requiring
        ``prescription`` to be treated as frozen once set.

        #578 C1's own lesson generally: per-call-site discipline about setting
        ``exercise_slot`` alongside ``prescription`` does not converge — three
        defects in one recent PR on these same files were traced to exactly
        that kind of stale, site-local assumption. A ``LoggedSet`` that knows
        its ``prescription`` also knows its slot (``prescription.exercise_slot``
        is non-nullable), so that derivation belongs here, as a model
        invariant, not repeated at every ``.save()`` call site.

        Resolved with a plain ``.filter(pk=...).values_list(...).first()``
        query rather than by dereferencing ``self.prescription`` — this fires
        on every ordinary save of a row whose ``prescription`` may have been
        hard-deleted concurrently (#577/#581), and ``self.prescription`` would
        raise ``Prescription.DoesNotExist`` out of ``save()`` in exactly that
        case, where the old fill-when-blank guard was inert. With ``.first()``
        a vanished prescription simply leaves the anchor alone. The write (and
        the addition to ``update_fields``) only happens when the resolved
        value actually differs from what the instance already holds, so an
        ordinary save of an already-correctly-anchored row stays a no-op query
        plus no write, not an extra UPDATE.

        This does NOT cover ``bulk_create`` — Django never calls ``save()``
        per row for a bulk insert, so the three ``bulk_create`` sites
        (``demo.py``'s sample-log seeder and ``seed_meso_demo.py``'s two
        sample-log seeders) still set ``exercise_slot_id`` themselves. It DOES cover
        every ordinary ``.save()`` of an existing row, so the one extra
        lightweight query this adds there is an acceptable price for the
        invariant holding everywhere, not just at creation. It also does NOT
        cover ``save(raw=True)`` — the path ``DeserializedObject.save()`` uses
        for ``loaddata`` — which calls ``Model.save_base(..., raw=True)``
        directly and never reaches this override at all. Latent only: the repo
        has no ``fixtures/`` directory and no ``loaddata`` call anywhere.

        ``update_fields=[]`` (an explicit, non-``None`` EMPTY iterable) is
        Django's own signal to skip the write entirely — ``Model.save()``
        returns before touching the database when ``update_fields is not None
        and not update_fields``. The mutation of ``self.exercise_slot_id``
        below is guarded the same way, not just the "add it to update_fields"
        step further down: without that guard, ``row.save(update_fields=[])``
        would re-anchor the IN-MEMORY instance while ``super().save()`` writes
        nothing, leaving the Python object and the database permanently
        disagreeing about a save that was supposed to be a no-op.

        The derivation query also honors the caller's own ``using`` (or, absent
        one, ``router.db_for_write``) rather than always reading ``default`` —
        matching what ``super().save(**kwargs)`` already does with the same
        kwarg. Unreachable today (one ``default`` alias, no database routers),
        but a caller doing ``LoggedSet.objects.using(alias).create(...)``
        writes through ``alias``; a hardcoded ``default`` read here would
        silently derive the anchor from a different database than the one
        being written to.

        #708: the lift stamp (``exercise`` / ``exercise_name``) is written
        whenever a save finds the row unstamped and its anchor resolves (an
        insert, or an old-code row this code saves later), and again only when
        this save RE-POINTED the row to a different ``exercise_slot`` (that
        re-files the set to another row, so to that row's lift). A re-point is
        judged against the anchor the row was LOADED with (``from_db``), not
        the in-memory value at the top of this method, so a caller that
        assigns ``exercise_slot`` itself is caught too; a row loaded with no
        ``exercise_slot`` re-points when its ``prescription`` changes to
        another slot's cell. An ordinary re-save never re-stamps — the stamp is
        write-once, which is the point. ``bulk_create`` sites stamp
        themselves, as they do ``exercise_slot_id``.
        """
        update_fields = kwargs.get("update_fields")
        original_slot_id = self.exercise_slot_id
        loaded_slot_id, loaded_prescription_id = getattr(
            self, "_loaded_anchor", (original_slot_id, self.prescription_id)
        )
        db_alias = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        if self.prescription_id is not None and (
            update_fields is None or update_fields
        ):
            resolved_slot_id = (
                Prescription.objects.using(db_alias)
                .filter(pk=self.prescription_id)
                .values_list("exercise_slot_id", flat=True)
                .first()
            )
            if (
                resolved_slot_id is not None
                and resolved_slot_id != self.exercise_slot_id
            ):
                self.exercise_slot_id = resolved_slot_id
                if update_fields:
                    kwargs["update_fields"] = set(update_fields) | {"exercise_slot"}
        # Whether this save writes the anchor at all: a partial save that
        # leaves both pointers out can't re-point the stored row, whatever the
        # instance holds in memory.
        writing = kwargs.get("update_fields")
        anchor_written = writing is None or bool(
            set(writing)
            & {"exercise_slot", "exercise_slot_id", "prescription", "prescription_id"}
        )
        if update_fields is None or update_fields:
            repointed = (
                anchor_written
                and not self._state.adding
                and self.exercise_slot_id is not None
                and self.exercise_slot_id != loaded_slot_id
                and (
                    loaded_slot_id is not None
                    or self.prescription_id != loaded_prescription_id
                )
            )
            wants_stamp = repointed or (
                self.exercise_name is None
                and (anchor_written or self.exercise_slot_id == loaded_slot_id)
            )
            if wants_stamp and self.exercise_slot_id is not None:
                stamp = (
                    ExerciseSlot.objects.using(db_alias)
                    .filter(pk=self.exercise_slot_id)
                    .values_list("exercise_id", "name")
                    .first()
                )
                if stamp is not None:
                    self.exercise_id, self.exercise_name = stamp
                    if kwargs.get("update_fields"):
                        # A re-point writes the anchor with the stamp, so the
                        # row never stores one slot's lift on another slot.
                        kwargs["update_fields"] = set(kwargs["update_fields"]) | {
                            "exercise",
                            "exercise_name",
                            *(("exercise_slot",) if repointed else ()),
                        }
        super().save(*args, **kwargs)
        if anchor_written:
            self._loaded_anchor = (self.exercise_slot_id, self.prescription_id)

    @classmethod
    def from_db(cls, db, field_names, values):
        """Remember the anchor the row was loaded with (#708, see ``save``)."""
        instance = super().from_db(db, field_names, values)
        if "exercise_slot_id" in instance.__dict__ and "prescription_id" in (
            instance.__dict__
        ):
            instance._loaded_anchor = (
                instance.exercise_slot_id,
                instance.prescription_id,
            )
        return instance

    def refresh_from_db(self, *args, **kwargs):
        """Reload, and re-baseline the anchor ``save`` compares a re-point to."""
        super().refresh_from_db(*args, **kwargs)
        self._loaded_anchor = (self.exercise_slot_id, self.prescription_id)

    @property
    def anchor_slot_id(self):
        """The durable identity this set counts toward, or ``None``.

        Resolves ``exercise_slot_id`` first. The fallback to
        ``prescription.exercise_slot_id`` is TRANSITIONAL, not a permanent
        dual-read: a deploy runs ``migrate`` (which backfills ``exercise_slot``
        on every row with a live ``prescription``) and only *then* does a
        rolling restart, so old containers keep serving requests for a window
        that spans the whole migrate-plus-restart. A ``LoggedSet`` a stale
        container inserts during that window has ``exercise_slot = NULL`` —
        without this fallback it would permanently stop counting toward 1RM
        and PRs, which is exactly the bug class (#577, #581) this field
        exists to close. The follow-up PR re-runs the backfill and deletes
        this fallback along with the ``prescription`` field itself.
        """
        if self.exercise_slot_id is not None:
            return self.exercise_slot_id
        if self.prescription_id is not None:
            return self.prescription.exercise_slot_id
        return None

    @property
    def anchor_slot(self):
        """The ``ExerciseSlot`` this set counts toward, or ``None``.

        Same resolution order — and the same TRANSITIONAL fallback — as
        ``anchor_slot_id``; see that property's docstring for why the
        fallback exists and when it goes away.
        """
        if self.exercise_slot_id is not None:
            return self.exercise_slot
        if self.prescription_id is not None:
            return self.prescription.exercise_slot
        return None

    @property
    def lift(self):
        """The lift this set was performed as (#708), or ``None``.

        The write-time stamp when there is one; otherwise (an unstamped row old
        code wrote mid-deploy) the anchor slot's live identity, which is what
        every read did before #708. ``None`` only when neither resolves.
        """
        if self.exercise_name is not None:
            return Lift(self.exercise_id, self.exercise_name)
        slot = self.anchor_slot
        if slot is None:
            return None
        return Lift(slot.exercise_id, slot.name)


# ---------------------------------------------------------------------------
# Web push subscriptions (athlete PWA — Phase 4b, decision S3/S7)
#
# A browser ``PushSubscription`` an athlete registered so the server can push
# delivery notifications. The ``endpoint`` is the push service's per-device URL
# (unique); ``p256dh``/``auth`` are the client keys the payload is encrypted to.
# An athlete may have several (one per device/browser). Dead endpoints (the push
# service answers 404/410) are pruned on send.
# ---------------------------------------------------------------------------


class PushSubscription(models.Model):
    """A device's web-push subscription owned by an athlete."""

    athlete = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="meso_push_subscriptions",
        verbose_name=_("Athlete"),
    )
    endpoint = models.CharField(_("Endpoint"), max_length=512, unique=True)
    p256dh = models.CharField(_("P256DH key"), max_length=255)
    auth = models.CharField(_("Auth secret"), max_length=255)
    created_at = models.DateTimeField(_("Time created"), auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Push subscription"
        verbose_name_plural = "Push subscriptions"

    def __str__(self):
        return f"{self.athlete.display_name()} · {self.endpoint[:32]}…"

    def as_subscription_info(self):
        """The ``subscription_info`` dict pywebpush expects."""
        return {
            "endpoint": self.endpoint,
            "keys": {"p256dh": self.p256dh, "auth": self.auth},
        }


# ---------------------------------------------------------------------------
# Persisted estimated 1RM (units & RPE/%1RM slice, S2 — the deferred follow-up)
#
# A %1RM target ("75%") is an *intensity*, not a weight; turning it into a bar
# load needs the athlete's 1RM. Phase 2b let the athlete enter that estimate, but
# it lived only in the browser's localStorage — per-device, invisible to the
# coach. ``AthleteOneRm`` promotes it to a real row, **auto-derived from the
# athlete's logged history** (the best Epley estimate per lift), so it survives a
# device change, powers the logger's suggested load on any device, and is visible
# to the coach in the designer when they prescribe a %1RM. See
# ``one_rm.py`` (derive/refresh/read) and ``docs/archive/meso/one-rm-plan.md``.
# ---------------------------------------------------------------------------


class AthleteOneRm(models.Model):
    """An athlete's estimated one-rep max for a lift, derived from their logs.

    Keyed by lift *identity*, the hybrid B4 rule mirroring
    ``serializers._exercise_key``: a catalog-linked lift by its ``Exercise`` FK, a
    free-text lift by its normalized name. The denormalized ``key`` carries that
    identity (``"id:<pk>"`` / ``"name:<lower>"``) so a single ``unique(athlete,
    key)`` constraint holds whether or not the lift is catalog-backed. ``value``
    is the estimate in ``unit`` (the unit the logged work was recorded in); a
    %1RM target scaled against it is plate-rounded client-side.

    ``source`` records whether the estimate is **auto-derived from the athlete's
    logs** (the default) or **manually entered** by the athlete (Phase 2). A
    manual value is the athlete's own number: ``refresh_one_rms`` never clobbers
    it (logs only ever raised the derived estimate), and it survives a device
    change and is visible to the coach — the gap the per-device localStorage
    override left open. Clearing a manual value reverts the lift to its
    log-derived estimate. See ``one_rm.py`` and ``docs/archive/meso/one-rm-plan.md``.
    """

    class Source(models.TextChoices):
        LOGGED = "logged", _("Auto-derived from logs")
        MANUAL = "manual", _("Athlete-entered")

    athlete = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="meso_one_rms",
        verbose_name=_("Athlete"),
    )
    # Catalog link when the lift is catalog-backed (B4 hybrid); the same lift's
    # ``key`` then matches by FK across prescriptions. Free-text lifts match by
    # name and leave this null.
    exercise = models.ForeignKey(
        "exercises.Exercise",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="meso_one_rms",
        verbose_name=_("Catalog exercise"),
    )
    name = models.CharField(_("Lift name"), max_length=255)
    key = models.CharField(_("Lift key"), max_length=300, editable=False)
    value = models.DecimalField(_("Estimated 1RM"), max_digits=7, decimal_places=2)
    unit = models.CharField(
        _("Unit"), max_length=2, choices=Unit, default=Unit.KILOGRAMS
    )
    source = models.CharField(
        _("Source"), max_length=10, choices=Source, default=Source.LOGGED
    )
    created_at = models.DateTimeField(_("Time created"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Time last modified"), auto_now=True)

    class Meta:
        ordering = ["athlete_id", "name"]
        verbose_name = "Athlete 1RM"
        verbose_name_plural = "Athlete 1RMs"
        constraints = [
            models.UniqueConstraint(
                fields=["athlete", "key"], name="unique_athlete_one_rm"
            ),
        ]

    def __str__(self):
        return f"{self.athlete.display_name()} · {self.name}: {self.value}"

    def save(self, *args, **kwargs):
        # ``key`` is derived, never hand-set: keep it authoritative on every write
        # (admin/factory/tests included) so the ``unique(athlete, key)`` constraint
        # holds and a blank key can never collide every lift for an athlete.
        from .one_rm import key_str

        self.key = key_str(self.exercise_id, self.name)
        super().save(*args, **kwargs)


# ---------------------------------------------------------------------------
# Undo/redo op-log (designer framework Phase 1)
#
# The designer needs plan-wide undo/redo, built on Phase 0's soft delete: every
# mutating designer endpoint records ONE ``PlanAction`` on the undo stack — a
# short human ``label`` plus a plan-wide ``snapshot`` of the editable state
# taken just BEFORE the mutation (``history.serialize_plan_snapshot``). Undo
# pops the max-seq undo row, restores its snapshot, and pushes the mirror-image
# redo row (same seq+label, snapshot = the state just left); redo is the exact
# mirror. See ``history.py`` (the snapshot serializer/restorer + the
# ``record_plan_action`` recorder) and ``docs/archive/meso/designer-framework-plan.md``.
# ---------------------------------------------------------------------------


class PlanAction(models.Model):
    """One entry in a plan's undo/redo op-log.

    ``stack`` + ``seq`` together give every action a stable slot: undo pops the
    max-``seq`` ``undo`` row and pushes a ``redo`` row at the *same* seq (redo
    mirrors it back); a fresh mutation always allocates a new, higher seq and
    clears whatever redo rows existed (a fork in history drops the abandoned
    future). ``snapshot`` is plan-wide — every ``Week``/``SessionSlot``/
    ``ExerciseSlot``/``Session``/``Prescription`` row
    belonging to the plan, including soft-deleted ones, so an undo can
    resurrect a delete or retract an add without ever hard-deleting or
    recreating a row.
    """

    class Stack(models.TextChoices):
        UNDO = "undo", _("Undo")
        REDO = "redo", _("Redo")

    plan = models.ForeignKey(
        Plan,
        on_delete=models.CASCADE,
        related_name="actions",
        verbose_name=_("Plan"),
    )
    stack = models.CharField(
        _("Stack"), max_length=8, choices=Stack, default=Stack.UNDO
    )
    seq = models.PositiveIntegerField(_("Sequence"))
    label = models.CharField(_("Label"), max_length=80)
    snapshot = models.JSONField(_("Snapshot"))
    created_at = models.DateTimeField(_("Time created"), auto_now_add=True)

    class Meta:
        ordering = ["seq"]
        verbose_name = "Plan action"
        verbose_name_plural = "Plan actions"
        constraints = [
            models.UniqueConstraint(
                fields=["plan", "stack", "seq"], name="unique_plan_action_seq"
            ),
        ]

    def __str__(self):
        return f"{self.plan_id} · {self.stack} #{self.seq} · {self.label}"


class ConnectorAuthorisation(models.Model):
    """A coach approved an OAuth client for the MCP connector (#754).

    Written in the same transaction as the consent that issues the code. It
    outlives the tokens (which are pruned), so the Connected apps page keeps its
    "first authorised" date and the prune sweep can tell a client someone really
    authorised from one that never got past registration.

    It is also the source of truth for whether a connection is live. A token is
    honoured only while the row for (its application, its user) has
    ``revoked_at`` null and the token was created at or after ``valid_from``.
    Revoking sets ``revoked_at`` (the row stays); approving again opens a new
    window by moving ``valid_from`` to now, so a token a lost race left behind
    from before stays dead.
    """

    application = models.ForeignKey(
        "oauth2_provider.Application",
        on_delete=models.CASCADE,
        related_name="meso_authorisations",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="meso_connector_authorisations",
    )
    first_authorised_at = models.DateTimeField(default=timezone.now)
    last_authorised_at = models.DateTimeField(default=timezone.now)
    valid_from = models.DateTimeField(default=timezone.now)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["application", "user"],
                name="unique_connector_authorisation",
            ),
        ]

    def __str__(self):
        return f"{self.user_id} -> app {self.application_id}"
