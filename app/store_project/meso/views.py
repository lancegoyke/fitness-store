import datetime
import json
import logging
import uuid
from urllib.parse import urlencode

import stripe
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth import login
from django.contrib.auth import logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.mixins import UserPassesTestMixin
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.core.signing import BadSignature
from django.core.signing import TimestampSigner
from django.core.validators import validate_email
from django.db import connection
from django.db import transaction
from django.db.models import Count
from django.db.models import Max
from django.http import Http404
from django.http import HttpResponse
from django.http import HttpResponseBadRequest
from django.http import HttpResponseForbidden
from django.http import HttpResponseNotFound
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.shortcuts import redirect
from django.shortcuts import render
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET
from django.views.decorators.http import require_http_methods
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from store_project.analytics.events import EventName
from store_project.analytics.track import track
from store_project.exercises.models import Exercise
from store_project.notifications.emails import send_athlete_waiting_email
from store_project.notifications.emails import send_block_delivered_email
from store_project.notifications.emails import send_coach_invite_email
from store_project.notifications.emails import send_coach_request_email
from store_project.notifications.emails import send_invite_accepted_email
from store_project.notifications.emails import send_relationship_ended_email
from store_project.notifications.emails import send_relationship_restored_email
from store_project.notifications.push import record_push_click
from store_project.ratelimit import address_over_limit
from store_project.ratelimit import client_ip
from store_project.ratelimit import over_limit
from store_project.users.staff_passkey import staff_surface_allowed

from . import adherence as meso_adherence
from . import demo as meso_demo
from . import demo_accounts
from . import one_rm as meso_one_rm
from . import parsing
from . import presenters
from . import push as meso_push
from . import sandbox as meso_sandbox
from . import serializers
from . import tour as meso_tour
from .agent import apply as agent_apply
from .agent import client as agent_client
from .agent import jobs as agent_jobs
from .agent import service as agent_service
from .billing import access as billing_access
from .billing import agent_usage_report as usage_report
from .billing import stripe_gateway as billing_gateway
from .billing import webhooks as billing_webhooks
from .claim_session import forget_claim
from .claim_session import remember_claim
from .claim_session import session_claim_token
from .forms import AthleteRecordForm
from .forms import CoachDisplayNameForm
from .forms import ContraindicationForm
from .forms import UserNameForm
from .history import HistoryUnavailable
from .history import record_plan_action
from .history import restore_plan_snapshot
from .history import serialize_plan_snapshot
from .models import MAX_LOGGED_SET_NUMBER
from .models import AgentProposalBatch
from .models import AthleteProfile
from .models import CoachAthlete
from .models import CoachInvite
from .models import CoachProfile
from .models import CoachSubscription
from .models import Contraindication
from .models import ExerciseSlot
from .models import InvalidTransition
from .models import LoggedSet
from .models import Mesocycle
from .models import Plan
from .models import PlanAction
from .models import Prescription
from .models import ProposedChange
from .models import PushSubscription
from .models import Session
from .models import SessionLog
from .models import SessionSlot
from .models import Unit
from .models import Week
from .models import WeekDelivery
from .models import bump_plan_sync
from .models import latest_allowed_log_date
from .models import newest_session_logs
from .models import read_plan_sync
from .models import sub_line_warn_reason
from .names import athlete_name
from .names import clean_name
from .names import coach_is_unnamed
from .names import coach_name
from .names import link_athlete_name
from .parsing import parse_performed
from .parsing import performed_reps_text
from .personal_records import new_records_in
from .serializers import current_week
from .serializers import first_live_week
from .serializers import serialize_chat_thread
from .serializers import serialize_exercise_suggestions
from .serializers import serialize_mesocycle_grid
from .serializers import serialize_new_record
from .serializers import serialize_plan
from .serializers import serialize_plan_history
from .serializers import serialize_prescription
from .serializers import serialize_proposed_change
from .serializers import serialize_session
from .serializers import serialize_week_snapshot
from .stale_form import classify
from .stale_form import conflict_message
from .stale_form import partial_save_message
from .stale_form import rerender_state
from .unsubscribe import athlete_opted_out
from .unsubscribe import make_unsubscribe_token
from .unsubscribe import resolve_unsubscribe_user
from .unsubscribe import set_delivery_email_opt_out

logger = logging.getLogger(__name__)

User = get_user_model()


def _getting_started_steps(user):
    """Which of the roster's three getting-started steps the coach has done (#654.2).

    Each step is an *ever happened* fact, so archiving plans or ending links
    never revives the card (#683). ``invited``: an email invite sent, or a real
    (non-demo) link the coach did not merely receive — self-coaching counts, an
    athlete's request still pending or declined does not. ``written``: a
    template (archived included), or a non-template plan on a real link that
    ever had an exercise. ``delivered``: any week of a real athlete's plan was
    ever delivered. Demo data never counts.
    """
    real_links = CoachAthlete.objects.for_coach(user).exclude(is_demo=True)
    # An athlete-initiated request the coach hasn't (or won't) take is not an invite.
    coach_side_links = real_links.exclude(
        invited_by=CoachAthlete.InvitedBy.ATHLETE,
        status__in=[
            CoachAthlete.Status.PENDING_ATHLETE_REQUEST,
            CoachAthlete.Status.DECLINED,
        ],
    )
    real_plans = Plan.objects.filter(relationship__in=real_links)
    return {
        "invited": CoachInvite.objects.for_coach(user).exists()
        or coach_side_links.exists(),
        "written": Plan.objects.filter(is_template=True, owner=user).exists()
        or ExerciseSlot.objects.filter(
            session_slot__mesocycle__plan__in=real_plans
        ).exists(),
        "delivered": Week.objects.filter(
            delivered_at__isnull=False, mesocycle__plan__in=real_plans
        ).exists(),
    }


def _stash_rerender(request, key, payload):
    """Carry a failed save's typed values to the next GET, one shot (#680).

    Conflict/validation re-renders redirect instead of answering the POST, so a
    refresh can't re-submit. The payload is plain JSON (no CSRF token).
    """
    request.session[key] = payload


def _pop_rerender(request, key):
    return request.session.pop(key, None)


def _is_coach(user):
    """Whether ``user`` is acting as a coach (the roster / billing surfaces' gate).

    A user counts as a coach if they have a ``CoachProfile`` *or* any coach-side
    link (athletes they coach, including a pending request awaiting them) *or* a
    sent email invite — anyone else is a pure athlete.
    """
    return (
        CoachProfile.objects.filter(user=user).exists()
        or CoachAthlete.objects.for_coach(user).exists()
        or CoachInvite.objects.for_coach(user).exists()
    )


def _client_choices(relationships):
    """Client-picker rows ordered by their resolved, relationship-aware name."""
    rows = [
        {"id": relationship.pk, "name": link_athlete_name(relationship)}
        for relationship in relationships
    ]
    return sorted(rows, key=lambda row: row["name"].casefold())


def _coach_default_unit(user):
    profile = getattr(user, "coach_profile", None)
    return getattr(profile, "default_unit", Unit.KILOGRAMS)


# -- billing gates (S6 Phase 3) -------------------------------------------
#
# The paywall gets teeth here. ``billing/access.py`` owns the predicates; these
# shape the rejection per surface — a flashed redirect for the form views, a 402
# JSON body for the autosave/deliver API. Three gates: the seat cap blocks a free
# coach past the limit at the relationship choke points (``can_add_athlete``); the
# AI agent is paid-only (``can_use_agent``); and an over-limit coach (post-downgrade,
# D6) is frozen out of edits/deliver (``can_edit``).

# The athlete's one session-level note cap (``SessionLog.notes``, #524). Lives
# in ``presenters`` (which can't import this module) so the page's
# ``notes_max`` and this endpoint's check can never disagree.
MAX_SESSION_NOTES = presenters.MAX_SESSION_NOTES

#: Flashed when a free coach hits the seat cap — the upgrade CTA the roster shows.
SEAT_LIMIT_MESSAGE = (
    "You've reached your free athlete limit. Start your free trial or subscribe "
    "to add more athletes."
)

#: Flashed on a form view when an over-limit coach (D6) tries to edit/deliver.
OVER_LIMIT_MESSAGE = (
    "You're over your plan's athlete limit. Re-subscribe or end a relationship "
    "to edit or deliver programs."
)

#: Flashed when a free coach asks the AI to draft a plan but is out of monthly runs.
DRAFT_ALLOWANCE_MESSAGE = (
    "You're out of free AI agent runs this month, so your program starts blank. "
    "Start your free trial or subscribe for unlimited agent runs."
)


def _over_limit_json():
    """402 JSON for an API edit/deliver blocked by the D6 over-limit freeze."""
    return JsonResponse(
        {
            "ok": False,
            "error": (
                "You're over your plan's athlete limit. Re-subscribe or end a "
                "relationship to keep editing."
            ),
            "over_limit": True,
        },
        status=402,
    )


def _coach_working_plan(user, *, plans=None):
    """The coach's most-recently-touched, non-archived plan, or None.

    The target a bare ``/meso/designer/`` or ``/meso/deliver/`` URL resolves to:
    the plan the coach last worked, or back on the roster if they have none.
    ``plans`` overrides the candidate set; the default is the coach's editable
    plans (``for_coach``).
    """
    qs = plans if plans is not None else Plan.objects.for_coach(user)
    return qs.exclude(status=Plan.Status.ARCHIVED).order_by("-modified").first()


def _coach_session_or_404(user, pk):
    """A session on a plan the coach owns (active relationship), or ``Http404``.

    The coach-side analogue of ``_athlete_session_or_404``: a foreign athlete's
    session or an unknown id are an indistinguishable flat 404 (no leak). Used by
    the results screen; delivery isn't required — a logged session is logged.
    """
    session = (
        Session.objects.filter(
            pk=pk, week__mesocycle__plan__in=Plan.objects.for_coach(user)
        )
        .select_related("week__mesocycle__plan__relationship")
        .first()
    )
    if session is None:
        raise Http404("Unknown session")
    return session


def _coach_latest_logged_session(user):
    """The coach's most-recently *completed* session across their athletes, or None.

    The target the bare ``/meso/results/`` resolves to. Only *done* logs count —
    a pending draft isn't a result yet (the results screen would render it as an
    awaiting session anyway). Ordered by the workout date (then created) so the
    coach lands on the session most recently trained.
    """
    log = (
        SessionLog.objects.filter(
            session__week__mesocycle__plan__in=Plan.objects.for_coach(user),
            status=SessionLog.Status.DONE,
            # Plan-shaped (the results screen scores the session against the
            # plan), so a soft-deleted session or week can't be the target (#575).
            session__deleted_at__isnull=True,
            session__week__deleted_at__isnull=True,
        )
        .select_related("session")
        .order_by("-date", "-created_at")
        .first()
    )
    return log.session if log else None


class MesoDesignerView(LoginRequiredMixin, TemplateView):
    """The Meso strength-training program designer.

    A self-contained, full-screen coach tool. The view serializes a real, owned
    plan into the page and the Alpine front-end hydrates from it (then autosaves
    edits to the API endpoints below). The bare URL has no fixtures anymore — it
    redirects to the coach's working plan, or renders a coach empty state when
    there is no plan yet. The agent column is live (agent slice) and its conversation is persisted: ``chat_thread``
    rebuilds the thread from the plan's proposal batches so it survives a reload.
    """

    template_name = "meso/designer.html"

    def get(self, request, *args, **kwargs):
        if kwargs.get("plan_id") is None:
            plan = _coach_working_plan(
                request.user, plans=Plan.objects.editable_by(request.user)
            )
            if plan is None:
                return render(
                    request, "meso/designer_empty.html", {"active": "designer"}
                )
            return redirect("meso:designer_plan", plan_id=plan.pk)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        plan = (
            Plan.objects.editable_by(self.request.user)
            .filter(pk=kwargs["plan_id"])
            .first()
        )
        if plan is None:
            raise Http404("Unknown plan")
        # P1 multi-week table (backend): the current block's dense day × row ×
        # week grid — issue #455 phase A5 made ``useGrid``/``MesoTable`` the
        # island's sole data owner, so this is now the only hydration payload
        # the designer needs (``serialize_plan`` itself survives unchanged —
        # it's still load-bearing for the agent's ``build_context``, see
        # serializers.py). Uses the same block resolution ``serialize_plan``
        # used to (``current_week``'s default mesocycle); left unset for a plan with
        # no block at all (shouldn't happen post-scaffold, but a corrupt/
        # legacy row shouldn't 500 the whole designer — it renders a blank
        # island instead, per CONTRACT.md).
        mesocycle = _default_grid_mesocycle(plan)
        if mesocycle is not None:
            # The stamp from the plan row loaded above, before the mesocycle.
            ctx["grid_data"] = serialize_mesocycle_grid(
                mesocycle, sync_v=plan.sync_version
            )
        # The persisted agent conversation, rebuilt from this plan's proposal
        # batches so the chat survives a reload (the JS hydrates ``messages``
        # from it, falling back to the greeting when empty).
        ctx["chat_thread"] = serialize_chat_thread(plan)
        # Exercise-name suggestions for the row-name combobox: the catalog plus
        # the names this coach already uses across their editable plans.
        ctx["exercise_suggestions"] = serialize_exercise_suggestions(self.request.user)
        # Agent gate (S6 Phase 3, D4; Phase 5 metering): an active coach is
        # unlimited; a free coach gets a monthly allowance. The meter drives the
        # composer-vs-upgrade-CTA and the "N of M runs left" note; ``can_use_agent``
        # is derived from it so the page does one read (the endpoint also 402s, so
        # the gate is defended server-side, not just hidden).
        agent_meter = presenters.agent_allowance(self.request.user)
        ctx["agent_allowance"] = agent_meter
        ctx["can_use_agent"] = agent_meter["can_use"]
        ctx["price_summary"] = presenters.PRICE_SUMMARY
        # Designer island flags (Phase 2 PR B, frontend/designer/CONTRACT.md):
        # the React island replaces the template's server-side
        # {% if is_sandbox %}/{% elif can_use_agent %}/{% else %} composer gate
        # with this one json_script payload it branches on client-side. No new
        # predicate — ``is_sandbox`` is the same call the ``sandbox_status``
        # context processor makes (unavailable here: context processors only
        # apply at render time, after get_context_data), and the other three
        # values already exist above; this just also feeds the island.
        ctx["designer_flags"] = {
            "is_sandbox": meso_sandbox.is_sandbox(self.request.user),
            "can_use_agent": ctx["can_use_agent"],
            "agent_allowance": agent_meter,
            "signup_url": reverse("meso:sandbox_signup"),
            "price_summary": presenters.PRICE_SUMMARY,
            "is_template": plan.is_template,
            "save_template_url": (
                None
                if plan.is_template
                else reverse("meso:plan_save_as_template", kwargs={"plan_id": plan.pk})
            ),
            # A template's primary action is "Start for a client…" (#637) — the
            # island posts to the same ``template_use`` the library uses (so the
            # unit-mismatch confirm page applies unchanged). The same
            # deliverable-client list as the library: active, not over-seat.
            "template_start": (
                {
                    "action": reverse("meso:template_use", kwargs={"plan_id": plan.pk}),
                    "clients": _client_choices(
                        CoachAthlete.objects.for_coach(self.request.user)
                        .active()
                        .exclude(
                            pk__in=billing_access.suspended_athlete_ids(
                                self.request.user
                            )
                        )
                        .select_related("athlete")
                    ),
                    # Names of invites still awaiting acceptance (the roster's
                    # non-expired ones), so the empty picker can say who it is
                    # waiting on instead of "add a client" (#686).
                    "pending_invites": [
                        presenters.invite_display_name(inv)
                        for inv in CoachInvite.objects.for_coach(
                            self.request.user
                        ).outstanding()
                        if not presenters.pending_invite(inv)["is_expired"]
                    ],
                }
                if plan.is_template
                else None
            ),
        }
        ctx["phone_fallback"] = self._phone_fallback(plan, ctx.get("grid_data"))
        return ctx

    @staticmethod
    def _phone_fallback(plan, grid_data):
        """What designer.html shows instead of the island under 900px (#508).

        The designer isn't editable on a phone, so a coach who opens it there
        gets links to what they can use: the athlete's profile, and the deliver
        screen for the block on screen (the same ``?week=`` as the island's own
        Deliver link, and none when the block has no live week, as there).
        A template has no athlete and isn't delivered (``DeliverView`` bounces
        it back here), so it gets neither.
        """
        fallback = {"title": plan.title, "is_template": plan.is_template}
        if plan.is_template:
            return fallback
        athlete = plan.relationship.athlete
        fallback["athlete_name"] = athlete_name(athlete, plan.relationship.label)
        fallback["athlete_url"] = reverse("meso:athlete", kwargs={"pk": athlete.pk})
        weeks = (grid_data or {}).get("weeks") or []
        if weeks:
            deliver_url = reverse("meso:deliver_plan", kwargs={"plan_id": plan.pk})
            query = urlencode({"week": weeks[0]["id"], "from": "designer"})
            fallback["deliver_url"] = f"{deliver_url}?{query}"
        return fallback


def _demo_media_url(value):
    """A link for a demo video setting: a full URL as is, a storage key signed."""
    if not value or value.startswith(("https://", "http://", "/")):
        return value
    return default_storage.url(value)


class RosterView(TemplateView):
    """The front door (``/meso/``) — splits on auth (first-time-UX Phase 3).

    - An **anonymous** visitor sees the public landing (what Meso is + two honest
      entry actions: log in as an athlete, or become a coach) rather than a bare
      login wall — Meso has to be legible before you have an account.
    - An **authenticated** visitor keeps the post-#311 role routing. The roster
      is a *coach* surface, so anyone not acting as a coach is sent to their
      training home — where they see their programs, respond to a coach's
      invite, and request a coach (N4 Phase 2). A user counts as a coach if they
      have a ``CoachProfile`` *or* any coach-side link (athletes they coach,
      including a pending request awaiting them) *or* a sent email invite.
      Everyone else — a pure athlete, an athlete awaiting an invite, or a
      brand-new user — lands on ``/meso/me/``.

    Not ``LoginRequiredMixin`` (which would bounce the anonymous visitor straight
    to login, the thing Phase 3 removes); the authenticated branches read
    ``request.user`` only after the anonymous one returns.
    """

    template_name = "meso/roster.html"

    def get(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            demo_refused = request.GET.get("demo") == "automated"
            response = render(
                request,
                "meso/landing.html",
                {
                    "athlete_next": reverse("meso:athlete_home"),
                    "demo_refused": demo_refused,
                    # Names the trial on the coach card + demo card (issue #416)
                    # — same value ``become_coach`` exposes, so a future
                    # ``TRIAL_DAYS`` change can't leave the landing copy stale.
                    "trial_days": CoachSubscription.TRIAL_DAYS,
                    # The flat-price line on the coach card (issue #418) — the
                    # same constant the roster/billing/designer surfaces render,
                    # so the price can't drift out of sync with the landing page.
                    "price_summary": presenters.PRICE_SUMMARY,
                    # The hosted walkthrough video (issue #415 follow-up to
                    # #388) — hidden by default (issue #454; blank is the
                    # default in settings). Still settings-driven so setting
                    # a URL is the entire re-enable story: `just record-demo
                    # && just publish-demo-video`, then set
                    # MESO_DEMO_VIDEO_URL (template checks
                    # `{% if demo_video_url %}`).
                    "demo_video_url": _demo_media_url(settings.MESO_DEMO_VIDEO_URL),
                    "demo_video_poster_url": _demo_media_url(
                        settings.MESO_DEMO_VIDEO_POSTER_URL
                    ),
                },
            )
            if demo_refused:  # the same page, reached by a crawler
                response["X-Robots-Tag"] = "noindex"
            return response
        if not _is_coach(request.user):
            return redirect("meso:athlete_home")
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        links = list(
            CoachAthlete.objects.for_coach(self.request.user)
            .active()
            .select_related("athlete", "athlete__athlete_profile")
        )
        links.sort(key=lambda link: link_athlete_name(link).casefold())
        # The downgrade soft-suspends every active link beyond the oldest free cap
        # (S6 Phase 5); flag those rows so the roster shows a "Suspended" badge.
        suspended = billing_access.suspended_athlete_ids(self.request.user)
        # Relationships that already have an editable working plan (mirrors
        # ``working_plan``: non-archived). The roster hides the "Draft with AI"
        # CTA for these — ``plan_create`` reopens an existing plan rather than
        # drafting, so the action would be a no-op.
        have_plan = set(
            Plan.objects.filter(
                relationship_id__in=[link.pk for link in links],
            )
            .exclude(status=Plan.Status.ARCHIVED)
            .values_list("relationship_id", flat=True)
        )
        # The template the coach wrote for the invite each athlete accepted
        # (#643) → a one-click "Start <title>" on rows with no program yet. One
        # query for the whole roster; suspended rows are skipped because
        # ``template_use`` rejects them.
        startable = [
            link.pk
            for link in links
            if link.pk not in have_plan and link.pk not in suspended
        ]
        start_templates = {}
        for rel_id, plan_id, title in (
            Plan.objects.filter(
                is_template=True,
                owner=self.request.user,
                for_invite__accepted_link__in=startable,
            )
            .exclude(status=Plan.Status.ARCHIVED)
            .order_by("-for_invite_id", "pk")  # newest invite's template wins
            .values_list("for_invite__accepted_link_id", "pk", "title")
        ):
            start_templates.setdefault(rel_id, {"id": plan_id, "title": title})
        athletes = [
            presenters.roster_athlete(
                link.athlete,
                relationship_id=link.pk,
                start_template=start_templates.get(link.pk),
                label=link.label,
                suspended=link.pk in suspended,
                demo=link.is_demo,
                self_link=link.is_self,
                has_working_plan=link.pk in have_plan,
                # Cadence signal (§4a, decided 2026-07-18): days since the
                # athlete's last done log, read-side over their own logs;
                # ``None`` renders as "No sessions yet".
                recency_days=meso_adherence.link_recency_days(link),
            )
            for link in links
        ]
        ctx["active"] = "roster"
        ctx["athletes"] = athletes
        ctx["templates_exist"] = Plan.objects.filter(
            is_template=True, owner=self.request.user
        ).exists()
        # Outstanding email invites the coach has sent — pending *or* expired (N4);
        # an expired one still shows so the coach can Resend it (Phase 3).
        outstanding_invites = CoachInvite.objects.for_coach(
            self.request.user
        ).outstanding()
        ctx["pending_invites"] = [
            presenters.pending_invite(inv) for inv in outstanding_invites
        ]
        active_pending_invites = [
            invite for invite in ctx["pending_invites"] if not invite["is_expired"]
        ]
        ctx["active_pending_invites"] = active_pending_invites
        ctx["active_pending_invite"] = (
            active_pending_invites[0] if active_pending_invites else None
        )
        # Pending athlete→coach requests awaiting this coach's reply (N4 Phase 2).
        pending_requests = (
            CoachAthlete.objects.for_coach(self.request.user)
            .filter(status=CoachAthlete.Status.PENDING_ATHLETE_REQUEST)
            .select_related("athlete")
            .order_by("-created_at")
        )
        ctx["pending_requests"] = [
            presenters.pending_request(link) for link in pending_requests
        ]
        # Athletes who accepted but wait on this coach's plan (#649) — not
        # active athletes, so they sit with the pending rows, not in ``athletes``.
        ctx["waiting_athletes"] = [
            presenters.waiting_acceptance(link)
            for link in CoachAthlete.objects.for_coach(self.request.user)
            .waiting()
            .select_related("athlete")
            .order_by("responded_at", "pk")
        ]
        # Billing/paywall state (S6 Phase 3): tier, seat usage, and the upgrade
        # CTAs (start trial / subscribe / manage billing).
        ctx["billing"] = presenters.billing_state(
            self.request.user,
            checkout_pending=_checkout_pending(self.request),
        )
        # Recent-activity feed: the coach's athletes' latest completed sessions.
        ctx["activity"] = presenters.roster_activity(self.request.user)
        # Needs-review (agent batch state) is a separate slice — still neutral.
        ctx["needs_review"] = 0
        # First-run UX (Phase 2): a fresh coach with nothing yet gets an
        # onboarding card that teaches the model and offers the one-click demo;
        # once demo data is loaded a banner offers to remove it (Q3).
        ctx["has_demo"] = meso_demo.has_demo(self.request.user)
        # "Never coached anyone": an ended or waiting link (bar demo/self) means
        # this coach has really coached or is mid-flow, so no onboarding checklist
        # (#651). A declined or merely pending request doesn't count.
        ctx["has_history"] = (
            CoachAthlete.objects.for_coach(self.request.user)
            .exclude(is_demo=True)
            .exclude(is_self=True)
            .filter(
                status__in=[
                    CoachAthlete.Status.ENDED,
                    CoachAthlete.Status.ACCEPTED_WAITING,
                ]
            )
            .exists()
        )
        ctx["is_empty"] = not athletes and not ctx["has_history"]
        # Getting-started checklist (#654.2): each step ticks from real data
        # and the card goes away once all three are done (or the coach has
        # past/ended history, #651/#662). Demo rows never count.
        ctx["checklist"] = checklist = _getting_started_steps(self.request.user)
        ctx["show_getting_started"] = not ctx["has_history"] and not all(
            checklist.values()
        )
        # Invites out + athletes waiting beyond the free seats (#649): the cue
        # to show the upgrade CTA right by the list, not only in the billing card.
        ctx["seat_pressure"] = not ctx["billing"][
            "is_active"
        ] and billing_access.committed_seat_count(
            self.request.user
        ) > billing_access.effective_seat_limit(self.request.user)
        # Self-coaching (guided-tour Phase 0): the roster offers "Add yourself as
        # an athlete" until the coach's one self-link is active.
        ctx["has_self_link"] = any(link.is_self for link in links)
        # Guided-tour Phase 3: an empty workspace's Get-started card becomes the
        # tour entry point for anyone whose tour hasn't been dismissed/completed
        # (covers "never started" — the common real-coach case — and, harmlessly,
        # an in-progress tour, though that branch never renders since the tour
        # itself is mounted instead whenever ``show_meso_tour`` is true). Once
        # dismissed/completed, this reads False and the original card returns —
        # nothing is ever a dead end.
        ctx["tour_entry_available"] = meso_tour.is_active(self.request.user)
        ctx["invite_signed_as"] = (
            coach_name(self.request.user) if coach_is_unnamed(self.request.user) else ""
        )
        return ctx


SETTINGS_LABELS = {
    "name": "Your name",
    "display_name": "Display name",
    "programming_style": "Programming style",
    "avoid_rules": "Avoid rules",
    "unit": "Default load unit",
}
COACH_SETTINGS = ("display_name", "programming_style", "avoid_rules", "unit")
SETTINGS_STASH_KEY = "meso_settings_rerender"


def _settings_current(user, profile):
    """The settings' stored values as strings, as the page renders them."""
    return {
        "name": user.name,
        "display_name": getattr(profile, "display_name", ""),
        "programming_style": ", ".join(getattr(profile, "programming_style", []) or []),
        "avoid_rules": getattr(profile, "avoid_rules", ""),
        "unit": getattr(profile, "default_unit", Unit.POUNDS),
    }


def _flash_conflicts(request, labels, apply, conflicts):
    """Flash a save that refused some fields: what saved, then what to redo."""
    if apply:
        messages.warning(
            request,
            partial_save_message(
                [labels[f] for f in apply], [labels[f] for f in conflicts]
            ),
        )
        return
    for field in conflicts:
        messages.error(request, conflict_message(labels[field]))


class MesoSettingsView(LoginRequiredMixin, TemplateView):
    """Account naming and coach-facing identity settings for Meso."""

    template_name = "meso/settings.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        is_coach = _is_coach(self.request.user)
        profile = CoachProfile.objects.filter(user=self.request.user).first()
        current = _settings_current(self.request.user, profile)
        # A failed save re-renders the typed values (#657); otherwise the page
        # renders what is stored, twice: the box and its hidden ``initial_``.
        stash = None
        if "state" not in kwargs:
            stash = _pop_rerender(self.request, SETTINGS_STASH_KEY)
            if stash:
                kwargs["state"] = tuple(stash["state"])
                if stash["data"] is not None:
                    if "name" in stash["forms"]:
                        kwargs["name_form"] = UserNameForm(stash["data"])
                    if "coach" in stash["forms"] and is_coach:
                        kwargs["coach_form"] = CoachDisplayNameForm(stash["data"])
        values, initials = kwargs.get("state") or (current, current)
        ctx["name_form"] = kwargs.get("name_form") or UserNameForm(
            initial={"name": values["name"]}
        )
        ctx["is_coach"] = is_coach
        shown = ["name", *COACH_SETTINGS] if is_coach else ["name"]
        ctx["initials"] = {f: initials[f] for f in shown}
        if is_coach:
            ctx["coach_form"] = kwargs.get("coach_form") or CoachDisplayNameForm(
                initial={f: values[f] for f in COACH_SETTINGS}
            )
            ctx["coach_name"] = coach_name(self.request.user)
            # The coaching display name sits behind a disclosure (#648); open it
            # when a name is already set or the submitted one is non-empty/invalid.
            bound = ctx["coach_form"]
            ctx["display_name_open"] = bool(getattr(profile, "display_name", "")) or (
                bound.is_bound
                and bool(
                    bound.data.get("display_name", "").strip()
                    or bound.errors.get("display_name")
                )
            )
        return ctx

    def post(self, request, *args, **kwargs):
        section = request.POST.get("section")
        is_coach = _is_coach(request.user)
        if section not in (None, "name", "coaching") or (
            section == "coaching" and not is_coach
        ):
            raise Http404("Unknown settings section")
        # The page is one form with one Save (#646): validate every form, and
        # save all of them or none, so typed input is never half-lost.
        use_coach = is_coach and section != "name"
        fields = [
            *(["name"] if section != "coaching" else []),
            *(COACH_SETTINGS if use_coach else ()),
        ]
        done = {
            None: "Your settings were updated.",
            "name": "Your name was updated.",
            "coaching": "Your coaching settings were updated.",
        }[section]
        state = rerender = None
        conflicts = []
        with transaction.atomic():
            # Lock order: User → CoachProfile (docs/meso/decisions.md).
            user = User.objects.select_for_update(no_key=True).get(pk=request.user.pk)
            profile = (
                CoachProfile.objects.select_for_update(no_key=True)
                .filter(user=user)
                .first()
            )
            current = _settings_current(user, profile)
            # Fields the POST omits take their stored value for validation and
            # are never written.
            data = {**current, **request.POST.dict()}
            name_form = UserNameForm(data) if "name" in fields else None
            coach_form = CoachDisplayNameForm(data) if use_coach else None
            forms = [f for f in (name_form, coach_form) if f is not None]
            if not all([f.is_valid() for f in forms]):
                state = rerender_state(
                    data, current, SETTINGS_LABELS, shown=fields, initial_from_post=True
                )
                rerender = {"name_form": name_form, "coach_form": coach_form}
            else:
                apply, conflicts = classify(request.POST, current, fields)
                if "name" in apply:
                    user.name = name_form.cleaned_data["name"]
                    user.save(update_fields=["name"])
                coach_apply = [f for f in apply if f != "name"]
                if coach_apply:
                    profile, _ = CoachProfile.objects.get_or_create(user=user)
                    for field in coach_apply:
                        attr = "default_unit" if field == "unit" else field
                        setattr(profile, attr, coach_form.cleaned_data[field])
                    profile.save(
                        update_fields=[
                            *(
                                "default_unit" if f == "unit" else f
                                for f in coach_apply
                            ),
                            "modified",
                        ]
                    )
                if conflicts:
                    state = rerender_state(
                        data,
                        _settings_current(user, profile),
                        SETTINGS_LABELS,
                        shown=[*apply, *conflicts],
                    )
        if state is None:
            messages.success(request, done)
            return redirect("meso:settings")
        if conflicts:
            _flash_conflicts(request, SETTINGS_LABELS, apply, conflicts)
        # POST → redirect → GET (#680): a refresh must not re-submit.
        _stash_rerender(
            request,
            SETTINGS_STASH_KEY,
            {
                "state": [state[0], state[1]],
                # Invalid forms re-bind from the typed values to show their errors.
                "data": (
                    {f: data[f] for f in SETTINGS_LABELS if f in data}
                    if rerender
                    else None
                ),
                "forms": [
                    key
                    for key, form in (
                        ("name", (rerender or {}).get("name_form")),
                        ("coach", (rerender or {}).get("coach_form")),
                    )
                    if form is not None
                ],
            },
        )
        return redirect("meso:settings")


class RelationshipHistoryView(LoginRequiredMixin, TemplateView):
    """Past athletes (``/meso/history/``) — the coach surface for closed links.

    An ended or declined ``CoachAthlete`` vanishes from the active roster, but the
    row + archived plans persist. This lists those past relationships so the coach
    can see who they used to train and **re-invite** them (reopening the link to a
    fresh ``pending_coach_invite`` the athlete sees on their training home), plus
    any such re-invites still awaiting a response. A coach surface, so a non-coach
    is routed to their training home (mirroring ``RosterView``).
    """

    template_name = "meso/relationship_history.html"

    def get(self, request, *args, **kwargs):
        if not _is_coach(request.user):
            return redirect("meso:athlete_home")
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        history = presenters.relationship_history(self.request.user)
        ctx["active"] = "roster"
        ctx["past"] = history["past"]
        ctx["reconnecting"] = history["reconnecting"]
        ctx["is_empty"] = not history["past"] and not history["reconnecting"]
        return ctx


class TemplateLibraryView(LoginRequiredMixin, TemplateView):
    """The coach's template library (``/meso/templates/``) — parity plan §3.4.

    A template = a ``Plan`` with ``is_template=True`` and an ``owner`` (no
    athlete), imported via ``meso_import_template`` or authored in the designer.
    This lists every template the requester owns, alphabetical, each opening in
    the same designer grid. When the coach has active clients, each row offers
    "Start for client" (``template_use`` — a live working copy) and "Batch
    deliver" (``plan_batch_deliver`` — a delivered copy per picked client).
    Login-gated (like ``DeliverView``): the library is scoped to the requester's
    own templates, so an anonymous visitor is bounced to login.
    """

    template_name = "meso/template_library.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["active"] = "roster"
        ctx["templates"] = (
            Plan.objects.filter(is_template=True, owner=self.request.user)
            .annotate(
                block_count=Count("mesocycles", distinct=True),
                week_count=Count("mesocycles__weeks", distinct=True),
            )
            .order_by("title")
        )
        # The coach's deliverable clients, offered as "Start for client" /
        # "Batch deliver" targets. Soft-suspended (over-seat-limit, D6) links are
        # omitted — the endpoints re-check, this just keeps the screen honest.
        ctx["clients"] = _client_choices(
            CoachAthlete.objects.for_coach(self.request.user)
            .active()
            .exclude(pk__in=billing_access.suspended_athlete_ids(self.request.user))
            .select_related("athlete")
        )
        try:
            selected_client_id = int(self.request.GET.get("athlete", ""))
        except (TypeError, ValueError):
            selected_client_id = None
        selected_client = next(
            (
                client
                for client in ctx["clients"]
                if selected_client_id is not None and client["id"] == selected_client_id
            ),
            None,
        )
        ctx["selected_client"] = selected_client
        ctx["selected_client_id"] = selected_client["id"] if selected_client else None
        return ctx


class AthleteProfileView(LoginRequiredMixin, TemplateView):
    """Full athlete record — only viewable by a coach with an active link."""

    template_name = "meso/athlete_profile.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        link = (
            CoachAthlete.objects.for_coach(self.request.user)
            .active()
            .select_related("athlete", "athlete__athlete_profile")
            .prefetch_related("athlete__contraindications")
            .filter(athlete_id=kwargs["pk"])
            .first()
        )
        if link is None:
            raise Http404("Unknown athlete")
        # #441 P1-2: the button-less "profile" tour step completes on the
        # visit itself — advance the tour if this coach is parked on it.
        meso_tour.advance_if_on_step(self.request.user, "profile")
        ctx["active"] = "roster"
        # The relationship's working program (first-time-UX Phase 1): when one
        # exists the CTAs open it in the designer; when not, they create one.
        working_plan = link.working_plan()
        ctx["working_plan"] = working_plan
        # Light up the program block (cadence, the macrocycle rail, status,
        # latest session). The athlete identity record carries the program
        # overlay merged in.
        athlete = presenters.profile_athlete(link.athlete, link.label)
        program = presenters.profile_program(link, working_plan)
        athlete.update(program["athlete"])
        ctx["athlete"] = athlete
        ctx["macrocycle"] = program["macrocycle"]
        ctx["results_summary"] = program["results_summary"]
        # The athlete's standing bests, in this link's plan unit (Phase 4d).
        ctx["personal_records"] = presenters.coach_personal_records(link)
        ctx["coach_style"] = presenters.coach_style(self.request.user)
        # Whether to offer "Draft with AI" on the create CTA — the same agent
        # allowance gate the endpoint enforces (the draft *is* an agent run).
        ctx["can_use_agent"] = billing_access.can_use_agent(self.request.user)
        ctx["athlete_has_own_name"] = bool(clean_name(link.athlete.name))
        athlete_profile = getattr(link.athlete, "athlete_profile", None)
        athlete_unit = athlete_profile.unit if athlete_profile else ""
        current = _intake_current(link, athlete_profile)
        # A failed save re-renders the typed values (#657); otherwise the page
        # renders what is stored, twice: the box and its hidden ``initial_``.
        if "intake_state" not in kwargs:
            stash = _pop_rerender(
                self.request, INTAKE_STASH_KEY.format(pk=kwargs["pk"])
            )
            if stash:
                kwargs["intake_state"] = tuple(stash["state"])
                kwargs["new_text"] = stash["new_text"]
        values, initials = kwargs.get("intake_state") or (current, current)
        ctx["intake"] = {**values, "new_contraindication": kwargs.get("new_text", "")}
        ctx["intake_initials"] = initials
        record_form = AthleteRecordForm(initial={"unit": values["unit"]})
        # The unit select renders inside a card, away from the intake <form>
        # (#646), so it joins that form by id.
        record_form.fields["unit"].widget.attrs["form"] = "athlete-intake"
        ctx["athlete_record_form"] = record_form
        ctx["today"] = timezone.localdate()
        ctx["effective_unit"] = link.effective_unit()
        ctx["effective_unit_source"] = (
            "their own setting" if athlete_unit else "coach default"
        )
        ctx["relationship"] = {
            "token": link.token,
            "can_end": not link.is_self and not link.is_demo,
            "end_consequence": presenters.end_consequence(
                link, athlete_name(link.athlete, link.label)
            ),
        }
        return ctx


@login_required
@require_POST
def athlete_label_update(request, pk):
    """Set this coach's private fallback label for an active athlete link."""
    label = clean_name(request.POST.get("label", ""))
    if len(label) > 255:
        return HttpResponseBadRequest("label must be 255 characters or fewer.")
    with transaction.atomic():
        # Lock order: User → CoachAthlete (docs/meso/decisions.md).
        athlete = get_object_or_404(User.objects.select_for_update(no_key=True), pk=pk)
        link = get_object_or_404(
            CoachAthlete.objects.select_for_update(no_key=True).active(),
            coach=request.user,
            athlete=athlete,
        )
        link.label = label
        link.save(update_fields=["label"])
    messages.success(request, "Athlete name updated.")
    return redirect("meso:athlete", pk=pk)


def _locked_active_coached_athlete(request, pk):
    # Lock order: User → children (docs/meso/decisions.md, "Row-lock order").
    athlete = get_object_or_404(User.objects.select_for_update(no_key=True), pk=pk)
    get_object_or_404(
        CoachAthlete.objects.active(),
        coach=request.user,
        athlete=athlete,
    )
    return athlete


INTAKE_LABELS = {
    "label": "Name",
    "goals": "Goals",
    "training_started": "Training since",
    "notes": "Notes",
    "unit": "Load unit",
}


INTAKE_STASH_KEY = "meso_intake_rerender:{pk}"


def _intake_current(link, profile):
    """The intake's stored values as strings, as the page renders them."""
    return {
        "label": link.label,
        "goals": profile.goals if profile else "",
        "training_started": (
            profile.training_started.isoformat()
            if profile and profile.training_started
            else ""
        ),
        "notes": profile.notes if profile else "",
        "unit": profile.unit if profile else "",
    }


def _first_form_error(form):
    return str(next(iter(form.errors.values()))[0])


def _all_form_errors(form):
    """Every validation message of ``form``, one per failing field (#680)."""
    return [str(errors[0]) for errors in form.errors.values()]


def _apply_contraindication(athlete, text):
    """Add or reactivate one contraindication; return the (level, message) to flash.

    Must run inside the caller's transaction with ``athlete`` already locked.
    """
    duplicate = (
        Contraindication.objects.select_for_update(no_key=True)
        .filter(athlete=athlete, text__iexact=text)
        .order_by("-active", "pk")
        .first()
    )
    if duplicate is not None and duplicate.active:
        return messages.INFO, "That contraindication is already active."
    if duplicate is not None:
        duplicate.active = True
        duplicate.save(update_fields=["active"])
        return messages.SUCCESS, "Contraindication restored."
    Contraindication.objects.create(athlete=athlete, text=text)
    return messages.SUCCESS, "Contraindication added."


@login_required
@require_POST
def athlete_record_update(request, pk):
    """Update only the submitted parts of an active athlete's record.

    The profile page is one form with one Save (#646), so this also applies the
    coach's ``label`` for the athlete and a pending ``new_contraindication`` in the
    same transaction. Everything is validated before anything is written: a bad
    field rejects the whole POST rather than half-applying it.
    """
    # Browsers count a textarea newline as 1 char for maxlength but submit CRLF
    # (2 chars), so a valid-looking note would fail max_length server-side.
    # Normalise on a copy; ``request.POST`` itself stays untouched.
    post = request.POST.copy()
    for key in ("goals", "notes", "label", "new_contraindication"):
        if key in post:
            post[key] = post[key].replace("\r\n", "\n").replace("\r", "\n")
    state = flash = None
    errors = []
    conflicts = []
    apply = []
    with transaction.atomic():
        athlete = _locked_active_coached_athlete(request, pk)
        profile, _ = AthleteProfile.objects.get_or_create(user=athlete)
        # Lock order: User → CoachAthlete (docs/meso/decisions.md).
        link = CoachAthlete.objects.select_for_update(no_key=True).get(
            coach=request.user, athlete=athlete, status=CoachAthlete.Status.ACTIVE
        )
        current = _intake_current(link, profile)
        fields = list(INTAKE_LABELS)
        form = AthleteRecordForm(post)
        # Surface every failing field at once, not just the first (#680).
        if not form.is_valid():
            errors.extend(_all_form_errors(form))
        new_text = None
        if post.get("new_contraindication", "").strip():
            text_form = ContraindicationForm({"text": post["new_contraindication"]})
            if text_form.is_valid():
                new_text = text_form.cleaned_data["text"]
            else:
                errors.extend(_all_form_errors(text_form))

        if errors:
            for error in errors:
                messages.error(request, error)
            state = rerender_state(
                post, current, fields, shown=fields, initial_from_post=True
            )
        else:
            apply, conflicts = classify(post, current, fields)
            profile_fields = [f for f in apply if f != "label"]
            for field in profile_fields:
                setattr(profile, field, form.cleaned_data[field])
            if profile_fields:
                profile.save(update_fields=[*sorted(profile_fields), "modified"])
            if "label" in apply:
                link.label = clean_name(post["label"])
                link.save(update_fields=["label"])
            flash = (
                _apply_contraindication(athlete, new_text)
                if new_text is not None
                else None
            )
            if conflicts:
                current = _intake_current(link, profile)
                state = rerender_state(
                    post, current, fields, shown=[*apply, *conflicts]
                )
    if state is not None:
        if not errors:
            if flash is not None:
                messages.add_message(request, *flash)
            _flash_conflicts(request, INTAKE_LABELS, apply, conflicts)
        # POST → redirect → GET (#680): a refresh must not re-submit.
        _stash_rerender(
            request,
            INTAKE_STASH_KEY.format(pk=pk),
            {
                "state": [state[0], state[1]],
                "new_text": post.get("new_contraindication", "") if errors else "",
            },
        )
        return redirect("meso:athlete", pk=pk)
    messages.success(request, "Athlete record updated.")
    if flash is not None:
        messages.add_message(request, *flash)
    return redirect("meso:athlete", pk=pk)


@login_required
@require_POST
def athlete_contraindication_add(request, pk):
    """Add or reactivate one global contraindication for an active athlete."""
    with transaction.atomic():
        athlete = _locked_active_coached_athlete(request, pk)
        form = ContraindicationForm(request.POST)
        if not form.is_valid():
            messages.error(request, _first_form_error(form))
            return redirect("meso:athlete", pk=pk)
        level, message = _apply_contraindication(athlete, form.cleaned_data["text"])
    messages.add_message(request, level, message)
    return redirect("meso:athlete", pk=pk)


@login_required
@require_POST
def athlete_contraindication_clear(request, pk, cid):
    """Resolve one athlete-owned contraindication without deleting its record."""
    with transaction.atomic():
        athlete = _locked_active_coached_athlete(request, pk)
        contraindication = get_object_or_404(
            Contraindication.objects.select_for_update(no_key=True),
            pk=cid,
            athlete=athlete,
        )
        contraindication.active = False
        contraindication.save(update_fields=["active"])
    messages.success(request, "Contraindication cleared and kept on record.")
    return redirect("meso:athlete", pk=pk)


class UsageDashboardView(UserPassesTestMixin, TemplateView):
    """Owner-facing agent usage + margin dashboard (agent-usage Phase 4).

    A **superuser-gated**, all-coach view of the per-month usage report that Phases
    1–3 capture, aggregate (``build_report``), and alert on (``margin_alerts``) —
    the web read-out the ``meso_agent_usage_report`` command renders as text. Not
    coach-scoped: it's the operator's cost/margin view across the whole tenant.

    Gate: an anonymous visitor bounces to login (``UserPassesTestMixin`` default);
    an authenticated non-superuser gets a flat 403 (``handle_no_permission``), so
    a logged-in coach can't probe org-wide spend.
    """

    template_name = "meso/usage_dashboard.html"

    def test_func(self):
        return self.request.user.is_superuser and staff_surface_allowed(self.request)

    def handle_no_permission(self):
        # Authenticated-but-unauthorized → 403 (not a pointless login bounce);
        # anonymous → the mixin's login redirect.
        if self.request.user.is_authenticated:
            raise PermissionDenied
        return super().handle_no_permission()

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        start, end = self._window()
        report = usage_report.build_report(start=start, end=end)
        threshold = usage_report.resolve_alert_threshold()
        ctx["active"] = "usage"
        ctx.update(presenters.usage_dashboard(report, threshold=threshold))
        return ctx

    def _window(self):
        """The report window from ``?month=YYYY-MM``; current month on bad input.

        A hand-edited or malformed ``month`` degrades to the current month with a
        flashed warning rather than erroring, so the page always renders.
        """
        raw = self.request.GET.get("month")
        if raw:
            try:
                year, month = usage_report.parse_month(raw)
            except ValueError:
                messages.error(
                    self.request,
                    f"Ignoring invalid month {raw!r}; showing the current month.",
                )
            else:
                return usage_report.month_bounds(year, month)
        return usage_report.current_month_bounds()


class TourFunnelView(UserPassesTestMixin, TemplateView):
    """Owner-facing guided-tour funnel dashboard (#441 P3-6).

    The superuser read-out of the ``TourEvent`` funnel: per-kind totals, the
    per-variant (sandbox vs. self) breakdown, the per-advance-step table, and a
    Started → Opt-in → Completed funnel — the web complement to reading the raw
    rows in the admin. Aggregation lives in ``presenters.tour_funnel``.

    Gate mirrors ``UsageDashboardView`` exactly: anonymous bounces to login
    (``UserPassesTestMixin`` default); an authenticated non-superuser gets a
    flat 403, so a logged-in coach can't probe org-wide tour analytics.

    Optional ``?variant=sandbox|self`` narrows to one audience and ``?days=N``
    to a trailing window; the default is all-time, all-variants.
    """

    template_name = "meso/tour_funnel.html"

    def test_func(self):
        return self.request.user.is_superuser and staff_surface_allowed(self.request)

    def handle_no_permission(self):
        if self.request.user.is_authenticated:
            raise PermissionDenied
        return super().handle_no_permission()

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["active"] = "tour_funnel"
        variant = self.request.GET.get("variant")
        if variant not in ("sandbox", "self"):
            variant = None
        since = None
        days = None
        raw_days = self.request.GET.get("days")
        if raw_days:
            try:
                parsed = int(raw_days)
            except (TypeError, ValueError):
                parsed = 0
            if parsed > 0:
                # Cap to ~10 years so an enormous value can't OverflowError the
                # timedelta; only surface ``days`` once a real window applies, so
                # the heading never claims to show "last abc days".
                parsed = min(parsed, 3650)
                since = timezone.now() - datetime.timedelta(days=parsed)
                days = parsed
        ctx["variant"] = variant
        ctx["days"] = days
        ctx.update(presenters.tour_funnel(variant=variant, since=since))
        return ctx


class ProductAnalyticsView(UserPassesTestMixin, TemplateView):
    """Owner-facing product-analytics dashboard (#509 slice 2).

    The superuser read-out of first-party ``Event`` usage plus Meso's existing
    tables: active users, the invite→delivery→log activation funnel, feature
    adoption, and Meso's own transactional email — the web complement to
    querying ``Event`` directly in the admin. Aggregation lives in
    ``presenters.product_analytics``.

    Gate mirrors ``TourFunnelView``/``UsageDashboardView`` exactly: anonymous
    bounces to login (``UserPassesTestMixin`` default); an authenticated
    non-superuser gets a flat 403.

    ``?days=7|30|90`` picks the report window (default 30; anything else
    degrades to 30 with a flashed warning), parsed exactly like
    ``notifications.EmailDashboardView._days``.
    """

    template_name = "meso/product_analytics.html"
    WINDOW_DAYS = (7, 30, 90)

    def test_func(self):
        return self.request.user.is_superuser and staff_surface_allowed(self.request)

    def handle_no_permission(self):
        if self.request.user.is_authenticated:
            raise PermissionDenied
        return super().handle_no_permission()

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        days = self._days()
        ctx.update(presenters.product_analytics(days=days))
        ctx["active"] = "analytics"
        ctx["window_options"] = self.WINDOW_DAYS
        ctx["email_dashboard_url"] = (
            reverse("notifications:email_dashboard") + f"?days={days}"
        )
        return ctx

    def _days(self):
        """The report window (in days) from ``?days=``; 30 on bad/missing input."""
        raw = self.request.GET.get("days")
        if raw:
            try:
                parsed = int(raw)
            except (TypeError, ValueError):
                parsed = None
            if parsed in self.WINDOW_DAYS:
                return parsed
            messages.error(
                self.request,
                f"Ignoring invalid days {raw!r}; showing the last 30 days.",
            )
        return 30


class CoachBillingView(LoginRequiredMixin, TemplateView):
    """Coach-facing billing & plan page (agent-usage — coach surface).

    A coach's own plan/tier, the bill they owe (base + per active seat), the
    upgrade CTAs, and their AI-agent runs this month broken down per athlete
    — the coach-scoped complement to the superuser-only owner usage dashboard (which
    shows org-wide *cost*). A coach never sees the internal cost estimate here, only
    what they pay and how much they've used (``presenters.coach_billing``).

    Gate: anonymous → login (``LoginRequiredMixin``); a pure athlete (no coach
    signal) is routed to their training home, mirroring the roster's role split, so
    a non-coach never lands on an empty billing surface.
    """

    template_name = "meso/coach_billing.html"

    def get(self, request, *args, **kwargs):
        if not _is_coach(request.user):
            return redirect("meso:athlete_home")
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["active"] = "billing"
        ctx.update(
            presenters.coach_billing(
                self.request.user,
                checkout_pending=_checkout_pending(self.request),
            )
        )
        return ctx


def _reserve_plan_draft(request, plan):
    """Reserve an agent run + a drafting batch to draft ``plan``, or ``None``.

    Mirrors ``agent_propose``'s metering: lock the coach row, check the agent
    allowance, and create the batch inside the caller's transaction so concurrent
    reservations serialize (the batch table is the run ledger). Returns the batch
    to dispatch, or ``None`` — with a flash — when the draft can't run (allowance
    exhausted, or no API key). On ``None`` the plan is still created blank so the
    coach can build it by hand. Must be called within a transaction.

    Sandbox gate (S3): a sandbox coach never drafts — the plan is still built,
    just blank, same as the no-API-key path.
    """
    if meso_sandbox.is_sandbox(request.user):
        return None
    User.objects.select_for_update(no_key=True).filter(pk=request.user.pk).first()
    if not billing_access.can_use_agent(request.user):
        messages.info(request, DRAFT_ALLOWANCE_MESSAGE)
        return None
    if agent_client.get_default_client() is None:
        messages.info(
            request,
            "The AI agent isn't configured here, so your program starts blank.",
        )
        return None
    messages.success(
        request,
        "Drafting your program with the AI agent — review the proposed week in a "
        "moment.",
    )
    # §4b: a freshly scaffolded plan (``Plan.scaffold``) has exactly one block,
    # so "the block the coach had open" is unambiguous here — no ``mesocycle_id``
    # to parse, unlike ``agent_propose``'s existing-plan path.
    return agent_service.create_drafting_batch(
        plan,
        agent_service.DRAFT_INSTRUCTION,
        coach=request.user,
        mesocycle=_default_grid_mesocycle(plan),
        trigger=AgentProposalBatch.Trigger.DRAFT,
    )


@login_required
@require_POST
def plan_create(request, pk):
    """Create (or open) an individual program for one of the coach's athletes.

    The action behind the
    "+ New program" / "Build a program" CTAs (first-time-UX Phase 1). Coach-scoped
    to an *active* link (a foreign, pending, or unknown athlete is a flat 404).
    Idempotent: reuses the relationship's existing non-archived plan, only
    creating (with a starter scaffold) when there is none, under a row lock so two
    concurrent submits can't each create one. Billing (D6): a soft-suspended
    athlete (an over-limit coach's newer relationships) is frozen — a flashed
    redirect, no plan created — consistent with the edit gate the designer would
    hit immediately. Lands in the designer.

    With ``draft`` set (the "Draft with AI" CTA), a *freshly-created* scaffold is
    handed to the agent to draft the first week (Q2 fast-follow); the proposal
    lands in the review gate. The draft only fires on a new plan — never
    overwriting an existing program — and is metered like the manual agent run.

    Also the "designer"/"agent" steps' self-variant data action (guided-tour
    Phase 3) — same ``tour=1``-gated funnel opt-in as ``roster_add_self`` (this
    endpoint is hit organically far more often, from every real "+ New
    program"/"Build a program" CTA, so the marker is what keeps those from
    being miscounted). ``draft`` doubles as which of the two tour steps fired
    it: the "agent" step always sends ``draft=agent``, "designer" never does.
    """
    draft = bool(request.POST.get("draft"))
    draft_batch = None
    with transaction.atomic():
        if draft:
            # LOCK ORDER (#590) — the coach's User row BEFORE the link. The draft
            # path reaches ``_reserve_plan_draft``'s coach lock after the link and
            # the new plan, which was link -> User: harmless while only the sandbox
            # reap locked a coach and then their links (and it returns early here).
            # ``clear_demo`` now takes the coach mutex and then the demo links, so
            # a draft for a plan-less demo athlete raced it into a deadlock. Taken
            # up front, the later re-acquire in ``_reserve_plan_draft`` is a no-op.
            User.objects.select_for_update(no_key=True).filter(
                pk=request.user.pk
            ).first()
        relationship = (
            # STRENGTH (#611) — this is a same-row creator mutex; no key
            # identity is changing, so deferred child-FK commits may proceed.
            CoachAthlete.objects.select_for_update(no_key=True)
            .for_coach(request.user)
            .active()
            .filter(athlete_id=pk)
            .first()
        )
        if relationship is None:
            raise Http404("Unknown athlete")
        # Per-athlete freeze (D6): a suspended relationship can't be edited, so
        # don't let one spawn a plan the autosave/deliver endpoints would 402 on.
        if relationship.pk in billing_access.suspended_athlete_ids(request.user):
            messages.error(request, OVER_LIMIT_MESSAGE)
            return redirect("meso:athlete", pk=pk)
        existing = relationship.working_plan()
        plan = existing or relationship.create_plan()
        if draft and existing is None:
            draft_batch = _reserve_plan_draft(request, plan)
    # analytics (#509): only a freshly-created plan counts — reopening an
    # existing one on a second POST is not a new "plan created" action.
    if existing is None:
        track(
            EventName.PLAN_CREATED,
            actor=request.user,
            subject=plan,
            athlete=str(relationship.athlete_id),
            draft=draft,
            demo=relationship.is_demo,
        )
    # Dispatch (and bump the plan) outside the lock, mirroring ``agent_propose``.
    if draft_batch is not None:
        agent_jobs.dispatch_proposal(draft_batch.pk)
        _touch_plan(plan)
        track(
            EventName.AGENT_PROPOSAL_RUN,
            actor=request.user,
            subject=draft_batch,
            trigger=draft_batch.trigger,
            demo=relationship.is_demo,
        )
    # The tour marker (``tour=1``) picks the step from ``draft`` ("agent" vs
    # "designer"). #441 P3-2 also counts the organic twin while touring — but
    # only when this POST's action shape (``draft`` → agent, plain → designer)
    # matches the step the coach is parked on, so a manual "New program" on the
    # agent step isn't miscounted as an AI-draft opt-in. One ``record_opt_in``
    # call, never double-recorded.
    natural_step = "agent" if draft else "designer"
    if request.POST.get("tour") == "1":
        tour_step = natural_step
    elif (
        meso_tour.variant_for(request.user) == "self"
        and meso_tour.current_step_key(request.user) == natural_step
    ):
        # Organic twin, self variant only: the sandbox opt-in path is
        # demo_load(segment=program), not plan_create, so a sandbox coach's
        # organic "+ New program" must not log a self-variant plan_create opt-in.
        tour_step = natural_step
    else:
        tour_step = None
    if tour_step is not None:
        meso_tour.record_opt_in(request.user, "self", tour_step, "plan_create")
    # #441 P3-5: both the designer and agent self steps complete on the same
    # signal — "the coach's own plan now exists" — regardless of which control
    # created it (a plain "+ New program" or "Draft with AI", the latter sending
    # draft=agent even while parked on designer). So advance is decoupled from
    # ``natural_step`` (which is only the funnel attribution above): advance
    # whichever of the two the coach is parked on — each call no-ops off its
    # step. Self variant only (the sandbox designer completes via
    # demo_load(program), not plan_create) and gated on the self-link so building
    # a program for another athlete the coach coaches never skips their own tour.
    if meso_tour.variant_for(request.user) == "self" and relationship.is_self:
        meso_tour.advance_if_on_step(request.user, "designer")
        meso_tour.advance_if_on_step(request.user, "agent")
    return redirect("meso:designer_plan", plan_id=plan.pk)


def _sandbox_rate_limited(request):
    """Whether this address has minted too many sandboxes this hour.

    Fails closed: each entry creates an account and its rows, and the sandbox
    needs a session, which lives in the same cache.
    """
    return address_over_limit(
        request,
        "meso:sandbox:rate",
        settings.MESO_SANDBOX_PER_IP_PER_HOUR,
        3600,
        fail_closed=True,
    )


def _invite_email_limited(request):
    """Count an email this user is about to send a stranger; flash when over.

    Fails open: the sender is signed in, and a cache fault shouldn't stop a coach
    inviting athletes.
    """
    limited = over_limit(
        f"meso:invite:rate:{request.user.pk}",
        settings.MESO_INVITE_EMAILS_PER_USER_PER_HOUR,
        3600,
        fail_closed=False,
    )
    if limited:
        messages.error(
            request, "You've sent a lot of invites this hour. Please try again later."
        )
    return limited


@require_http_methods(["GET", "POST"])
def sandbox_enter(request):
    """Public, no-signup entry into a throwaway coach sandbox (issue #389, S1).

    An anonymous visitor gets a fresh sandbox coach, already populated with
    the full demo workspace (``sandbox.create_sandbox``, #650), and is logged in as it — every existing login-gated view,
    CSRF token, and coach-scoping query then just works, no special-casing
    needed. An already-authenticated visitor (including one revisiting this URL
    mid-visit) is simply routed to the roster — the session cookie is the
    "resume", so no second sandbox is minted.

    Abuse bounds (Phase 2): every entry mints real DB rows, so creation is
    capped globally (``MESO_SANDBOX_MAX_CONCURRENT`` live sandboxes; the hourly
    expiry sweep frees slots) and per IP (``MESO_SANDBOX_PER_IP_PER_HOUR``,
    cache-counted). A bounded visitor gets a friendly flash and the landing
    page — no rows created. Every response carries ``X-Robots-Tag: noindex``:
    a GET that mints DB rows must not be crawled repeatedly.

    Only a page visit by a browser starts a demo. A prefetch or an embedded
    request gets a 403, which a browser discards, so the click that follows still
    works. A client that names itself as a crawler or script gets the landing page
    with a note saying so and a button that POSTs here, which skips that one
    check: a person whose browser is mistaken for one can still start.
    """

    def _noindex(response):
        response["X-Robots-Tag"] = "noindex"
        return response

    if request.user.is_authenticated:
        return _noindex(redirect("meso:roster"))
    if not meso_sandbox.is_page_visit(request):
        response = _noindex(HttpResponseForbidden())
        response["Cache-Control"] = "no-store"
        return response
    if request.method == "GET" and meso_sandbox.is_automated(request):
        return _noindex(redirect(f"{reverse('meso:roster')}?demo=automated"))
    busy = "The demo is busy right now — please try again in a little while."
    # Cheap unlocked pre-check; the authoritative cap is re-checked under the
    # creation lock inside ``create_sandbox`` (#673).
    if meso_sandbox.at_capacity() or _sandbox_rate_limited(request):
        messages.info(request, busy)
        return _noindex(redirect("meso:roster"))
    try:
        user = meso_sandbox.create_sandbox(source_ip=client_ip(request))
    except meso_sandbox.SandboxBusy:
        messages.info(request, busy)
        return _noindex(redirect("meso:roster"))
    # Two auth backends are configured (ModelBackend + allauth) — login() can't
    # infer which one, so it must be named explicitly.
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    request.session[demo_accounts.UNOPENED_KEY] = "new"
    # No welcome flash: the persistent sandbox banner (_meso_base.html) already
    # says "You're in a live demo" on every screen, so a flash on entry only
    # duplicated it on the roster (issue #425). Carry-over at signup is deferred
    # (S6) — a new account starts a fresh workspace, and neither surface promises
    # kept work.
    return _noindex(redirect("meso:roster"))


@login_required
@require_POST
def demo_opened(request):
    """Posted by the page a new demo opens on, to say a browser is showing it.

    ``DemoAccountMiddleware`` has already recorded it by the time this runs.
    """
    return HttpResponse(status=204)


#: Per-segment success flash, keyed the same as ``meso_demo.SEGMENTS``.
_SEGMENT_MESSAGES = {
    "athletes": "Sample athletes added — meet your new roster.",
    "program": "Sample program built — a full mesocycle, ready to explore.",
    "delivery": "This week delivered to Maya's phone.",
    "log": "Session logged — Maya's results are in.",
}


@login_required
@require_POST
def demo_load(request):
    """Load a coach-scoped demo workspace so a new coach can explore (Q3, Phase 2).

    A populated, **clearly-labeled, fully-removable** workspace — five athletes and
    a built/delivered/logged program — scoped to this coach, idempotent,
    billing-neutral, and silent (no demo-athlete email/push). Lands on the roster
    where the data now shows, with a "Remove demo data" affordance.

    An optional ``segment`` POST field narrows the load to one slice of the demo
    (``meso_demo.SEGMENTS`` — ``athletes``/``program``/``delivery``/``log``)
    instead of the full aggregate; an unrecognized name loads nothing and 400s.
    No URL changes: this stays the one ``meso:demo_load`` endpoint for both the
    full load and (guided-tour Phase 2) each step's per-segment "add sample data"
    action — the tour passes ``segment`` here.

    An optional ``next`` POST field sends the user back where they came from
    (guided-tour Phase 2): the tour's segment forms fire from mid-tour pages
    (designer, deliver, ...) and always landing on the roster would teleport
    the user away from the step they're on. Only a safe local path is honored
    (leading ``/``, not scheme-relative ``//``, and passing Django's
    ``url_has_allowed_host_and_scheme``); anything else — including the
    existing roster/tour-skip callers, which don't send ``next`` at all —
    falls back to the roster exactly as before.
    """
    # Loading a demo is an implicit "I'm coaching now": ensure the CoachProfile
    # exists (mirrors start_coaching's free path) so demo links never make a user a
    # coach via a side door without one — keeping coach state consistent, for both
    # the aggregate and per-segment paths.
    CoachProfile.objects.get_or_create(user=request.user)
    segment = request.POST.get("segment")
    if segment:
        loader = meso_demo.SEGMENTS.get(segment)
        if loader is None:
            return HttpResponseBadRequest("Unknown demo segment.")
        loader(request.user)
        messages.success(request, _SEGMENT_MESSAGES[segment])
        # Phase 4 funnel event (#430): a per-segment opt-in. No ``tour=1``
        # marker needed here (unlike roster_add_self/plan_create below) — the
        # ``segment`` field is only ever sent by the sandbox tour's own
        # per-step forms (``meso_tour.js``'s ``segment`` action branch); no
        # other UI in the app posts it, so every call here really is the
        # tour's sandbox variant.
        meso_tour.record_opt_in(
            request.user, "sandbox", meso_tour.step_key_for_segment(segment), segment
        )
        # #441 P3-5: the sandbox action steps auto-advance the moment their
        # segment loads — the coach doesn't have to click Next after doing the
        # thing. A no-op unless parked exactly on the step this segment offers.
        meso_tour.advance_if_on_step(
            request.user, meso_tour.step_key_for_segment(segment)
        )
    else:
        meso_demo.load_demo(request.user)
        messages.success(
            request,
            "Demo data loaded — explore a populated workspace. Remove it any time.",
        )
    next_path = request.POST.get("next", "")
    if (
        next_path.startswith("/")
        and not next_path.startswith("//")
        and url_has_allowed_host_and_scheme(next_path, allowed_hosts=None)
    ):
        return redirect(next_path)
    return redirect("meso:roster")


@login_required
@require_POST
def demo_clear(request):
    """Remove exactly this coach's demo data (never their real data) — the teardown.

    Removing the demo data a mid-flight tour was walking you through would leave
    the step index parked on a now-empty workspace (e.g. the profile step with
    no athlete to open), so an actively-touring coach is restarted at step 0
    (#441 P2-5b). A dismissed/completed tour is left alone — only a live tour
    is out of sync with the cleared workspace.
    """
    meso_demo.clear_demo(request.user)
    if meso_tour.is_touring(request.user):
        profile = CoachProfile.objects.get(user=request.user)
        meso_tour.start_tour(profile)
    messages.success(request, "Demo data removed.")
    return redirect("meso:roster")


@login_required
@require_POST
def roster_add_self(request):
    """Put the coach on their own roster as an athlete (guided-tour Phase 0).

    Self-coaching: the link goes straight to ``active`` (no invite dance) and is
    never a paid seat (``is_self`` is excluded from ``billable()``), so there's
    no ``can_add_athlete`` gate here — mirroring the demo loader. Idempotent:
    re-posting reuses the one self-link ``unique(coach, athlete)`` allows.

    This is also the "welcome" step's self-variant data action (guided-tour
    Phase 3), but it's hit organically too (roster.html's own standing "Add
    yourself" affordance) — a Phase 4 funnel opt-in event only fires when the
    POST carries the tour driver's ``tour=1`` marker field (``meso_tour.js``
    adds it to every action form it builds), so the organic path isn't
    miscounted as tour engagement.
    """
    with transaction.atomic():
        # LOCK ORDER (#596) — a self-link has two User parents that happen to
        # be the same row. Reserve that parent before CoachProfile/add_self can
        # insert children, matching User-rooted cascade deletes.
        locked_coach = (
            User.objects.select_for_update(no_key=True)
            .filter(pk=request.user.pk)
            .first()
        )
        if locked_coach is None:
            raise Http404("Unknown coach")
        # Like demo_load: adding yourself is an implicit "I'm coaching now", so
        # make sure the CoachProfile exists rather than minting a coach via a
        # side door.
        CoachProfile.objects.get_or_create(user=request.user)
        CoachAthlete.add_self(request.user)
    messages.success(
        request,
        "You're on your roster — build a program for yourself like any athlete.",
    )
    # The tour marker (``tour=1``) counts an in-tour opt-in; #441 P3-2 also counts
    # the organic twin when the coach is actively touring & parked on the matching
    # (welcome) step. The organic fallback is self-variant only — a sandbox coach
    # opts in via demo_load, not roster_add_self. One call, never double-recorded.
    if request.POST.get("tour") == "1" or (
        meso_tour.variant_for(request.user) == "self"
        and meso_tour.current_step_key(request.user) == "welcome"
    ):
        meso_tour.record_opt_in(request.user, "self", "welcome", "roster_add_self")
    # #441 P3-5: the welcome step auto-advances once the coach is on their own
    # roster — no manual Next needed. Self variant only (the sandbox welcome
    # completes by loading demo athletes, not by adding a self-link). A no-op
    # unless parked on welcome.
    if meso_tour.variant_for(request.user) == "self":
        meso_tour.advance_if_on_step(request.user, "welcome")
    return redirect("meso:roster")


@login_required
@require_POST
def tour_state(request):
    """Advance/back/goto/dismiss/complete/restart the guided demo tour (#430, Phase 2).

    Persists on the requesting coach's ``CoachProfile.tour_state``
    (get_or_create, mirroring ``demo_load``/``roster_add_self`` — driving the
    tour is itself an implicit "I'm coaching now"). The front-end driver calls
    this via ``fetch`` and gets the new state back as JSON; a bare form POST
    (no ``X-Requested-With``, e.g. JS-disabled) degrades to a redirect back to
    the roster instead.

    Phase 4 (analytics + polish, #430) records the funnel event alongside each
    transition: "advance"/"goto" only counts as a step **advanced** when the
    resulting step is actually further along (the driver posts "goto" for both
    Back and Next — see ``meso_tour.js``'s ``goTo`` — so a backward jump or an
    already-clamped no-op records nothing); "dismiss" and "complete" record on
    the step they fired from/landed on; "restart" records a fresh **started**.
    The variant is read once via ``variant_for`` since any of these can come
    from either audience.
    """
    profile, _ = CoachProfile.objects.get_or_create(user=request.user)
    action = request.POST.get("action")
    current_step = (profile.tour_state or {}).get("step", 0)
    variant = meso_tour.variant_for(request.user)

    if action == "advance":
        meso_tour.set_step(profile, current_step + 1)
        if profile.tour_state["step"] > current_step:
            meso_tour.record_advanced(
                request.user,
                variant,
                meso_tour.STEPS[profile.tour_state["step"]]["key"],
            )
    elif action == "back":
        meso_tour.set_step(profile, current_step - 1)
    elif action == "goto":
        meso_tour.set_step(profile, request.POST.get("step", current_step))
        if profile.tour_state["step"] > current_step:
            meso_tour.record_advanced(
                request.user,
                variant,
                meso_tour.STEPS[profile.tour_state["step"]]["key"],
            )
    elif action == "dismiss":
        meso_tour.dismiss(profile)
        meso_tour.record_dismissed(
            request.user, variant, meso_tour.STEPS[current_step]["key"]
        )
    elif action == "complete":
        meso_tour.complete(profile)
        meso_tour.record_completed(request.user, variant)
    elif action == "restart":
        meso_tour.start_tour(profile)
        meso_tour.record_started(request.user, variant)
    else:
        return HttpResponseBadRequest("Unknown tour action.")

    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse(profile.tour_state)
    return redirect("meso:roster")


@login_required
@require_POST
def tour_skip(request):
    """The O6 "skip · load everything" shortcut: the full aggregate demo, tour marked done.

    Reuses the exact pre-tour ``demo_load`` behavior (the whole workspace, one
    shot) for the **sandbox** variant only, and always marks the tour
    ``completed`` so it doesn't resurface on the next page load — the tour is
    meant to be a helpful default, never a wall (O6). Records a **skipped**
    funnel event (not **completed** — distinct from actually walking the tour
    to the end, even though both leave ``tour_state`` parked on the same
    ``completed`` status), keyed to whichever step the coach skipped from.
    """
    profile, _ = CoachProfile.objects.get_or_create(user=request.user)
    current_step = (profile.tour_state or {}).get("step", 0)
    variant = meso_tour.variant_for(request.user)
    # Only the anonymous sandbox loads the fake demo workspace; a real
    # (self-variant) coach must never get fake athletes on their live
    # roster (#441 P1-1, O5) — for them "skip" just ends the tour.
    if variant == "sandbox":
        meso_demo.load_demo(request.user)
        messages.success(
            request,
            "Demo data loaded — explore a populated workspace. Remove it any time.",
        )
    meso_tour.complete(profile)
    meso_tour.record_skipped(
        request.user, variant, meso_tour.STEPS[current_step]["key"]
    )
    return redirect("meso:roster")


@login_required
@require_GET
def tour_config(request):
    """Read-only snapshot of the coach's authoritative tour config (issue #451).

    The self-variant deliver/results steps take their data-producing action via
    ``fetch`` (delivering the coach's own block / finishing their own session) —
    no page reload — so the server advances ``tour_state`` (via
    ``advance_self_step_if_complete`` in ``plan_deliver``/``athlete_log_session``)
    but the already-mounted ``meso_tour.js`` card can't see it until the coach
    next navigates. This endpoint hands the driver the *same* ``build_config``
    the roster template embeds via ``json_script`` so it can re-read the
    authoritative ``tour_state`` and re-render at whatever step the server now
    reports.

    Advance stays server-authoritative — the ``TourEvent`` funnel and the resume
    state both live in ``tour_state``, written only at the tour's own POST
    endpoints; the client just mirrors them here, never advancing locally. A
    plain read, so ``@require_GET`` (a state change would be a POST). Returns
    ``{}`` for a coach with no ``CoachProfile`` (``build_config`` returns
    ``None`` there — the driver treats an empty/steps-less config as "no tour"
    and simply leaves the card where it is).
    """
    variant = meso_tour.variant_for(request.user)
    config = meso_tour.build_config(request.user, variant)
    return JsonResponse(config if config is not None else {})


@require_GET
def sandbox_signup(request):
    """The sandbox's conversion hop into a real account (issue #389, S1).

    allauth bounces an already-authenticated visitor away from
    ``/accounts/signup/``, so a sandbox coach must be logged out first — the
    sandbox ``User`` row is left in place for the Phase 2 expiry sweep to reap,
    never carried into the new account (S6: deferred carry-over). A
    non-sandbox authenticated visitor is just sent along too (harmless).

    ``next`` targets the become-a-coach funnel, not the roster: a brand-new
    signup has no ``CoachProfile``, so ``RosterView`` would route them to the
    athlete home — the wrong surface for someone converting to run the AI
    agent. ``BecomeCoachView`` handles both arrivals: a fresh non-coach gets
    the start-coaching form (whose POST creates the ``CoachProfile``), and an
    existing coach is sent on to the roster.
    """
    if meso_sandbox.is_sandbox(request.user):
        logout(request)
    query = urlencode({"next": reverse("meso:become_coach")})
    return redirect(f"{reverse('account_signup')}?{query}")


# -- athlete surface (athlete slice Phase 1) -------------------------------
#
# The athlete's own logged-in surface, distinct from the coach's view of an
# athlete (``/meso/athlete/<uuid>/``). Everything is scoped to the athlete's
# *active* coaches (``for_athlete``) and to non-archived plans. Edits are live
# (2d, parity plan §3.3): the athlete sees the plan exactly as it stands the
# moment the coach types it — delivery is a one-time heads-up + snapshot, never
# a visibility gate. An out-of-scope session is a flat 404 — never a silent
# empty render.


def _pwa_context():
    """Push install config for the athlete templates (Phase 4b — S7).

    ``push_enabled`` gates the subscribe affordance + VAPID key in the template;
    with no keys configured the PWA still installs and logs offline, it just
    won't offer push.
    """
    return {
        "push_enabled": meso_push.push_enabled(),
        "vapid_public_key": meso_push.vapid_public_key(),
    }


def _athlete_plans(user):
    """Plans the athlete may see: active-coach, non-archived (D-a)."""
    return Plan.objects.for_athlete(user).exclude(status=Plan.Status.ARCHIVED)


def _athlete_has_completed_log(user):
    """Whether the athlete has ever *completed* a session log (Phase 4).

    Drives the one-time first-log coachmark: it's a *first*-log nudge, so once
    they've finished a real session (in any plan) they know how — the hint hides.
    Gated on a ``done`` log specifically (not any row): typing a line writes a
    ``pending`` log while the session still reads "To do", and the hint teaches
    the final "Finish session" step, so a draft must not suppress it.
    Server-driven, so the nudge is naturally one-time + cross-device with no
    per-device flag or migration; it vanishes the moment the first log lands.
    """
    return SessionLog.objects.filter(
        athlete=user, status=SessionLog.Status.DONE
    ).exists()


def _athlete_session_or_404(user, pk):
    """A session the athlete owns, or ``Http404``.

    404 unless the session's plan is one the athlete reaches through an active
    coach link — a foreign athlete, an archived plan, or an unknown id are
    indistinguishable (no leak). Delivery is NOT checked (2d): edits are live,
    so an undelivered week's sessions are as loggable as any other.

    Soft delete (designer framework Phase 0): a session the coach removed —
    or one under a removed week — is gone from the athlete's surface too.
    Cells are read live via ``session.cells()``
    (P0 fixed-lineup cutover), so every downstream call (the logger page,
    ``athlete_cell_write``, ``athlete_set_one_rm``) sees only live rows. Already-logged history is untouched — those reads go through
    ``SessionLog``/``LoggedSet``, never this lookup.
    """
    session = (
        Session.objects.filter(
            pk=pk,
            week__mesocycle__plan__in=_athlete_plans(user),
            deleted_at__isnull=True,
            week__deleted_at__isnull=True,
        )
        .select_related("week__mesocycle__plan__relationship")
        .first()
    )
    if session is None:
        raise Http404("Unknown session")
    return session


def _is_prefetch(request):
    """Whether the browser is fetching this speculatively rather than showing it.

    A prefetch, a prerender or an iOS link preview is a real cookied GET, so
    nothing else here can tell it apart from a tap — but a browser doing one
    announces it: ``Sec-Purpose: prefetch`` (fetch metadata, current Chrome
    and Firefox) or the older ``Purpose: prefetch`` (older Chrome, Safari's
    preview). Used to keep a link the athlete never tapped from burning a
    push notification's one-shot ``clicked_at`` (#509 slice 3).
    """
    purpose = (
        f"{request.headers.get('sec-purpose', '')} {request.headers.get('purpose', '')}"
    )
    return "prefetch" in purpose.lower() or "prerender" in purpose.lower()


class AthleteHomeView(LoginRequiredMixin, TemplateView):
    """The athlete's training home: their live programs, free navigation.

    The app never asserts a "you are here" position (docs/meso/remove-
    current-week-plan.md): a card opens onto a derived scroll hint (the last
    week with any of the athlete's own logged sets, else the earliest live
    week — see ``presenters.athlete_home``), and ``?week=<id>`` is the ONLY
    week selector — a display-only override (e.g. tapping a week chip) that
    picks which week of its block a card shows, nothing more. A missing/
    invalid id is just ``None``, which renders exactly like a bare request.
    """

    template_name = "meso/athlete_home.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["active"] = "training"
        # push_clicked (#509 slice 3): the block-delivered push deep-links
        # here carrying its ledger id. Only a real GET counts — Django routes
        # HEAD through get() (and so through this context build) too, and a
        # browser that prefetches or previews the link announces itself
        # (`Sec-Purpose: prefetch` per the fetch metadata spec, `Purpose:
        # prefetch` from older Chrome and Safari's link preview). A tap the
        # athlete never made must not burn the row's one-shot clicked_at.
        if self.request.method == "GET" and not _is_prefetch(self.request):
            record_push_click(self.request)
        try:
            focus_week_id = int(self.request.GET.get("week", ""))
        except (TypeError, ValueError):
            focus_week_id = None
        ctx["plans"] = presenters.athlete_home(
            self.request.user, focus_week_id=focus_week_id
        )
        ctx["on_file"] = presenters.athlete_on_file(self.request.user)
        # Pending coach links (N4 Phase 2): invites awaiting my reply + requests
        # I've sent + the request-a-coach form all live on this surface.
        ctx["pending"] = presenters.athlete_pending(self.request.user)
        # The athlete's standing bests, in their current plan's unit (Phase 4d).
        ctx["personal_records"] = presenters.athlete_personal_records(self.request.user)
        ctx["has_training_log"] = presenters.athlete_has_training_log(self.request.user)
        ctx["athlete_name"] = self.request.user.display_name()
        ctx["athlete_initials"] = presenters.initials(ctx["athlete_name"])
        # First-log coachmark (Phase 4): only when there's a session to tap
        # *and* the athlete has never logged — pointing "tap a session below"
        # at an empty week would be noise.
        has_sessions = any(card["sessions"] for card in ctx["plans"])
        ctx["show_first_log_hint"] = has_sessions and not _athlete_has_completed_log(
            self.request.user
        )
        ctx.update(_pwa_context())
        return ctx


# Online-only pages (#700): ``no-store`` keeps the browser's HTTP and
# back-forward caches from holding one athlete's history past a logout, the
# same reason the service worker never stores them.
@method_decorator(never_cache, name="dispatch")
class AthleteTrainingLogView(LoginRequiredMixin, TemplateView):
    """The athlete's Training log (#700): every workout they logged, newest first.

    Read-only, and built from ``SessionLog``/``LoggedSet`` alone — a set that
    counts toward a PR is listed here whether or not its day, plan or coach is
    still around (``presenters.training_log_logs``).
    """

    template_name = "meso/athlete_log.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["active"] = "training"
        ctx["log"] = presenters.athlete_training_log(
            self.request.user, self.request.GET.get("page")
        )
        ctx["athlete_name"] = self.request.user.display_name()
        ctx["athlete_initials"] = presenters.initials(ctx["athlete_name"])
        ctx.update(_pwa_context())
        return ctx


@method_decorator(never_cache, name="dispatch")
class AthleteWorkoutView(LoginRequiredMixin, TemplateView):
    """One logged workout, read-only (#700).

    404 for another athlete's log, an empty one or an unknown id. "Open
    session" is offered only when ``_athlete_session_or_404`` still reaches the
    day; otherwise the page says what was logged is kept here.
    """

    template_name = "meso/athlete_workout.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        workout = presenters.athlete_workout(self.request.user, kwargs["log_pk"])
        if workout is None:
            raise Http404("Unknown workout")
        try:
            session = _athlete_session_or_404(self.request.user, workout["session_id"])
            open_url = reverse("meso:athlete_session", kwargs={"pk": session.pk})
        except Http404:
            open_url = None
        ctx["active"] = "training"
        ctx["workout"] = workout
        ctx["open_url"] = open_url
        ctx["athlete_name"] = self.request.user.display_name()
        ctx["athlete_initials"] = presenters.initials(ctx["athlete_name"])
        ctx.update(_pwa_context())
        return ctx


class AthleteSessionView(LoginRequiredMixin, TemplateView):
    """One session — the athlete's logger.

    Renders the prescribed lineup with each exercise's typed "what you did"
    lines (the athlete's own sub-lines) and injects ``log_data`` for the Alpine
    page: blurs save through ``athlete_cell_write``, and "Finish session" posts
    to ``athlete_log_session``.
    """

    template_name = "meso/athlete_session.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        session = _athlete_session_or_404(self.request.user, kwargs["pk"])
        # session_opened analytics (#509): GET only — Django routes HEAD
        # through ``get()`` (and so this same context build) too.
        if self.request.method == "GET":
            track(EventName.SESSION_OPENED, actor=self.request.user, subject=session)
        sess = presenters.athlete_session(
            session,
            self.request.user,
            sync_v=session.week.mesocycle.plan.sync_version,
        )
        ctx["active"] = "training"
        ctx["session"] = sess
        ctx["log_data"] = presenters.athlete_log_payload(sess)
        # Whose offline queue this page may flush (#527). The queue lives in
        # localStorage, which outlasts a logout: without this, the next athlete
        # to sign in on the device would replay the last one's writes under
        # their own login, and a line refused as "not your session" is dropped.
        ctx["log_data"]["owner"] = str(self.request.user.pk)
        ctx["athlete_name"] = self.request.user.display_name()
        ctx["athlete_initials"] = presenters.initials(ctx["athlete_name"])
        ctx.update(_pwa_context())
        return ctx


@login_required
@require_GET
@never_cache
def athlete_session_sync(request, pk):
    """Live-sync poll for the athlete's logger (#709 PR 2).

    ``?v=<last seen sync_v>`` (required). Scoped by ``_athlete_session_or_404``
    (one query, whose ``select_related`` reaches the plan, so the stamp comes
    free): a foreign, archived or deleted session is a flat 404. Unchanged is
    that one query and nothing else. Changed returns the same payload the page
    hydrates from (``athlete_log_payload``), with ``sync_v`` read before its
    rows by ``athlete_session``, so the client can merge it with the freshness
    guard (#718).
    """
    since, bad = _sync_since_or_400(request)
    if bad is not None:
        return bad
    session = _athlete_session_or_404(request.user, pk)
    current = session.week.mesocycle.plan.sync_version
    if current == since:
        return JsonResponse({"ok": True, "changed": False, "sync_v": current})
    payload = presenters.athlete_log_payload(
        presenters.athlete_session(session, request.user, sync_v=current)
    )
    return JsonResponse({"ok": True, "changed": True, **payload})


FUTURE_WORKOUT_DATE_MESSAGE = "The workout date can't be in the future."
# A date input typed as ``11/30/26`` yields year 0026; nothing real predates this.
EARLIEST_WORKOUT_DATE = datetime.date(2000, 1, 1)
WORKOUT_YEAR_MESSAGE = "Check the year in the workout date."


def _parse_workout_date(raw):
    """A posted workout date as ``(date, error_message)`` (#756).

    ``raw`` is whatever the body carried: ``None`` or ``""`` mean "no date" and
    give ``(None, None)``. Anything else must be an ISO ``YYYY-MM-DD`` string
    no later than ``now + 14h`` as a UTC date (``models.latest_allowed_log_date``:
    a day that has not started anywhere on Earth) and no earlier than
    2000-01-01 (a mistyped two-digit year reads as year 0026). Shared by the
    athlete's log endpoint and the coach's ``session_log_date``, which refuse a
    bad date with a 400 before writing. The athlete's cell write also calls it
    but IGNORES a bad date instead (see ``athlete_cell_write``).
    """
    if raw in (None, ""):
        return None, None
    if not isinstance(raw, str):
        return None, "date must be an ISO date string."
    try:
        parsed = datetime.date.fromisoformat(raw)
    except ValueError:
        return None, "date must be an ISO date (YYYY-MM-DD)."
    if parsed < EARLIEST_WORKOUT_DATE:
        return None, WORKOUT_YEAR_MESSAGE
    if parsed > latest_allowed_log_date():
        return None, FUTURE_WORKOUT_DATE_MESSAGE
    return parsed, None


@login_required
@require_POST
def athlete_log_session(request, pk):
    """Finish (or annotate) the athlete's log for a session they own.

    ``{"date": "YYYY-MM-DD", "date_only": true}`` (#756) is the page's "Workout
    date" field changing: it moves the date of the existing newest log and
    NOTHING else (status and notes untouched; ``opened_by_coach`` is cleared
    like any athlete post). With no log it is a no-op success that creates
    nothing, in the shape of the blank-note no-op. A date later than ``now +
    14h`` (UTC, see ``_parse_workout_date``) is a 400 in every form of this
    endpoint, Finish with an explicit ``date`` included. Posts without
    ``date_only`` behave as before.

    Writes the log's ``status``, ``date`` and ``notes`` and nothing else. The
    athlete's sets are typed lines saved on blur by ``athlete_cell_write``; this
    endpoint is what the "Finish session" button posts, and it flips the log
    done (unless an explicit ``status`` says otherwise; a DONE log is never
    downgraded, see below) and stamps the date (today when none is given).

    ``notes`` is saved only when the key is present — a post that omits it
    (the offline queue's status-only replay, say) leaves the existing notes
    alone rather than blanking them.

    ``sets`` is IGNORED, whatever its shape: the structured Set-row logger that
    posted it was retired (#578 stage 4), and nothing here writes a
    ``LoggedSet`` any more. It is ignored rather than refused because the
    URL stays: an installed PWA can still be running the previous page's JS,
    or replaying an offline-queued save made before the deploy, and a 400
    would make that client drop the status and notes it posted alongside. The
    event ``LEGACY_SETS_IGNORED`` records how often that happens, so the
    tolerance can be removed when it stops.

    Scoped by ``_athlete_session_or_404`` — a foreign, archived, or unknown
    session is a flat 404, never a silent write. The body is fully validated
    *before* any write, so a bad request is a 400 that persists nothing; the
    write itself is idempotent (finishing twice updates the one log).
    """
    session = _athlete_session_or_404(request.user, pk)
    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return HttpResponseBadRequest("Malformed JSON.")
    if not isinstance(payload, dict):
        return HttpResponseBadRequest("Expected a JSON object.")

    # A bare ``{"notes": ...}`` is the session-note box saving itself (#524),
    # not "Finish session": with no explicit status it must leave the log as it
    # was (a new log is PENDING; a DONE one stays DONE via the sticky rule
    # below). Every other status-less post keeps defaulting to DONE.
    default_status = (
        SessionLog.Status.PENDING
        if "notes" in payload and "status" not in payload
        else SessionLog.Status.DONE
    )
    status = payload.get("status", default_status)
    if status not in (SessionLog.Status.PENDING, SessionLog.Status.DONE):
        return HttpResponseBadRequest("status must be 'pending' or 'done'.")

    # An explicit date is honored; a missing one defaults to today only when
    # *creating* the log — re-saving an existing log without a date keeps its
    # original date so finishing a session days later doesn't move the workout
    # (which would reorder recent-log grounding). ``explicit_date`` is None when
    # none was sent.
    explicit_date, date_error = _parse_workout_date(payload.get("date"))
    if date_error:
        return HttpResponseBadRequest(date_error)
    # ``date_only`` (#756) is the athlete's workout-date field changing: it moves
    # the existing log's date and nothing else (no status flip, notes untouched).
    date_only = payload.get("date_only")
    if date_only is not None and not isinstance(date_only, bool):
        return HttpResponseBadRequest("date_only must be a boolean.")
    if date_only and explicit_date is None:
        return HttpResponseBadRequest("date_only needs a date.")

    # Present => must be a string and is saved; absent => left untouched.
    has_notes = "notes" in payload
    notes = payload.get("notes")
    if has_notes and not isinstance(notes, str):
        return HttpResponseBadRequest("notes must be a string.")
    if has_notes and len(notes) > MAX_SESSION_NOTES:
        return HttpResponseBadRequest(
            f"Notes can be at most {MAX_SESSION_NOTES} characters."
        )

    has_legacy_sets = "sets" in payload
    legacy_sets = payload.get("sets")
    legacy_count = len(legacy_sets) if isinstance(legacy_sets, list) else 0
    plan = session.week.mesocycle.plan

    with transaction.atomic():
        # LOCK ORDER (#588) — every athlete write takes Plan before Session.
        # A restore or pre-locked cascade delete therefore finishes first; the
        # re-reads below then see a coherent surviving tree or fail cleanly.
        locked_plan = (
            Plan.objects.select_for_update(no_key=True).filter(pk=plan.pk).first()
        )
        if locked_plan is None:
            return HttpResponseNotFound("Unknown session")
        # Same lock `_upsert_parsed_set` takes, and it has to be BOTH sides to
        # work: an athlete who types into a cell and immediately taps Finish
        # can have the blur POST and this one both find no log and each try to
        # create one. Locking only the blur path would leave that race open, so
        # the second writer waits here and then finds the first's log. Since
        # #699 the database also guarantees one log per `(session, athlete)`
        # (`meso_sessionlog_one_per_athlete_session`); `create_for_pair`'s
        # IntegrityError fallback covers writers that don't take this lock
        # (admin, seed/demo).
        locked_session = (
            Session.objects.select_for_update(of=("self",))
            .filter(pk=session.pk)
            .first()
        )
        if locked_session is None:
            return HttpResponseNotFound("Unknown session")
        # The shared newest-log rule for one (session, athlete) pair — see
        # models.newest_session_logs for the ordering rationale, the full
        # list of reads that share it, and the reads that deliberately don't.
        log = newest_session_logs(session, request.user).first()
        if log is None:
            # A blank note on a session with no log (typed, then erased before
            # the debounce fired) has nothing to keep: saving it would create a
            # dated PENDING log with no sets and no notes, which nothing sweeps
            # and which skews last-trained and recent-log reads. The same goes
            # for the workout-date field changing before anything is logged
            # (#756): the page just holds the value and sends it with the first
            # cell write, so a date alone never mints a log.
            if date_only or (
                "notes" in payload and "status" not in payload and not notes.strip()
            ):
                return JsonResponse(
                    {
                        "ok": True,
                        "log": {
                            "id": None,
                            "status": SessionLog.Status.PENDING,
                            "date": None,
                            "notes": "",
                        },
                        "progress": presenters.athlete_set_progress(
                            session, request.user
                        ),
                        "sync_v": read_plan_sync(plan.pk),
                    }
                )
            log = SessionLog.objects.create_for_pair(session, request.user)
            created_log = True
        else:
            created_log = False
        # What the athlete's page and the coach's grid can SEE of this log
        # before the save (#709 PR 2): status, notes and date. ``last_activity_at``
        # moves on every post but is shown nowhere, so it never counts.
        shown_before = (log.status, log.notes, log.date)
        # session_completed analytics (#509): captured before this save changes
        # anything, so it describes the log's state walking in.
        was_done = log.status == SessionLog.Status.DONE
        # Status is STICKY once DONE (5b, settle.py): a posted "pending" never
        # downgrades a DONE log. A tab left open across the settle sweep (or an
        # offline-queued post replayed later) would otherwise post its stale
        # "pending" and silently undo the settle. Mirrors 5a's rule that a blur
        # never downgrades a DONE log (`_upsert_parsed_set`).
        if not date_only and not (
            status == SessionLog.Status.PENDING and log.status == SessionLog.Status.DONE
        ):
            log.status = status
        # Bump on every post, regardless of status — this endpoint is always a
        # real athlete action (unlike a cell blur, which fires on every focus
        # change whether or not anything changed), so there is no "untouched"
        # case to filter out here. The date-only form (#756) is the one
        # exception: re-posting the date the log already has is no action.
        if not date_only or log.date != explicit_date:
            log.last_activity_at = timezone.now()
        if explicit_date is not None:
            log.date = explicit_date
        elif log.date is None:
            # first save (or a log never dated) → stamp today
            log.date = timezone.localdate()
        # else: a re-save with no date keeps the existing workout date.
        # ``date_only`` touches the date alone: notes are not read from it.
        if has_notes and not date_only:
            log.notes = notes
        # Any post here (a start, a date, notes, Finish) makes the log the
        # athlete's, so a coach undo never reaps it (#719).
        log.opened_by_coach = False
        log.save()
        # Live-sync stamp (#709 PR 2): only when something visible changed (a
        # new log, a status flip, new notes, a new date). The page posts notes
        # on a debounce and Finish twice is idempotent, so an unconditional bump
        # would make every echo wake the other screen's poller for nothing.
        # Sync-only: ``modified`` orders the coach's working-plan redirect.
        # LOCK ORDER: the Plan row lock was taken first, at the top of this
        # block (#588), before the Session lock, so this UPDATE only re-enters
        # a lock already held.
        if created_log or shown_before != (log.status, log.notes, log.date):
            _bump_sync(plan)
        # Refresh the athlete's persisted 1RM for this session's lifts from their
        # *completed* logs. Run on every post, not only a done one: the estimate
        # is derived from DONE logs only, so a PENDING -> DONE flip changes its
        # input, and a post that leaves the status alone just recomputes the
        # same answer. (Status can't move DONE -> PENDING here — see the
        # sticky-status comment above — so this never clears an estimate a
        # downgrade just orphaned.) Recomputes from scratch.
        meso_one_rm.refresh_one_rms(
            request.user,
            [
                *session.trainable_cells(),
                *meso_one_rm.lifts_for_sets(
                    log.sets.select_related(
                        "exercise_slot", "prescription__exercise_slot"
                    )
                ),
            ],
            session.week.mesocycle.plan.unit,
        )
        # The stamp after this post's own bump, read in the same transaction.
        sync_v = read_plan_sync(plan.pk)
    if has_legacy_sets:
        track(
            EventName.LEGACY_SETS_IGNORED,
            actor=request.user,
            subject=log,
            count=legacy_count,
        )
    if not was_done and log.status == SessionLog.Status.DONE:
        track(EventName.SESSION_COMPLETED, actor=request.user, subject=log, via="log")
    # #441 P3-5: the results step auto-advances once the coach *completes* one of
    # their own self-link sessions. Gated on the step's own predicate so a
    # ``pending`` post — or a done log the coach makes as an athlete under
    # *another* coach — never skips the step. A no-op unless parked on results.
    meso_tour.advance_self_step_if_complete(request.user, "results")
    return JsonResponse(
        {
            "ok": True,
            "log": {
                "id": log.pk,
                "status": log.status,
                "date": log.date.isoformat() if log.date else None,
                "notes": log.notes,
            },
            "progress": presenters.athlete_set_progress(session, request.user),
            "sync_v": sync_v,
        }
    )


@login_required
@require_POST
def athlete_set_one_rm(request, pk):
    """Set or clear the athlete's *manual* 1RM for a lift in a session they own.

    The estimated 1RM was per-device localStorage (Phase 2b); this persists the
    athlete's typed value server-side as a ``source=manual`` ``AthleteOneRm`` so
    it syncs across devices and is visible to the coach. The body is
    ``{"prescription": <id>, "value": "140"}`` — a blank/absent ``value`` *clears*
    it back to the log-derived estimate. Scoped exactly like the log endpoint
    (``_athlete_session_or_404``): the prescription must live in a
    session the athlete owns, else a flat 404/400 — never a write to a foreign
    lift. A manual value overrides the log-derived estimate and survives later
    logs.
    """
    session = _athlete_session_or_404(request.user, pk)
    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return HttpResponseBadRequest("Malformed JSON.")
    if not isinstance(payload, dict):
        return HttpResponseBadRequest("Expected a JSON object.")

    presc_id = payload.get("prescription")
    prescriptions = {p.pk: p for p in session.trainable_cells()}
    # ``bool`` is an ``int`` subclass — reject it explicitly so ``true`` isn't an id.
    if (
        not isinstance(presc_id, int)
        or isinstance(presc_id, bool)
        or presc_id not in prescriptions
    ):
        return HttpResponseBadRequest("prescription must be one of this session's.")

    value, ok = meso_one_rm.clean_manual_value(payload.get("value"))
    if not ok:
        return HttpResponseBadRequest("value must be a positive number or blank.")

    plan = session.week.mesocycle.plan
    with transaction.atomic():
        # #709 PR 2: the 1RM shows on both screens (the athlete's helper, the
        # coach's badge), so this write advances the sync stamp. LOCK ORDER:
        # Plan first; nothing in ``set_manual_one_rm`` locks a Session or
        # Prescription, so the Plan -> Session -> Prescription order holds.
        # Bumped on every accepted call: telling "unchanged" apart would need
        # the manual row read first, and a clear re-derives from logs.
        Plan.objects.select_for_update(no_key=True).filter(pk=plan.pk).first()
        row = meso_one_rm.set_manual_one_rm(
            request.user, prescriptions[presc_id], value, plan.unit
        )
        _bump_sync(plan)
    return JsonResponse(
        {
            "ok": True,
            "one_rm": presenters._one_rm_label(row),
            "source": row.source if row is not None else "",
        }
    )


@login_required
@require_POST
def athlete_cell_write(request, pk):
    """Upsert one freeform sub-line cell the athlete authored (Phase 4a).

    The athlete's editable tracking stack beneath each exercise: body
    ``{"exercise_id": <int>, "line": <int>, "text": "<str>", "new"?: <bool>}``
    upserts the (exercise_slot × week × line) cell the coach's
    ``cell_line_write`` also addresses — but stamps it ``athlete_authored=True``
    and ``entered_by_coach=False`` so it is the athlete's own line, OUT of the
    coach's undo/redo snapshot machinery (a coach undo must never revert or
    hard-delete what the athlete entered; see ``history.py``).

    Mirrors ``athlete_log_session``'s discipline: athlete-scoped by
    ``_athlete_session_or_404`` (foreign/archived/unknown → flat 404), NO
    billing gate (the coach's over-limit freeze doesn't touch the athlete's own
    tracking), the body fully validated before any write (a bad request is a
    400 that persists nothing), and the write is an idempotent upsert. It
    records NO ``PlanAction``. ``line`` 0 is rejected (that's the coach's
    prescription line), as is ``line`` > ``MAX_CELL_LINE``; blank text clears
    the sub-line in place.

    An optional ``date`` (ISO, #756) is the workout date the log is CREATED
    with: used only when this write creates the log, ignored when one exists,
    and ignored (never a 400: the line is saved, the log dated today) when
    malformed, later than ``now + 14h`` UTC or before 2000. A
    set written to a BACKDATED log (``SessionLog.is_backdated``) still counts
    in the records book but returns no ``new_records``: it is not news.

    A coach's cue (``athlete_authored=False``, non-blank) is read-only (#524):
    a post that CHANGES its text is refused with a 422 ``code: "coach_line"``
    and nothing is written; an unchanged post is a 200 no-op, and a blank
    coach line is free for the athlete to claim.

    ``new: true`` says the client believed the line empty. If it holds
    different text by now — a coach cue or a set the coach logged, either way
    not the athlete's to overwrite blind — the write lands on the next free
    line instead and the response carries ``relocated_from`` and the
    exercise's fresh ``exercise_lines``. The relocation exists so text is never
    lost; the optional ``token`` (1-64 chars, only with ``new: true``) makes it
    safe to replay: a repeat of a write that already landed is matched by its
    token and answered with that cell, writing nothing, rather than relocating
    again onto a second line. A post without ``new`` (an older page,
    a queued write) keeps the old meaning: a cue is refused, and a coach SET
    line is an ordinary edit. That edit claims the line
    (``entered_by_coach=False``) and re-derives its set from the athlete's
    text; an unchanged post of a coach set line claims nothing but still runs
    the writer (the un-skip repair). Every 422 carries ``code`` and
    ``exercise_lines``.
    """
    # A write queued offline by another account (#527). localStorage outlasts
    # a logout, so a page left open for athlete A can flush A's queued lines
    # after athlete B signs in on another tab — under B's session cookie. The
    # scoping below would 404 them, and the client drops a refused line. Say
    # "wrong account" instead, which the client keeps queued for its owner.
    # Decided from the body alone, so it says nothing about the session.
    if _sent_by_another_account(request):
        return JsonResponse(
            {"ok": False, "error": "This write belongs to another account."},
            status=409,
        )
    session = _athlete_session_or_404(request.user, pk)
    plan = session.week.mesocycle.plan
    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return HttpResponseBadRequest("Malformed JSON.")
    if not isinstance(payload, dict):
        return HttpResponseBadRequest("Expected a JSON object.")

    # ``bool`` is an ``int`` subclass — reject it so ``true`` isn't an id/line.
    exercise_id = payload.get("exercise_id")
    if not isinstance(exercise_id, int) or isinstance(exercise_id, bool):
        return HttpResponseBadRequest("exercise_id must be an integer.")
    # The exercise's line-0 cell must live in THIS session (parity with
    # ``athlete_set_one_rm``): a foreign id — even a valid one — is a 400.
    line_zero = {p.pk: p for p in session.cells()}
    if exercise_id not in line_zero:
        return HttpResponseBadRequest("exercise_id must be one of this session's.")
    slot = line_zero[exercise_id].exercise_slot

    line = payload.get("line")
    if (
        not isinstance(line, int)
        or isinstance(line, bool)
        or not 1 <= line <= MAX_CELL_LINE
    ):
        return HttpResponseBadRequest(
            f"line must be an integer between 1 and {MAX_CELL_LINE}."
        )

    text = payload.get("text")
    if not isinstance(text, str):
        return HttpResponseBadRequest("text must be a string.")
    if len(text) > PATCHABLE_FIELDS["text"]:
        return HttpResponseBadRequest("text is too long.")
    new_line = payload.get("new")
    if new_line is not None and not isinstance(new_line, bool):
        return HttpResponseBadRequest("new must be a boolean.")
    token = payload.get("token")
    if token is not None and (not isinstance(token, str) or not 1 <= len(token) <= 64):
        return HttpResponseBadRequest("token must be a string of 1 to 64 characters.")
    # #756: the page's workout-date field, used ONLY when this write creates
    # the log; an existing log keeps its own date (a stale page must never move
    # it). A bad date (malformed, future, before 2000) is IGNORED, never a 400:
    # the athlete's typed line must not be refused over a date control (the
    # field's ``max`` does not stop a typed future date, and a device with a
    # wrong clock would have every line refused). The log is then dated today
    # as before, and the response's ``log_date`` says which date was kept. A
    # client that sends none (an older page, a queued write) gets today too.
    log_date, _ignored = _parse_workout_date(payload.get("date"))

    # #571: whether the connection came out of the block below poisoned — a
    # savepoint's OWN rollback failed (dropped connection, a pgbouncer
    # `server_lifetime` cycle, a mid-request DB restart), which is the one
    # way `_upsert_parsed_set`'s tolerance guarantee (its docstring's "a DB
    # failure here rolls back only the upsert") stops holding. Read INSIDE
    # the `with` block, never after: `Atomic.__exit__` clears
    # `connection.needs_rollback` on its own way out, so a check placed after
    # the block always reads a freshly-cleared flag and never catches this.
    poisoned = False
    with transaction.atomic():
        # LOCK ORDER (#562) — the Plan row FIRST, above the Session lock below.
        # The app-wide order is written down in ``docs/meso/decisions.md``
        # ("Row-lock order"): Plan, then Session, then their children.
        #
        # This path already took both of those locks; it took them in the
        # wrong order. `_touch_plan` further down UPDATEs the Plan row — an
        # implicit exclusive row lock — so a blur that changed anything held
        # Session-then-Plan, while `api_plan_undo`/`api_plan_redo` hold Plan
        # (`select_for_update`) and then UPDATE every snapshotted Session row
        # from inside `restore_plan_snapshot`. An athlete blur overlapping a
        # coach undo on the same plan closed that cycle, and Postgres aborted
        # one side: either the athlete's set or the coach's undo 500'd.
        #
        # `no_key=True` deliberately. FOR NO KEY UPDATE is the exact strength
        # `_touch_plan`'s own UPDATE takes, so this adds no strength the path
        # didn't already need; it still conflicts with the undo/redo
        # endpoints' FOR NO KEY UPDATE, which is what makes the two genuinely
        # exclude each other; and it does NOT conflict with the FOR KEY SHARE
        # a concurrent insert of some other Plan child takes on its deferred
        # FK at commit time — the trap #560 hit on a user row.
        #
        # Taken UNCONDITIONALLY, including on the `untouched_coach_line` no-op
        # path that never reaches `_touch_plan`. Deciding whether to lock would
        # mean reading the cell first, and the Session lock has to sit above
        # that read (next comment) — so the real choice is a Plan lock on
        # every blur, or Session-before-Plan on some of them, and the order is
        # what matters.
        #
        # Be honest about the cost, which is latency on EVERY blur and not just
        # on the ones that write: the template posts here on every focus change,
        # most of those change nothing, and each now waits for any coach
        # transaction holding this plan's row — including a designer save, whose
        # Plan lock spans `serialize_plan_snapshot`'s whole-plan JSON build
        # (`record_plan_action`). Lines replayed from the offline write-ahead
        # queue (#529) queue behind the same lock. Accepted: a plan is one
        # athlete's, so the wait is against their own coach editing that very
        # plan, and the alternative is a deadlock that 500s one of them.
        locked_plan = (
            Plan.objects.select_for_update(no_key=True).filter(pk=plan.pk).first()
        )
        # Serialize the WHOLE write on the session row, before anything is read.
        #
        # Two overlapping blurs could each see no SessionLog and both try to
        # create one. This lock makes the second wait and find the first's log;
        # since #699 `meso_sessionlog_one_per_athlete_session` also guarantees
        # one log per `(session, athlete)` and `create_for_pair` adopts the
        # winner's row if a writer without this lock gets there first.
        #
        # The lock has to sit ABOVE the `previous_text` read, not inside the
        # upsert: two writes for the same sub-line (two tabs, an offline retry)
        # could otherwise both read the old text, and the later one would judge
        # the row the earlier one just created against stale text, find nothing
        # of "its own" to replace, and append a duplicate. The client-side
        # promise chain orders one page's saves; only this orders the server.
        #
        # A no-op on SQLite (which serializes writers anyway), real on Postgres.
        Session.objects.select_for_update(of=("self",)).filter(pk=session.pk).first()
        # The token is a handle for the line a new-line write created (#709).
        # That write may have relocated and committed with its response lost, and
        # posting it again must not relocate AGAIN and put the same text on two
        # lines. A later save that changes the text clears the token, so a match
        # means "this is the line that write made, still holding what it wrote".
        # Three outcomes, decided before the collision logic:
        #   (a) same text: a replay, nothing is written (`untouched_coach_line`
        #       is what turns every write off below);
        #   (b) new text and the line is still the athlete's own: the page is
        #       editing the line it just made, so it is an ordinary edit of THAT
        #       line, with no relocation;
        #   (c) the line has changed hands since: the normal new-line flow.
        # A blank write is never a new line (nothing to place), so it never
        # relocates and carries no token.
        new_intent = new_line is True and bool(text.strip())
        prior = None
        if new_intent and token:
            prior = Prescription.objects.filter(
                exercise_slot=slot, week=session.week, client_token=token
            ).first()
        replayed = prior if prior is not None and prior.text == text else None
        edit_prior = prior is not None and replayed is None and prior.is_athlete_entered
        relocated_from = None
        # Only a prior this write may use bypasses the collision rules below. A
        # token found on a line that changed hands (case c) is ignored, so the
        # write meets the line exactly as a token-less one would.
        usable_prior = prior is not None and (replayed is not None or edit_prior)
        if usable_prior:
            cell, created_cell = prior, False
            if prior.line != line:
                relocated_from = line
            line = prior.line
        else:
            cell, created_cell = Prescription.objects.get_or_create(
                exercise_slot=slot, week=session.week, line=line
            )
        # A coach's cue is read-only to the athlete (#524): it renders after
        # their sets, and a changed write to it would overwrite the coach's
        # words and flip the line to athlete-authored. Refuse it BEFORE any
        # write — `get_or_create` didn't create the row, so nothing has
        # changed, and `_touch_plan` / the save / the upsert below never run.
        # An unchanged post is the `untouched_coach_line` no-op further down,
        # and a BLANK coach line has no words to protect, so it stays free
        # for the athlete to claim.
        #
        # 422, NOT 409, on purpose. The client (the deployed JS and the new
        # one) reads 403/409 as "wrong account" (`isWrongAccount`) and keeps
        # the write queued to retry forever; any other non-retryable 4xx is a
        # permanent refusal that drops the outbox entry and says "couldn't
        # save". This is the latter. Do not tidy it to 409.
        # A new-line write onto a coach CUE that reads the same also relocates:
        # the athlete's performed set must not be swallowed by a cue that
        # happens to say the same thing. An identical coach SET line is left
        # alone — that is one performance logged twice, and one set is right.
        identical_cue = new_intent and not cell.athlete_authored and cell.text == text
        if (
            not usable_prior
            and not created_cell
            and cell.text.strip()
            and (cell.text != text or identical_cue)
        ):
            if new_intent:
                # The page believed this line empty and it is not — the coach
                # (a cue, or a set they logged) got there first. Never
                # overwrite; land on the next free line (#709).
                later = {
                    c.line: c.text
                    for c in Prescription.objects.filter(
                        exercise_slot=slot, week=session.week, line__gt=line
                    )
                }
                free = next(
                    (
                        n
                        for n in range(line + 1, MAX_CELL_LINE + 1)
                        if not later.get(n, "").strip()
                    ),
                    None,
                )
                if free is None:
                    return JsonResponse(
                        {
                            "ok": False,
                            "error": "There is no free line left on this exercise.",
                            "code": "no_free_line",
                            "exercise_lines": presenters.athlete_exercise_lines(
                                session, request.user, line_zero[exercise_id]
                            ),
                            # #709 PR 2: read inside the transaction (see the
                            # 200 path); the page ranks this fresh stack by it.
                            "sync_v": read_plan_sync(plan.pk),
                        },
                        status=422,
                    )
                relocated_from = line
                line = free
                cell, created_cell = Prescription.objects.get_or_create(
                    exercise_slot=slot, week=session.week, line=line
                )
            elif not cell.athlete_authored:
                return JsonResponse(
                    {
                        "ok": False,
                        "error": (
                            "That line is your coach’s note and can’t be changed. "
                            "Add your set on a new line."
                        ),
                        "code": "coach_line",
                        "exercise_lines": presenters.athlete_exercise_lines(
                            session, request.user, line_zero[exercise_id]
                        ),
                        "sync_v": read_plan_sync(plan.pk),
                    },
                    status=422,
                )
            # else: the athlete's own line, or a set the coach logged for them —
            # the athlete's edit wins, and claims the line below.
        # The template posts on EVERY blur, so most requests carry text nobody
        # touched — including the coach's own cues, which the athlete can focus
        # and leave. Claiming authorship of those was doing real damage:
        #
        #   * a cue that happens to read like a set (`225 x 5`) became
        #     athlete-authored and parsed into a pending LoggedSet and a PR for
        #     a performance the athlete never did;
        #   * a REWRITTEN line's set went back into hiding, because
        #     `HIDDEN_PARSED_SET` keys on this flag — invisible everywhere while
        #     still counting, and the delete below would then destroy it.
        #
        # Authorship follows actual authorship: a blur that changes nothing on a
        # line the athlete doesn't own is a no-op, full stop. A genuine edit
        # still claims the line (and re-parses it) as before.
        # What this line was DISPLAYING before this write. The upsert needs it to
        # tell its own rows — the ones this line was showing — from history
        # left behind when a coach rewrote the line.
        previous_text = "" if created_cell else cell.text
        untouched_coach_line = replayed is not None or (
            not created_cell and not cell.athlete_authored and cell.text == text
        )
        # An unchanged post of a set the coach logged is not a claim — the
        # athlete only focused and left — but the writer still runs below, so
        # the un-skip repair keeps working without the line changing hands.
        unchanged_coach_set = (
            not created_cell and cell.is_coach_set and cell.text == text
        )
        if not untouched_coach_line and not unchanged_coach_set:
            cell.text = text
            cell.athlete_authored = True
            cell.entered_by_coach = False
            # Cleared only when the text actually changes, so an unchanged
            # repair re-post (the un-skip repair) can't strip the handle a
            # replay still needs.
            if new_intent and token:
                cell.client_token = token
                # A token found on a line that changed hands (case c) stays
                # with this write, never with both lines.
                if prior is not None and prior.pk != cell.pk:
                    Prescription.objects.filter(pk=prior.pk).update(client_token="")
            elif text != previous_text:
                cell.client_token = ""
            cell.save(
                update_fields=[
                    "text",
                    "athlete_authored",
                    "entered_by_coach",
                    "client_token",
                ]
            )
            # LOCK ORDER — load-bearing, and since #562 satisfied STRUCTURALLY:
            # the Plan row is already held from the top of this block, so this
            # call is only the `modified` bump, not the acquisition.
            #
            # The requirement it used to carry on its own: `_upsert_parsed_set`
            # below locks the line-0 Prescription (its re-read is
            # `select_for_update`), and Plan MUST be held first, because
            # `prescription_skip` locks Plan (`record_plan_action`,
            # history.py) then that same Prescription (`cell.save`). A coach
            # skip racing an athlete blur on the same row deadlocks on Postgres
            # if the two disagree on order. (This is exactly what a review
            # round got wrong: `prescription_skip` is Plan→Prescription, not
            # the reverse.) That still holds — it is simply no longer this
            # line's job to establish it, and moving the Prescription lock
            # ahead of the Plan lock at the top of the block is what would now
            # break it.
            _touch_plan(plan)
        # Parse-at-commit (5a): derive a silent, structured LoggedSet from the
        # text just committed above. Defensively wrapped inside the helper — a
        # parse/upsert problem is logged and swallowed, never surfaced here.
        # The return is the optimistic-PR-toast payload (§7) — empty on any
        # failure, never raises.
        # The sets this line derives BEFORE the upsert, for the activity bump
        # below (5b) — a set can change while the text doesn't.
        sets_before = (
            None if untouched_coach_line else _line_sets(session, request.user, cell)
        )
        new_records = (
            []
            if untouched_coach_line
            else _upsert_parsed_set(
                session,
                request.user,
                line_zero[exercise_id],
                cell,
                previous_text=previous_text,
                unit=locked_plan.unit,
                log_date=log_date,
            )
        )
        # Bump `last_activity_at` (5b, settle.py) — but ONLY on a real edit.
        # The template posts on EVERY blur, so most requests change nothing,
        # and bumping on those would keep an abandoned session from ever going
        # quiet long enough to settle. A real edit is either new text, or the
        # same text now deriving different sets: a line typed while its row was
        # skipped saves no set, and once the coach un-skips the row, re-blurring
        # that unchanged text creates one. Values are compared, not pks — the
        # upsert recreates the row even on an unchanged re-blur.
        #
        # A queryset UPDATE, not `log.save()`: there may be no log at all (a
        # note blur that never wanted a set). It runs outside
        # `_upsert_parsed_set`'s savepoint, so a swallowed upsert failure can't
        # roll it back. Status doesn't matter — the sweep only reads the field
        # on PENDING logs.
        #
        # #571 GUARD (shape 1): `not connection.needs_rollback` sits FIRST in
        # the `and` chain, ahead of everything else, so a poisoned connection
        # short-circuits the whole condition before either `_line_sets(...)`
        # (a query) or the `.update()` below ever runs. Both are queries, and
        # Django refuses to run a query against a connection it has marked
        # for rollback — it raises `TransactionManagementError` instead,
        # which would escape this view as a 500 AND take the outer atomic's
        # already-committed `cell.save()` down with it. Skipping the activity
        # bump here costs nothing but best-effort telemetry; whether the
        # response can still honestly say "ok" is decided by the CAPTURE
        # below, once the block is done.
        if (
            not connection.needs_rollback
            and not untouched_coach_line
            and (
                text != previous_text
                or _line_sets(session, request.user, cell) != sets_before
            )
        ):
            # A real athlete edit also makes the log theirs (#719).
            SessionLog.objects.filter(session=session, athlete=request.user).update(
                last_activity_at=timezone.now(), opened_by_coach=False
            )
            # #709 PR 2: the un-skip repair (unchanged text, a set derived now)
            # skips `_touch_plan` above but changes the count and the line's
            # warning, so the stamp must move or another tab never sees it.
            # A second bump on a real text edit costs one UPDATE and is
            # harmless; the Plan row is already locked at the top of the block.
            if text == previous_text:
                _bump_sync(plan)
        # #709 PR 2: the stamp after this write's own bump, read inside the
        # transaction so it is at least that bump and never reflects a commit
        # newer than the cell this answer carries (#718). A query, so it is
        # skipped on a poisoned connection exactly like the two above; the
        # poisoned branch below answers 503 and never uses it.
        sync_v = None if connection.needs_rollback else read_plan_sync(plan.pk)
        # #571 CAPTURE (shape 2): the LAST statement in the block, deliberately
        # — a plain attribute read, not a query, so it's safe to run even
        # against a poisoned connection. `Atomic.__exit__` clears
        # `connection.needs_rollback` on its own way out (that's what lets a
        # savepoint's failed rollback be absorbed one level up in the first
        # place), so a check placed AFTER the `with` block always reads an
        # already-cleared flag and would never see this. If the connection is
        # genuinely dead rather than merely marked, the block's own exit can
        # raise here instead — a 500, which is honest in the same direction:
        # the client treats any 5xx as "kept, not lost" (see the return
        # below) and retries.
        poisoned = connection.needs_rollback
    if poisoned:
        # #571: never claim a save the database didn't keep. `needs_rollback`
        # surviving to here means the block above rolled back SILENTLY on
        # exit, with nothing raised to say so — `cell.save()` and any parsed
        # `LoggedSet` are gone (the issue's shape 2), so answering `ok: True`
        # would tell the athlete a write happened that the database doesn't
        # have.
        #
        # 503, not a 4xx. `meso_athlete.js`'s `isRetryableStatus` treats
        # `status >= 500` (plus 408/429) as outcome `"kept"` — the server
        # failed, not the write — and leaves the line's outbox entry in
        # place with `entry.savedText` cleared, so the next blur reposts it.
        # A 4xx reads as `"rejected"`: dropped from the outbox and never
        # retried, which is exactly wrong for a write the database never
        # actually kept. Do not "tidy" this into a 400 later.
        return JsonResponse(
            {"ok": False, "error": "Could not confirm the save. Please try again."},
            status=503,
        )
    # Read once, reported twice — the tint and the reason behind it have to be
    # the SAME answer, and deriving them separately would mean two reads of a
    # moment that can move between them.
    warn_reason = _cell_warn_reason_or_blank(
        cell, line_zero[exercise_id], session=session, athlete=request.user
    )
    extra = {}
    if relocated_from is not None:
        # The line the page typed into is not where the text landed: send the
        # whole stack so it can redraw without a reload (#709).
        extra = {
            "relocated_from": relocated_from,
            "exercise_lines": presenters.athlete_exercise_lines(
                session, request.user, line_zero[exercise_id]
            ),
        }
    return JsonResponse(
        {
            "ok": True,
            **extra,
            "sync_v": sync_v,
            # The log's workout date after this write (#756), None when no log
            # exists: the page learns that its first line created the log, and
            # which date an already-existing log kept (the posted one is only
            # ever used to create it).
            "log_date": _session_log_payload(session, request.user)["date"],
            "cell": {
                "id": cell.pk,
                "exercise_slot_id": slot.pk,
                "week_id": session.week_id,
                "line": cell.line,
                "text": cell.text,
                "entered_by_coach": cell.entered_by_coach,
                # Derive-on-read warn (5a, plan §8) — re-classified from the
                # just-committed text so a re-blur that fixes a fat-fingered
                # set attempt clears the warning without a page reload.
                # `loggable` carries the one reason the TEXT can't reveal: a
                # skipped row accepts no sets, so set-shaped text on a stale
                # page is saved but never logged, and saying nothing would let
                # the athlete believe it counted.
                # Same rule the presenter applies, so the tint can't clear
                # here only to come back on reload. `loggable` carries the one
                # reason the text can't reveal: a skipped row accepts no sets.
                #
                # #567/#568 P1-D: computed HERE, OUTSIDE the atomic block
                # above — not inside it, and not under a savepoint of its own.
                # An earlier version of the #568 fix did both, reasoning by
                # analogy with `_upsert_parsed_set`'s own "load-bearing, not
                # decorative" nested atomic; that reasoning does not transfer
                # to this read, and doing it anyway was actively dangerous.
                # See `_cell_warn_reason_or_blank`'s own docstring for why.
                "warn": bool(warn_reason),
                # ...and WHY it's tinted (#572). The client re-posts a warned
                # line whose text hasn't changed — the repair for set-shaped
                # text typed while the row was skipped — and that same rule,
                # fired for a line tinted only because its set is on the day
                # the coach moved this exercise FROM, minted a SECOND
                # LoggedSet for one performance. A bare boolean cannot tell
                # the two apart, so the reason rides alongside it; see
                # `sub_line_warn_reason`.
                "warn_reason": warn_reason,
            },
            # Optimistic PR toast (5a, plan §7): any lift this parsed set just
            # beat the athlete's current LIVE best on — off the *live*
            # (PENDING-inclusive) read, so it can fire before the session ever
            # reaches DONE. Can occasionally be a false alarm if the set is
            # later corrected — the accepted trade for in-the-moment feedback
            # (5b settles it).
            "new_records": [serialize_new_record(r) for r in new_records],
            # The header's "N of M sets logged", recounted from the database
            # after this write — the same count the coach's results read.
            "progress": presenters.athlete_set_progress(session, request.user),
        }
    )


def _sent_by_another_account(request):
    """Whether a cell write names an ``owner`` other than the signed-in user.

    The athlete logger stamps its queued writes with the account that typed
    them (``log_data.owner``). A write without one (an older page) is never
    treated as foreign.
    """
    try:
        owner = json.loads(request.body or "{}").get("owner")
    except (ValueError, AttributeError):
        return False
    return isinstance(owner, str) and owner != "" and owner != str(request.user.pk)


def _line_sets(session, athlete, cell):
    """Every ``LoggedSet`` ``cell`` derives for this athlete, as comparable values.

    ``athlete_cell_write`` snapshots this around the upsert to tell a blur that
    changed the athlete's logged data from one that didn't (5b's activity bump).
    """
    return sorted(
        LoggedSet.objects.filter(
            session_log__session=session,
            session_log__athlete=athlete,
            source_line=cell,
        ).values_list(
            "session_log_id", "prescription_id", "set_number", "reps", "load", "rpe"
        )
    )


def _upsert_parsed_set(
    session,
    athlete,
    line_zero_cell,
    cell,
    *,
    previous_text="",
    unit=None,
    by_coach=False,
    log_date=None,
):
    """Parse ``cell``'s just-committed text and upsert its derivative ``LoggedSet``.

    Parse-at-commit (5a, docs/meso/parse-at-commit-plan.md §5): the freeform
    sub-line stays the athlete's source of truth; this derives a silent,
    machine-readable ``LoggedSet`` alongside it, scoped to ``(session_log,
    source_line=cell)`` so a re-blur deletes-then-recreates rather than
    appending. A blank/unparseable/skip/swap/note/duration cell just runs the
    delete — mirroring "blank clears the cell".

    A blur is a draft, not a completion: a newly created ``SessionLog`` is
    left at its default ``PENDING`` status, and an existing log's status is
    never touched here, so a DONE log is never downgraded.

    ``log_date`` (#756) is the workout date a NEW log is created with (None =
    today). It is only read when this call creates the log; an existing log
    keeps its date.

    Returns the list of ``personal_records.NewRecord``s this upsert unlocks
    (§7) — computed off the same, now-PENDING-inclusive ``new_records_in``
    the coach's results read, so a blur can surface an optimistic 🎉 on the
    line that earned it, without waiting for DONE. Always
    ``[]`` when nothing beat the live best, when the guard below caught an
    error, or when the log is BACKDATED (#756): a set entered for a day that was
    already over everywhere still counts in the records book with its real
    date, but it is not news, so it fires no toast.

    **Tolerance guard (non-negotiable):** ``cell.save`` already committed the
    raw text before this runs. The entire parse+upsert (including the
    new-records read) is wrapped so ANY unexpected error is logged and
    swallowed — the athlete's text is never lost and the response never turns
    into a 4xx/5xx over a parse problem. ``parse_performed`` is itself total
    (never raises), so this is belt-and-suspenders against everything else in
    the upsert (DB errors, future parser changes, etc).

    The inner ``transaction.atomic()`` is **load-bearing, not decorative**.
    This runs inside the caller's atomic block, and a *database* error marks
    the whole transaction ``needs_rollback`` — merely catching it would NOT
    save us: the outer block would still roll back on exit and take the
    already-committed ``cell.save`` with it, losing the athlete's text (the
    exact thing this guard exists to prevent). The nested block is a
    savepoint, so a DB failure here rolls back only the upsert and leaves the
    cell write intact.
    """
    if unit is None:
        unit = session.week.mesocycle.plan.unit
    new_records = []
    try:
        with transaction.atomic():  # savepoint — see the docstring
            # This guard runs BEFORE anything is read or written. Placed after
            # the log lookup it still prevented the set, but the log had already
            # been created — leaving the empty PENDING row that reads as
            # activity everywhere (see `_reap_empty_pending_log`).
            #
            # Re-read the line-0 cell UNDER A ROW LOCK, and do it BEFORE the
            # skip bail below. `line_zero` was built before the transaction, and
            # the session lock doesn't help — `prescription_skip` never touches
            # the session row. Locking the Prescription makes that UPDATE wait.
            # `Prescription.Meta.ordering` joins ExerciseSlot, so `OF SELF`
            # prevents this lock from taking that earlier row too (#611). Its
            # plain strength is deliberately unchanged here: this part of #611
            # scopes only the joined-row fix, alongside #584's Prescription
            # coordination.
            #
            # Order matters as much as the lock: with the bail reading the stale
            # instance first, a skip landing mid-blur only turned `wants_set`
            # off, and execution still fell through to the delete — losing an
            # already-logged performance on an unchanged stale blur, which is
            # precisely the data loss the bail exists to prevent.
            fresh_line_zero = (
                Prescription.objects.select_for_update(of=("self",))
                .filter(pk=line_zero_cell.pk)
                .first()
            )
            if fresh_line_zero is None:
                # The row is gone (a history restore hard-deletes a stray cell).
                # Falling back to the stale instance wrote its dead pk as the
                # new set's FK; PostgreSQL defers that constraint to COMMIT, so
                # the violation surfaced in the OUTER transaction — past this
                # savepoint AND past the guard below — taking the athlete's
                # just-saved text down with it and returning a 500. There is no
                # prescription left to log against, and the text is already
                # saved either way.
                return []
            line_zero_cell = fresh_line_zero

            # A skipped row is READ-ONLY to this path, not just un-writable.
            # Declining to MINT a set isn't enough — letting the delete run
            # turned "coach skips a row" plus "the athlete's open page fires one
            # more blur" into data loss, contradicting `prescription_skip`,
            # which deliberately preserves work the athlete already did. Bail
            # before touching anything; the cell's text is saved either way.
            #
            # ``by_coach`` (#709) marks a COACH action: a grid write, an
            # undo/redo re-derive, or the un-skip re-derive (#717). On a skipped
            # row that is the coach's own entry changing (the coach set line
            # they typed, blanked, flipped to a cue or undid), not a stale
            # page's blur, so the delete below still runs for the rows the line
            # was showing, and nothing new is created. Otherwise the old set
            # would survive and keep counting once the row is un-skipped. A
            # coach action also deletes only coach-entered rows, and reaps only
            # a log its own set opened (#719).
            if line_zero_cell.skipped and not by_coach:
                return []

            parsed = parse_performed(cell.text)
            # A cue (``athlete_authored`` False) derives no set (#709): the
            # coach's plan text can read like a set and still isn't one.
            wants_set = bool(
                not line_zero_cell.skipped
                and cell.athlete_authored
                and parsed
                and parsed.get("kind") == "set"
                and (parsed.get("reps") or parsed.get("load"))
            )

            # The shared newest-log rule — see models.newest_session_logs.
            log = newest_session_logs(session, athlete).first()
            if log is None:
                # Parse BEFORE creating. Creating up front meant a no-op blur —
                # tapping "add a line" and leaving it empty — persisted a dated
                # PENDING log with no sets, and `_scroll_hint`,
                # `_athlete_default_plan_id` and `serialize_recent_logs` all
                # read ANY SessionLog as activity. So an idle UI gesture moved
                # the athlete's last-trained week and polluted recent-log
                # grounding. With no log there is also nothing to delete, so
                # nothing to do at all.
                if not wants_set:
                    return []
                # Stamp the date like `athlete_log_session` does, even for a
                # pending draft. Left NULL, these logs sort BEFORE real dates
                # under Postgres's `-date` (NULLs first in DESC), so an old
                # parsed draft would pose as the newest log in recent-log
                # grounding, and record provenance would lose its workout date.
                log = SessionLog.objects.create_for_pair(
                    session,
                    athlete,
                    date=log_date or timezone.localdate(),
                    # A coach action created it: it holds no set a coach action could
                    # ever delete, and the athlete's next edit clears the flag.
                    opened_by_coach=bool(by_coach),
                )

            # Replace only the rows THIS LINE WAS SHOWING. A set the line no
            # longer displays (a coach rewrote the line) is now
            # read-only history on the athlete's page — editing this line to a
            # note, a blank, or a different set must not erase a performance
            # they already earned. Judged against `previous_text`, not the text
            # just saved: under the NEW text a normal re-blur's own row looks
            # unrelated too, and sparing it would append instead of replace.
            #
            # Scoped to `line_zero_cell` as well as `source_line` (#570 round
            # 3). Every row this path creates carries BOTH — same slot, same
            # blur — so the prescription filter costs nothing in the ordinary
            # case, and it closes one that isn't ordinary: a row pointing at
            # this sub-line while belonging to a DIFFERENT exercise is
            # incoherent data, and deleting it here charged the athlete for
            # that. `taken` below is scoped to this prescription, so such a
            # row's freed number says nothing about where the replacement can
            # go — the delete could succeed while the create had nowhere to
            # land, which is a performed set destroyed outright. Sparing it
            # instead is the same call the retired structured logger's
            # replace-delete made with its trainable/hidden skips: a row this
            # path cannot account for is history, not draft state.
            #
            # A coach action (#719) replaces only a row the COACH entered: it
            # never deletes or replaces a set the athlete entered, which
            # includes a pre-#709 reclaim's survivor and a set whose line the
            # athlete's stale page blanked while the row was skipped.
            mine_qs = log.sets.filter(source_line=cell, prescription=line_zero_cell)
            if by_coach:
                mine_qs = mine_qs.filter(entered_by_coach=True)
            mine = [
                row
                for row in mine_qs
                if parsing.performed_text_shows(
                    previous_text, reps=row.reps, load=row.load, rpe=row.rpe
                )
            ]
            # The numbers those rows are about to free. Load-bearing for the
            # bounded walk below (#570 round 2): a row left ABOVE the ceiling
            # by the old unbounded walk frees a number outside the range
            # `_first_free_set_number` scans, so that helper answers "nothing
            # free" while this line's own slot is sitting right there — and
            # declining to create then DELETES a performed set and puts
            # nothing back, which is worse than the out-of-range row it was
            # trying to avoid. Captured before the delete, since afterwards
            # there is nothing left to ask.
            freed_numbers = sorted({row.set_number for row in mine})
            # What this cell held before, so an unchanged re-blur can be told
            # apart from a real edit (see the toast filter below).
            previous = mine[0] if mine else None
            previous_values = (
                (previous.reps, previous.load, previous.rpe) if previous else None
            )
            log.sets.filter(pk__in=[row.pk for row in mine]).delete()

            created = None
            unchanged = False
            # set_logged analytics (#509): only the CREATE branch below mints a
            # genuinely new set, and only when this line wasn't already
            # showing one of its own — an unchanged re-blur or a value edit
            # both delete-then-recreate an EXISTING performance, not a new one.
            is_new_set = False
            if wants_set:
                values = {
                    # NOT `parsed["reps"]` — a set's right-hand side lands in
                    # one of four keys, and reading only `reps` blanked every
                    # range (`225 x 5-8`), timed set (`225 x 30s`) and AMRAP,
                    # rendering them `— @ 225` in coach results.
                    "reps": performed_reps_text(parsed),
                    "load": str(parsed.get("load", "")),
                    "rpe": str(parsed.get("rpe", "")),
                }
                # Bound the fields to the column length. A
                # parsed value longer than the column raises on Postgres, and
                # since we're inside the savepoint the guard would swallow it
                # and roll the DELETE back too — leaving the OLD set counting
                # while the response cheerfully reported warn=false.
                #
                # Same constant `cell_warn_reason` tests (`too-long`), deliberately:
                # storing nothing is fine, but the cell has to SAY so, and the
                # two would be free to drift if each had its own limit.
                if all(
                    len(value) <= parsing.MAX_LOGGED_FIELD for value in values.values()
                ):
                    # The sub-line's own position, NOT a constant 1. Every
                    # parsed row landing on set 1 was invisible while they
                    # stayed suppressed, but structured surfaces collapse by
                    # (prescription, set_number) — so once a rewrite made them
                    # visible, two tracking lines showed and reposted as one
                    # set, and results labelled both "set 1".
                    #
                    # ...but the line's number can already be taken, by history
                    # this same line left behind: a set whose line was rewritten is
                    # preserved, and a new set typed on that line would otherwise
                    # collide with it, and collapse the moment a second rewrite
                    # made both visible. Fall through to the next free number. The
                    # rows being replaced are already deleted above, so an
                    # ordinary re-blur finds its own number free and keeps it
                    # (idempotent).
                    # Restoring a rewritten line to what it originally said is
                    # not a new performance. `mine` is empty in that case — the
                    # old row survived the rewrite, so `previous_text` (the
                    # coach's cue) no longer describes it — and creating would
                    # leave two identical rows on one source line, BOTH hidden
                    # by the restored text and both counted, overstating the
                    # workout with nothing on screen to show for it. Reuse the
                    # row.
                    #
                    # Scoped by ``prescription`` as well as ``source_line``
                    # (#577), matching the ``mine`` delete above — unchanged by
                    # #578 C1. A row whose ``prescription`` went NULL (a purge
                    # hard-deleted its line-0 cell) still matches
                    # ``source_line=cell``, but this filter refuses to adopt
                    # it, same as before: it falls through to the CREATE
                    # branch further down. What C1 changes is the
                    # consequence of that fall-through: the NULL-``prescription``
                    # row is no longer inert. Its own ``exercise_slot``
                    # (untouched by the ``Prescription`` delete) still counts
                    # it toward 1RM and PRs, so the fresh row the CREATE
                    # mints now counts *alongside* it — the same performance
                    # double-counted, where before the orphan was silently
                    # invisible and the fresh row was the only one that
                    # counted. That's a pre-existing data-integrity artifact
                    # of the hard-deleted cell (production has no such rows
                    # today), left as-is for #578's later stages: narrowing
                    # this filter to adopt the orphan, or widening it to
                    # dedupe against ``exercise_slot``, is a write-path
                    # decision that belongs to C2, not this comment fix.
                    #
                    # Deliberately over ALL rows on the line, even on a coach
                    # path (#719): this can count an athlete-entered row with
                    # the same values as this line's set rather than minting a
                    # same-valued twin (two rows one line shows would both
                    # count behind one visible line, see
                    # ``models.parsed_set_is_hidden``) — #709's "one
                    # performance logged twice stays one set". No coach action
                    # can later delete that row (the ``mine`` rule above).
                    existing = next(
                        (
                            row
                            for row in log.sets.filter(
                                source_line=cell, prescription=line_zero_cell
                            )
                            if parsing.same_logged_set(
                                (row.reps, row.load, row.rpe),
                                (values["reps"], values["load"], values["rpe"]),
                            )
                        ),
                        None,
                    )
                    if existing is not None:
                        created = existing
                        # It was already logged, so there is nothing to
                        # re-celebrate.
                        previous_values = (
                            existing.reps,
                            existing.load,
                            existing.rpe,
                        )
                    else:
                        taken = set(
                            log.sets.filter(prescription=line_zero_cell).values_list(
                                "set_number", flat=True
                            )
                        )
                        # #570: bounded by `_first_free_set_number`, whose
                        # ceiling (`MAX_LOGGED_SET_NUMBER`) the retired
                        # structured logger also enforced. This was the fourth
                        # writer of a `set_number` and the only one unbounded,
                        # so an exercise already carrying the full legal range
                        # could mint a row at 51+ — a set that counted toward
                        # records while that logger could neither render nor
                        # post it.
                        #
                        # `None` means nothing in the legal range is free. A
                        # line that just replaced a row of its OWN can still
                        # land, on the number that row freed a moment ago —
                        # including one above the ceiling, which the scan
                        # cannot reach but which this very performance already
                        # occupied. Without that fallback, replacing a row left
                        # at 51+ by the old unbounded walk deleted it and
                        # created nothing: a performed set destroyed by an
                        # ordinary edit, on a 200 response. Still
                        # re-checked against `taken` rather than trusted: this
                        # is the one place that decides a number, and a freed
                        # one is only free while nothing else has taken it.
                        #
                        # Still `None` after that means there is genuinely
                        # nowhere to put the row, and none is created. The
                        # cell's text is saved either way, and
                        # `sub_line_warn_reason` reports the line as unlogged —
                        # which is exactly true.
                        number = _first_free_set_number(taken, cell.line)
                        if number is None:
                            number = next(
                                (n for n in freed_numbers if n not in taken), None
                            )
                        if number is not None:
                            # #708: a blur deletes-then-recreates the line's
                            # own row, so carrying its stamp over is what
                            # stops a focus/blur (or a number correction) on a
                            # week-1 line after a swap from relabelling a back
                            # squat as a front squat; a fresh line stamps the
                            # row as it is now.
                            if (
                                previous is not None
                                and previous.exercise_name is not None
                            ):
                                stamp_exercise_id = previous.exercise_id
                                stamp_exercise_name = previous.exercise_name
                            else:
                                stamp_slot = line_zero_cell.exercise_slot
                                stamp_exercise_id = stamp_slot.exercise_id
                                stamp_exercise_name = stamp_slot.name
                            created = LoggedSet.objects.create(
                                session_log=log,
                                prescription=line_zero_cell,
                                # #578 C1: written alongside `prescription`,
                                # not instead of it — see
                                # `LoggedSet.exercise_slot`'s model comment.
                                exercise_slot_id=line_zero_cell.exercise_slot_id,
                                exercise_id=stamp_exercise_id,
                                exercise_name=stamp_exercise_name,
                                source_line=cell,
                                set_number=number,
                                unit=unit,
                                # Like the #708 stamp above, a
                                # delete-then-recreate of the line's own row
                                # keeps who entered it: the athlete's unchanged
                                # re-post of a coach line mustn't restamp their
                                # adopted set as the coach's (#719).
                                entered_by_coach=bool(
                                    cell.entered_by_coach
                                    and (previous is None or previous.entered_by_coach)
                                ),
                                **values,
                            )
                            is_new_set = previous is None
                    # Reps and load ONLY. The record is derived from those two
                    # (`personal_records._performed_sets` never reads RPE), so
                    # including RPE here made a pure RPE correction —
                    # ``120 x 5, RPE 8`` to ``RPE 9`` — look like a new
                    # performance: the row is deleted and recreated with a fresh
                    # pk, so the toast filter matched, and the athlete was
                    # congratulated a second time for the identical e1RM.
                    # Compared as VALUES, not strings: `120` and `120.0` are one
                    # record, so spelling one of them differently re-fired a 🎉
                    # already celebrated.
                    # `created is not None` guards the bounded walk above
                    # declining to mint a row (#570) — with no row there is no
                    # value to compare, and nothing to re-celebrate either.
                    unchanged = (
                        created is not None
                        and previous_values is not None
                        and parsing.same_logged_set(
                            previous_values[:2], (created.reps, created.load)
                        )
                    )

            # This blur left no set on the cell, so the log may now hold
            # nothing. An earlier version scoped this to "there WAS a set before"
            # — too narrow: a first blur whose values overrun the column limits
            # creates the log, then declines to insert, and left an empty one
            # behind. The invariant is simply that an empty log is noise.
            if created is None and _reap_empty_pending_log(log, by_coach=by_coach):
                return []

            # Editing a cell on an already-DONE log changes the very sets the
            # persisted AthleteOneRm is derived from, so it has to be recomputed
            # — otherwise blanking a 150 x 5 (or adding a heavier set) leaves a
            # stale estimate driving percent-load suggestions and the coach's
            # designer until some later structured save happens to fix it.
            # Gated on DONE because derivation is DONE-only by design; a PENDING
            # log has nothing to promote yet (5b's settle does that).
            if log.status == SessionLog.Status.DONE:
                # Always include this cell's own lift. `trainable_cells()` is a
                # session-wide list that can omit the very row just edited, and
                # the refresh has to cover the lift whose sets actually changed.
                # (This originally guarded the skipped case, where the delete
                # stripped a set from a non-trainable row; a skipped row is now
                # read-only to this path, but the belt-and-braces include is
                # still correct and costs one list append.)
                cells = list(session.trainable_cells())
                if not any(c.pk == line_zero_cell.pk for c in cells):
                    cells.append(line_zero_cell)
                # #708: plus the lifts of the sets this blur removed/created —
                # their stamped lift and their slot's current identity.
                changed = [*mine, *([created] if created is not None else [])]
                meso_one_rm.refresh_one_rms(
                    athlete,
                    [*cells, *meso_one_rm.lifts_for_sets(changed)],
                    session.week.mesocycle.plan.unit,
                )

        # Not for a set the coach entered (#709): the event is attributed to
        # the athlete as actor, and they didn't log this one.
        # A coach action that derives the athlete's own typed line (the un-skip)
        # records the athlete's set; a coach-entered line never does.
        if is_new_set and not cell.entered_by_coach:
            track(EventName.SET_LOGGED, actor=athlete, subject=log, via="typed")

        # The toast read gets its OWN savepoint, deliberately. Inside the one
        # above, a failure here would roll back the upsert with it — throwing
        # away a perfectly good parsed set because a cosmetic 🎉 lookup broke,
        # and that set would then only ever come back if the athlete happened
        # to edit this same cell again. Separated, the upsert is already
        # committed and a failed read costs nothing but the toast.
        with transaction.atomic():
            # Scoped to THIS blur's set. `new_records_in` reports every lift in
            # the session that beats its prior best, so an unscoped read would
            # re-return a PR won on an earlier line every time the athlete
            # blurred an unrelated note — re-firing the same 🎉 over and over.
            # No set written (blank/skip/swap/note) means nothing to celebrate.
            #
            # `unchanged` suppresses a re-blur that altered nothing. The upsert
            # deletes and recreates, so the row always has a FRESH pk — the
            # `created.pk` filter alone therefore matched every time, and simply
            # focusing and leaving a PR-winning cell re-fired the 🎉 for work
            # already celebrated. A blur is only news if the values moved.
            if created is not None and not unchanged and not log.is_backdated:
                new_records = [
                    r for r in new_records_in(log) if r.logged_set_id == created.pk
                ]
    except Exception:
        logger.exception(
            "parse-at-commit: failed to upsert a LoggedSet for cell %s "
            "(session=%s, athlete=%s); the cell's text was preserved.",
            cell.pk,
            session.pk,
            athlete.pk,
        )
    return new_records


def _rederive_unskipped_row(plan, line_zero):
    """Re-derive every performance line of a row the coach just un-skipped (#717).

    While a row is skipped the writer clears a coach set line's set when the
    coach edits it, creates nothing, and bails on an athlete's stale blur, so
    an un-skipped row can hold set lines whose text claims a set the log
    doesn't have. This brings them back, for coach set lines AND the athlete's
    own set lines (before this the athlete's set only returned on their next
    blur, and a coach set line's never did).

    Safe for athlete lines, and why ``previous_text=""``: with an empty
    previous text the writer replaces nothing (``mine`` is empty), adopts a row
    that already shows the text (so an untouched set keeps its pk), and creates
    only the set the line's own text claims and doesn't have — exactly what
    the athlete's next blur would create. It never deletes or reverts
    anything, so "a coach undo must never revert or destroy athlete data"
    holds.

    No-op on a template, on a sub-line, on a row that is still skipped, or when
    the day has no live session. Call it under the Plan and Session locks.
    """
    if plan.athlete is None or line_zero.line != 0 or line_zero.skipped:
        return
    session = Session.objects.filter(
        week_id=line_zero.week_id,
        session_slot_id=line_zero.exercise_slot.session_slot_id,
        deleted_at__isnull=True,
    ).first()
    if session is None:
        return
    # `prescription_skip` loaded the cell before its locks, so a concurrent
    # exercise delete may have soft-deleted the slot or week since: re-check.
    if not (
        ExerciseSlot.objects.filter(
            pk=line_zero.exercise_slot_id,
            deleted_at__isnull=True,
            session_slot__deleted_at__isnull=True,
        ).exists()
        and Week.objects.filter(pk=line_zero.week_id, deleted_at__isnull=True).exists()
    ):
        return
    for cell in Prescription.objects.filter(
        exercise_slot_id=line_zero.exercise_slot_id,
        week_id=line_zero.week_id,
        line__gte=1,
        athlete_authored=True,
    ).order_by("line"):
        _upsert_parsed_set(
            session,
            plan.athlete,
            line_zero,
            cell,
            previous_text="",
            unit=plan.unit,
            by_coach=True,
        )


def _first_free_set_number(taken, start):
    """The lowest set number in ``1..MAX_LOGGED_SET_NUMBER`` not in ``taken``, or ``None``.

    #570: bounds the renumbering ``_upsert_parsed_set`` does when a set number
    is already taken (the structured logger that used to share it is retired).
    Tries upward from ``start`` first, which preserves the old walk's "fall
    through to the next free number" behavior and is the ordinary case (a row
    nudged aside by a slot or two). Only when nothing is free between ``start``
    and the cap does it scan the whole range from the bottom, so a hole BELOW
    ``start`` — freed by an earlier delete in this same save, say — is still
    found rather than a save being refused that could have succeeded. ``None`` means every
    number in the legal range is genuinely taken.
    """
    # `max(start, 1)` keeps the first scan inside the range this docstring
    # promises. No caller passes less than 1 today, but the helper is the one
    # place that decides what a legal number is, so it says so itself.
    for number in range(max(start, 1), MAX_LOGGED_SET_NUMBER + 1):
        if number not in taken:
            return number
    for number in range(1, MAX_LOGGED_SET_NUMBER + 1):
        if number not in taken:
            return number
    return None


def _cell_warn_reason_or_blank(cell, line_zero_cell, *, session, athlete):
    """``sub_line_warn_reason`` for the cell-write response, guarded.

    The tolerance guarantee (plan §11) is that a blur never turns into a
    4xx/5xx over a parse problem — but this read happens while BUILDING the
    response. So a parser or database failure here escaped as a 500 even
    though the athlete's text had already committed: the one outcome the
    guarantee exists to rule out, and the harder one to spot because the write
    itself succeeded.

    A tint we cannot compute is reported as no tint. That is the safe
    direction — the cell reloads with the presenter's own, independently
    derived answer — and it is strictly better than losing the response.

    #568: reads the SAME log the presenter reads (``athlete_session``, via
    the shared ``models.newest_session_logs``) and hands
    ``sub_line_warn_reason`` its ``backing_sets`` scoped to that one log,
    rather than letting it fall back to its own unscoped query — which used
    to match a ``LoggedSet`` for this cell on ANY session log in the
    database: a stray older log for this same (session, athlete), or, for
    legacy data (a slot moved by the retired ``prescription_move`` endpoint),
    the day it moved FROM. ``session``/``athlete`` are keyword-only so a future
    caller can't pass them positionally and silently swap them with
    ``line_zero_cell``. An empty tuple when there is no log at all — a cell
    can be tinted before the athlete has ever logged anything today, and
    ``sub_line_warn_reason`` treats "no backing rows" and "no log"
    identically (nothing backs the line either way).

    #567/#568 P1-D — called from the RESPONSE construction, OUTSIDE
    ``athlete_cell_write``'s ``transaction.atomic()`` block, not from inside
    it, and with no ``transaction.atomic()`` of its own. A prior version of
    this fix moved the call inside that atomic block (right after
    ``_upsert_parsed_set``, on the reasoning that it should see the row
    upsert just wrote under the SAME transaction) and wrapped this query in
    its own nested savepoint, by analogy with ``_upsert_parsed_set``'s own
    "load-bearing, not decorative" guard. That analogy does not hold, and the
    result was actively dangerous rather than merely unnecessary: a
    *database* failure during this read (a dropped connection, a pgbouncer
    ``server_lifetime`` cycle, a mid-request DB restart) can make the
    savepoint's OWN rollback fail too, which is precisely when Django marks
    the connection ``needs_rollback`` — the ``except Exception`` below
    swallows the re-raised error and returns ``False`` same as always, so
    nothing here ever raises, but the OUTER atomic then exits with no
    exception and ``needs_rollback`` still set, and rolls back SILENTLY. The
    view would return 200 with the cell's text echoed back while
    ``cell.save()`` and the parsed ``LoggedSet`` are gone underneath it — the
    athlete sees a save that "worked", the client drops its offline-queue
    copy believing it landed, and the write is simply lost. Before #568 this
    same class of failure was harmless, because the read ran after COMMIT:
    running here, AFTER the write's transaction has already closed, is what
    guarantees a swallowed failure in this function can never reach back and
    touch a write that already succeeded — the one thing the tolerance
    guarantee (plan §11) exists to protect.

    #567/#568 P2-A — this read is deliberately POST-COMMIT, best-effort, and
    NOT serialized against a concurrent writer. An earlier version of this
    docstring claimed the opposite — that "there is no concurrent write that
    could land in the gap between the transaction that just committed and
    this read", reasoning that the session lock and ``_upsert_parsed_set``'s
    row lock already serialize every writer. That claim is FALSE: both locks
    release AT commit, not after this function returns, and this read then
    runs in autocommit as several separate, unserialized statements — so a
    second writer that was merely PARKED on the session lock is freed by that
    very commit and can run, and finish, before this read even starts. An
    ordinary trigger, not a contrived one: a sub-line has focus while the
    athlete taps "Finish session" — the blur's POST and the finish POST are
    concurrent by construction, and ``athlete_log_session`` takes the exact
    same session lock this function's own caller does. The PLACEMENT is still
    correct, and must not move back inside the transaction (P1-D, above) — but
    the reason is narrower than the old claim: this function's only hard
    requirement is that ITS OWN failure can never touch a write that already
    committed. It is a display hint, free to read a moment that has already
    moved on, exactly like the presenter's own next read — the two are not
    required to agree with a THIRD write racing both of them, only with each
    other once each has settled. An overstated justification here is what
    invites the next person to move this call back inside the transaction, on
    the reasoning that "nothing can race it anyway" — which is precisely the
    bug this placement exists to prevent.

    #567/#568 P2-B, updated by #571 — the argument above (that a *database*
    failure here can never roll back a write that already committed) itself
    depends on this call running OUTSIDE any request-level
    ``transaction.atomic()``, not just outside the one this file opens
    explicitly. A per-database ``ATOMIC_REQUESTS`` setting (read by
    ``BaseHandler.make_view_atomic``, ``django/core/handlers/base.py``, off
    ``connections.settings[alias]["ATOMIC_REQUESTS"]``) would wrap every
    view — this one included — in exactly such a transaction, committed only
    if the view returns without raising. At the time P2-B was written, a
    bare module-scope ``ATOMIC_REQUESTS = True`` sat in
    ``config/settings/base.py``, outside ``DATABASES["default"]`` — not the
    place Django reads it from, so it was inert and changed nothing; #571
    deleted that dead line rather than fix it in place, specifically so
    nobody "corrects" its location later without reading this. If a real
    per-database ``ATOMIC_REQUESTS = True`` is ever added under
    ``DATABASES["default"]``, this call would start running inside a
    request-level atomic block, and the ``except Exception`` below would
    leave the connection's ``needs_rollback`` flag set on a database failure
    — silently rolling back the athlete's already-``cell.save()``d text and
    parsed ``LoggedSet`` while ``athlete_cell_write`` still returns 200, the
    exact failure P1-D exists to rule out. #571's own fix — checking
    ``connection.needs_rollback`` from inside ``athlete_cell_write``'s
    explicit ``transaction.atomic()`` block before trusting the response —
    does NOT cover this danger: THIS read runs after that block has already
    exited, so it would be inside a *different*, outer, request-level atomic
    that ``athlete_cell_write`` never sees and cannot guard. Turning
    ``ATOMIC_REQUESTS`` on for real needs every swallowed-failure site
    re-examined, this one included, not just this file's own explicit block
    — see the settings comment at the deleted line for the general warning,
    and treat this paragraph as the specific instance of it.

    #567/#568 P1-H — ``loggable`` is derived from a FRESH read of the line-0
    row here, not from the caller's ``line_zero_cell`` instance.
    ``athlete_cell_write`` builds that instance once, in ``line_zero``,
    *before* its write transaction even opens; ``_upsert_parsed_set`` then
    re-reads the SAME row under ``select_for_update`` and acts on THAT fresh
    value. A coach's ``prescription_unskip`` landing inside this request's
    window — after the stale snapshot was taken but before the locked reread
    — makes this very request log a REAL set under a since-lifted skip, while
    the caller's stale instance still says skipped. Reporting ``warn`` from
    that stale instance then contradicts the set this same request just
    wrote, and disagrees with the next render (the presenter), which reads
    the row fresh. This function already queries the database once, right
    above, for ``log`` — doing it again here, for the row, and only AFTER the
    write's transaction has committed, is what puts this read at exactly the
    same moment the presenter's own next read happens, which is what makes
    the two surfaces agree. The caller's instance is kept only as a fallback
    for the row having vanished entirely between then and now (a history
    restore hard-deleting a stray cell) — see ``_upsert_parsed_set``'s own
    identical fallback for that case.
    """
    try:
        # The shared newest-log rule — see models.newest_session_logs.
        log = newest_session_logs(session, athlete).first()
        backing_sets = (
            tuple(row for row in log.sets.all() if row.source_line_id == cell.pk)
            if log is not None
            else ()
        )
        fresh_line_zero = Prescription.objects.filter(pk=line_zero_cell.pk).first()
        skipped = (
            fresh_line_zero.skipped
            if fresh_line_zero is not None
            else line_zero_cell.skipped
        )
        # #572: the athlete's rows for this same cell on any OTHER day. Left
        # UNEVALUATED on purpose — `sub_line_warn_reason` touches it only on
        # the one branch that needs it (the text resolves to a set and nothing
        # on THIS day backs it), so an ordinary blur pays for no extra query.
        # Legacy data: a slot moved by the retired `prescription_move` endpoint
        # kept its cell pk (the endpoint re-pointed the `ExerciseSlot` and the cell
        # travelled with it), so the rows left behind still name this cell
        # through `source_line` while their `SessionLog`
        # stays on the day they were actually logged.
        #
        # Reads the selector, `LoggedSet.objects.performance_history` (#575),
        # which is exactly what 1RM and PRs count: only the newest log of each
        # (session, athlete) pair, and a soft-deleted day still counts. So a
        # row stranded on an older log no longer suppresses the repost (it
        # counts nowhere, so re-posting duplicates nothing), while a row on a
        # soft-deleted day still does (it still counts, so a repost would
        # double it). This site, `presenters.athlete_session`'s
        # `elsewhere_by_line` and the selector must move together; do NOT add
        # a `session_log__session__deleted_at` filter here.
        elsewhere_sets = (
            LoggedSet.objects.performance_history(athlete)
            .filter(source_line=cell)
            .exclude(session_log__session=session)
        )
        return (
            sub_line_warn_reason(
                cell,
                loggable=not skipped,
                backing_sets=backing_sets,
                elsewhere_sets=elsewhere_sets,
            )
            or ""
        )
    except Exception:
        logger.exception(
            "parse-at-commit: failed to derive the warn flag for cell %s; "
            "reporting no warning (the reload derives its own).",
            cell.pk,
        )
        return ""


# -- Athlete PWA: manifest, service worker, offline shell (Phase 4b — S7) --
#
# The athlete surface is an installable, offline-tolerant PWA. The manifest and
# service worker are served as *views* (not static files) for two reasons:
#   1. the static pipeline (``CompressedManifestStaticFilesStorage``) hashes
#      filenames, which would give the worker an unstable URL across deploys; and
#   2. a service worker only controls pages at or below its own path, so it must
#      be served from ``/meso/sw.js`` to control ``/meso/me/``.
# The worker is rendered from a template that resolves the *hashed* asset URLs via
# ``{% static %}`` at render time, so its precache list stays valid every deploy.

PWA_THEME_COLOR = "#31759d"  # shared site accent (base.css --accent, steel-blue)
PWA_BACKGROUND_COLOR = "#f4f4f5"  # meso app background (meso.css --bg)


@require_GET
def manifest_webmanifest(request):
    """The web-app manifest — the browser's install descriptor (S7).

    Public (the browser fetches it before any session). Launches into the
    athlete home, scoped to ``/meso/`` so only the athlete surface is the app.
    """
    data = {
        "name": "Meso — Training",
        "short_name": "Meso",
        "description": (
            "Your coach's training plan — log every session, even offline."
        ),
        "start_url": reverse("meso:athlete_home"),
        "scope": "/meso/",
        "display": "standalone",
        "orientation": "portrait",
        "theme_color": PWA_THEME_COLOR,
        "background_color": PWA_BACKGROUND_COLOR,
        "icons": [
            {
                "src": static("png/meso-icon-192.png"),
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": static("png/meso-icon-512.png"),
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": static("png/meso-icon-maskable-512.png"),
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            },
        ],
    }
    return JsonResponse(data, content_type="application/manifest+json")


# Bumped when the cached shell changes so the worker drops stale caches on
# activate. Keep in sync with the cache name baked into the worker template.
# v2: added meso_onboarding.js to the precached shell (first-time UX Phase 4).
# v3: re-skinned meso.css to the shared steel-blue accent (design-system PR 3).
# v4: meso_athlete.js queues lines typed offline (#527). Cached session pages
#     still point at the old logger, which loses them; activation drops them.
# v6: meso_athlete.js posts row identity with every set (#567). An installed
#     PWA running the cached logger posts no `id`/`client_id`, so the server
#     falls back to matching by `(prescription, set_number, values)` — the very
#     guess that loses and duplicates sets here. Activation drops the stale
#     shell so installed clients pick the new logger up.
# v7: meso_athlete.js reads the cell response's `warn_reason` and stops
#     re-posting a line tinted only because its set is on the day a coach moved
#     the exercise from (#572). A cached logger ignores the new key and keeps
#     re-posting, which is what mints a second LoggedSet for one performance.
# v8: athlete_session.html hides the "tap Log session" instruction after a
#     session is already logged (#608/605.4). Navigation responses are cached,
#     so installed clients need a fresh cache namespace.
# v9: athlete home leads with the program and shows one prompt at a time
#     (#641); meso_onboarding.js/meso_push.js coordinate prompt priority.
# v10: meso_push.js honours its own dismiss key and the first-log tip renders
#     suppressed until the coordinator runs (#669), so prompt exclusivity no
#     longer depends on script order; the athlete home also changes (#667).
# v12: the structured Set-row logger is retired (#578 stage 4): the session
#     page loses its Set rows and gains the progress header and the single
#     "Finish session" button. A cached page would still post `sets`, which the
#     server now ignores, so installed clients need a fresh cache namespace.
# v17: the athlete home gains the Training log link and the read-only
#     `/meso/me/log/` pages (#700), which the worker never stores (online only).
# v18: the session page gains the "Workout date" field and meso_athlete.js
#     sends `date` with every cell write and a date-only post on change (#756).
#     A cached page and logger would have no field, so lines typed from them
#     would all be dated today; activation drops them.
# v19: the workout-date field commits after a short debounce or on blur and
#     checks the date client-side (#756); a cached logger would post on every
#     intermediate date of a typed year.
# v20: meso_push.js replaces a browser push subscription made with an old VAPID
#     key; a cached copy would keep re-posting the dead subscription.
PWA_CACHE_VERSION = "meso-pwa-v20"


@require_GET
def service_worker(request):
    """Serve the athlete service worker from ``/meso/sw.js`` (S7).

    Rendered from a template so its precache list can reference the hashed
    static URLs (``{% static %}``). ``Service-Worker-Allowed`` is set explicitly
    even though the served path already scopes it to ``/meso/``.
    """
    body = render_to_string(
        "meso/sw.js",
        {
            "cache_version": PWA_CACHE_VERSION,
            "offline_url": reverse("meso:offline"),
            "home_url": reverse("meso:athlete_home"),
            "log_url": reverse("meso:athlete_log"),
            "static_url": settings.STATIC_URL,
        },
        request=request,
    )
    resp = HttpResponse(body, content_type="text/javascript")
    resp["Service-Worker-Allowed"] = "/meso/"
    # The worker itself must never be served stale, or a new shell can't ship.
    resp["Cache-Control"] = "no-cache"
    return resp


class OfflineView(TemplateView):
    """The offline fallback the worker caches on install (S7).

    Deliberately login-free: the worker pre-caches it on a cold load, so it must
    render for an anonymous fetch rather than redirect to login (a cached login
    redirect would be a useless fallback).
    """

    template_name = "meso/offline.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["active"] = "training"
        return ctx


# -- Athlete web push: subscribe / unsubscribe (Phase 4b — S3/S7) ----------


@login_required
@require_POST
def push_subscribe(request):
    """Store the logged-in athlete's push subscription (upsert by endpoint).

    Body is the browser ``PushSubscription`` JSON (``endpoint`` + ``keys.p256dh``
    / ``keys.auth``). The endpoint is unique: re-subscribing (or a different user
    on the same device) reassigns the row to the current athlete. Validated
    before any write — a malformed body, or an endpoint that isn't on a known
    browser push service (SSRF guard, see ``push.is_allowed_push_endpoint``), is a 400.
    """
    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return HttpResponseBadRequest("Malformed JSON.")
    if not isinstance(payload, dict):
        return HttpResponseBadRequest("Expected a JSON object.")

    endpoint = payload.get("endpoint")
    keys = payload.get("keys")
    if not isinstance(endpoint, str) or not endpoint:
        return HttpResponseBadRequest("endpoint is required.")
    if not isinstance(keys, dict):
        return HttpResponseBadRequest("keys is required.")
    p256dh = keys.get("p256dh")
    auth = keys.get("auth")
    if not isinstance(p256dh, str) or not p256dh:
        return HttpResponseBadRequest("keys.p256dh is required.")
    if not isinstance(auth, str) or not auth:
        return HttpResponseBadRequest("keys.auth is required.")
    if len(endpoint) > 512 or len(p256dh) > 255 or len(auth) > 255:
        return HttpResponseBadRequest("Subscription fields are too long.")
    if not meso_push.is_allowed_push_endpoint(endpoint):
        return HttpResponseBadRequest(
            "endpoint must be an https URL on a known browser push service."
        )

    # push_subscribed analytics (#509): ``meso_push.js`` re-POSTs the same
    # subscription on every page load while permission stays granted, so only
    # a NEW endpoint, or one changing hands to a different athlete, counts.
    prior_owner = (
        PushSubscription.objects.filter(endpoint=endpoint)
        .values_list("athlete_id", flat=True)
        .first()
    )
    subscription, _created = PushSubscription.objects.update_or_create(
        endpoint=endpoint,
        defaults={"athlete": request.user, "p256dh": p256dh, "auth": auth},
    )
    if prior_owner != request.user.pk:
        track(EventName.PUSH_SUBSCRIBED, actor=request.user, subject=subscription)
    return JsonResponse({"ok": True}, status=201)


@login_required
@require_POST
def push_unsubscribe(request):
    """Drop the athlete's own subscription by endpoint (best-effort).

    Scoped to the caller's rows: an athlete can only remove their own
    subscriptions. An unknown endpoint is a quiet success (idempotent).
    """
    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return HttpResponseBadRequest("Malformed JSON.")
    if not isinstance(payload, dict):
        return HttpResponseBadRequest("Expected a JSON object.")
    endpoint = payload.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint:
        return HttpResponseBadRequest("endpoint is required.")
    PushSubscription.objects.filter(athlete=request.user, endpoint=endpoint).delete()
    return JsonResponse({"ok": True})


# -- invite / relationship actions ----------------------------------------
#
# Tokened POST endpoints. Email delivery of these links is a follow-up; the
# state machine and authorization live here now. Each action is restricted to
# the party entitled to take it (recipient for accept/decline, either party for
# end), independent of who holds the token URL.


def _waiting_connected_message(coach):
    """What an athlete is told when their acceptance is parked (#649).

    Deliberately neutral — nothing about the coach's plan, limit or billing.
    """
    return (
        f"You're connected to {coach_name(coach)}. "
        "They'll have your program ready soon."
    )


def _notify_coach_athlete_waiting(request, link):
    """Email the coach that an athlete accepted and waits on their plan (#649).

    Sent on commit, best-effort (a mail failure is logged, never a lost
    acceptance), and never for a sandbox coach.
    """
    coach, athlete, label = link.coach, link.athlete, link.label
    if meso_sandbox.is_sandbox(coach):
        return
    roster_url = request.build_absolute_uri(reverse("meso:roster"))

    def _send():
        try:
            send_athlete_waiting_email(
                athlete=athlete,
                coach=coach,
                roster_url=roster_url,
                athlete_label=label,
            )
        except Exception:  # mail is best-effort; never fail the acceptance on it
            logger.exception("Failed to send athlete-waiting email to %s", coach.email)

    transaction.on_commit(_send)


def _written_template_title(coach, invite):
    """Title of the first live template ``coach`` wrote for ``invite`` (#643), or ""."""
    if invite is None:
        return ""
    return (
        Plan.objects.filter(is_template=True, owner=coach, for_invite=invite)
        .exclude(status=Plan.Status.ARCHIVED)
        .order_by("pk")
        .values_list("title", flat=True)
        .first()
        or ""
    )


def _notify_coach_invite_accepted(request, link, invite=None):
    """Email the coach that their invited athlete accepted (#643).

    The non-waiting counterpart of ``_notify_coach_athlete_waiting`` (which
    already tells the coach in the waiting case — never send both). Sent on
    commit, best-effort, and never for a sandbox coach or a self/demo link.
    ``invite`` is the email invite that produced the link (None for a peer
    invite); when the coach wrote a template for it, the email names it.
    """
    coach, athlete, label = link.coach, link.athlete, link.label
    if link.is_self or link.is_demo or meso_sandbox.is_sandbox(coach):
        return
    roster_url = request.build_absolute_uri(reverse("meso:roster"))

    def _send():
        try:
            send_invite_accepted_email(
                athlete=athlete,
                coach=coach,
                roster_url=roster_url,
                athlete_label=label,
                template_title=_written_template_title(coach, invite),
            )
        except Exception:  # mail is best-effort; never fail the acceptance on it
            logger.exception("Failed to send invite-accepted email to %s", coach.email)

    transaction.on_commit(_send)


@login_required
@require_POST
def invite_accept(request, token):
    link = get_object_or_404(CoachAthlete, token=token)
    if not link.is_pending or request.user != link.recipient():
        return HttpResponseForbidden("You cannot respond to this invite.")
    with transaction.atomic():
        # LOCK ORDER (decisions.md § Row-lock order), as in ``invite_claim``:
        # both User parents in ascending pk, then the link by the submitted token,
        # re-validated under the lock so two accepts (or an accept racing a
        # decline) can't both pass the pending check.
        list(
            User.objects.select_for_update(no_key=True)
            .filter(pk__in={link.coach_id, link.athlete_id})
            .order_by("pk")
        )
        link = get_object_or_404(
            CoachAthlete.objects.select_for_update(no_key=True).select_related(
                "coach", "athlete"
            ),
            token=token,
        )
        if not link.is_pending or request.user != link.recipient():
            return HttpResponseForbidden("You cannot respond to this invite.")
        # Seat gate (D4): activating this link consumes one of the coach's seats. A
        # free coach at the cap can't accept an athlete's request until they upgrade
        # (their own plan, so SEAT_LIMIT_MESSAGE is theirs to read). When the *athlete*
        # accepts a coach's invite, the acceptance is parked as waiting instead (#649):
        # the coach's plan is never the athlete's problem, so nothing about it is said.
        if not billing_access.can_add_athlete(link.coach):
            if request.user == link.coach:
                messages.error(request, SEAT_LIMIT_MESSAGE)
                return redirect("meso:roster")
            link.accept(waiting=True)
            _notify_coach_athlete_waiting(request, link)
            messages.success(request, _waiting_connected_message(link.coach))
            return redirect("meso:athlete_home")
        link.accept()
        if request.user != link.coach:
            _notify_coach_invite_accepted(request, link)
    messages.success(request, "Relationship accepted.")
    return redirect("meso:roster")


@login_required
@require_POST
def invite_decline(request, token):
    link = get_object_or_404(CoachAthlete, token=token)
    # A coach may also remove an athlete's waiting acceptance (#649).
    is_waiting_removal = link.is_waiting and request.user == link.coach
    if not is_waiting_removal and (
        not link.is_pending or request.user != link.recipient()
    ):
        return HttpResponseForbidden("You cannot respond to this invite.")
    try:
        link.decline()
    except InvalidTransition:
        # Lost a race (#679): the link was answered or seated meanwhile.
        messages.info(request, "That invite was already answered.")
        return redirect("meso:roster")
    messages.success(request, "Invite declined.")
    return redirect("meso:roster")


@login_required
@require_POST
def relationship_end(request, token):
    """End an active link — only with the confirm step's ``confirm=1`` marker (#651).

    The marker is rendered only inside the profile's confirm panel, so a stale
    page or a scripted bare POST ends nothing. Lock order is User (ascending pk)
    → CoachAthlete → Plan (ascending pk), all ``no_key``; the link is re-read
    under the lock and must still be active.
    """
    link = get_object_or_404(CoachAthlete, token=token)
    if not link.is_active or request.user not in (link.coach, link.athlete):
        return HttpResponseForbidden("You cannot end this relationship.")
    by = "coach" if request.user == link.coach else "athlete"
    if request.POST.get("confirm") != "1":
        messages.info(request, "Nothing was ended. Confirm to end the relationship.")
        if by == "coach":
            return redirect("meso:athlete", pk=link.athlete_id)
        return redirect("meso:athlete_home")
    with transaction.atomic():
        # LOCK ORDER (decisions.md § Row-lock order): User → CoachAthlete → Plan.
        list(
            User.objects.select_for_update(no_key=True)
            .filter(pk__in={link.coach_id, link.athlete_id})
            .order_by("pk")
        )
        link = get_object_or_404(
            CoachAthlete.objects.select_for_update(no_key=True)
            .select_related("coach", "athlete")
            .active(),
            token=token,
        )
        list(
            Plan.objects.select_for_update(no_key=True)
            .filter(relationship=link)
            .order_by("pk")
        )
        link.end(by=by)
    if by == "coach":
        _notify_athlete_relationship_ended(request, link)
    messages.success(request, "Relationship ended.")
    return redirect("meso:roster")


@login_required
@require_POST
def relationship_leave(request, token):
    """The athlete leaves a coach whose acceptance is still waiting (#659).

    Only that athlete, only on a waiting link, only with the confirm step's
    ``confirm=1``. Ends the link as athlete-ended (nothing to archive: a waiting
    link has no plans) and sends no email. Lock order User → CoachAthlete.
    """
    link = get_object_or_404(CoachAthlete, token=token)
    if request.user != link.athlete or not link.is_waiting:
        return HttpResponseForbidden("You cannot leave this coach.")
    if request.POST.get("confirm") != "1":
        messages.info(request, "Nothing changed. Confirm to leave.")
        return redirect("meso:athlete_home")
    with transaction.atomic():
        list(
            User.objects.select_for_update(no_key=True)
            .filter(pk__in={link.coach_id, link.athlete_id})
            .order_by("pk")
        )
        link = get_object_or_404(
            CoachAthlete.objects.select_for_update(no_key=True).waiting(),
            token=token,
            athlete=request.user,
        )
        link.end(by="athlete")
    messages.success(request, "You've left this coach.")
    return redirect("meso:athlete_home")


def _notify_athlete_relationship_ended(request, link):
    """Best-effort email telling the athlete their coach ended the coaching (#651).

    Coach-initiated ends only (the caller gates that). Never for self/demo links
    or sandbox coaches, honours the athlete's delivery-email opt-out, runs on
    commit, and swallows+logs any failure so it can never undo the end.
    """
    if link.is_self or link.is_demo or meso_sandbox.is_sandbox(link.coach):
        return
    home_url = request.build_absolute_uri(reverse("meso:athlete_home"))
    unsubscribe_url = request.build_absolute_uri(
        reverse(
            "meso:unsubscribe_delivery_email",
            kwargs={"token": make_unsubscribe_token(link.athlete)},
        )
    )

    def _send():
        try:
            if not athlete_opted_out(link.athlete):
                send_relationship_ended_email(
                    athlete=link.athlete,
                    coach=link.coach,
                    home_url=home_url,
                    unsubscribe_url=unsubscribe_url,
                    athlete_label=link.label,
                )
        except Exception:  # mail is best-effort; never fail an end on it
            logger.exception(
                "Failed to send relationship-ended email for link %s", link.pk
            )

    transaction.on_commit(_send)


def _notify_athlete_relationship_restored(request, link, restored_plan_titles):
    """Best-effort email telling the athlete their coach restored the coaching (#687).

    Same gates and failure handling as ``_notify_athlete_relationship_ended``:
    never for self/demo links or sandbox coaches, honours the athlete's
    delivery-email opt-out, runs on commit, swallows+logs any failure. Names only
    the plans the restore actually reset.
    """
    if link.is_self or link.is_demo or meso_sandbox.is_sandbox(link.coach):
        return
    home_url = request.build_absolute_uri(reverse("meso:athlete_home"))
    unsubscribe_url = request.build_absolute_uri(
        reverse(
            "meso:unsubscribe_delivery_email",
            kwargs={"token": make_unsubscribe_token(link.athlete)},
        )
    )

    def _send():
        try:
            if not athlete_opted_out(link.athlete):
                send_relationship_restored_email(
                    athlete=link.athlete,
                    coach=link.coach,
                    home_url=home_url,
                    restored_plan_titles=restored_plan_titles,
                    unsubscribe_url=unsubscribe_url,
                    athlete_label=link.label,
                )
        except Exception:  # mail is best-effort; never fail a restore on it
            logger.exception(
                "Failed to send relationship-restored email for link %s", link.pk
            )

    transaction.on_commit(_send)


@login_required
@require_POST
def relationship_restore(request, token):
    """Coach restores a coach-ended link within the window, no re-invite (#651).

    The athlete already consented once and the coach caused the end, so there is
    no fresh consent: the link goes straight back to active and every plan the
    end archived returns to the status it had (plans archived earlier stay
    archived). Coach-scoped (foreign token is a 404); the seat gate applies like
    accept's. Emails the athlete after commit (#687; never on a double submit).
    Lock order User → CoachAthlete → Plan, all no_key.
    """
    with transaction.atomic():
        locked_athlete_id = get_object_or_404(
            CoachAthlete, token=token, coach=request.user
        ).athlete_id
        list(
            User.objects.select_for_update(no_key=True)
            .filter(pk__in={request.user.pk, locked_athlete_id})
            .order_by("pk")
        )
        link = get_object_or_404(
            CoachAthlete.objects.select_for_update(no_key=True).select_related(
                "athlete"
            ),
            token=token,
            coach=request.user,
        )
        if link.status == CoachAthlete.Status.ACTIVE:
            # A double submit: the first POST already did it.
            messages.info(request, "Already restored.")
            return redirect("meso:roster")
        if not link.can_restore:
            messages.error(request, "That relationship can't be restored any more.")
            return redirect("meso:relationship_history")
        if not billing_access.can_add_athlete(request.user):
            messages.error(request, SEAT_LIMIT_MESSAGE)
            return redirect("meso:relationship_history")
        snapshot = {int(pk): status for pk, status in link.ended_archived_plans.items()}
        plans = list(
            Plan.objects.select_for_update(no_key=True)
            .filter(relationship=link, pk__in=snapshot, status=Plan.Status.ARCHIVED)
            .order_by("pk")
        )
        for plan in plans:
            Plan.objects.filter(pk=plan.pk).update(status=snapshot[plan.pk])
        restored_plans = bool(plans)
        restored_titles = [plan.title for plan in plans]
        link.status = CoachAthlete.Status.ACTIVE
        link.ended_at = None
        link.ended_by = ""
        link.ended_archived_plans = {}
        link.save(
            update_fields=["status", "ended_at", "ended_by", "ended_archived_plans"]
        )
        _notify_athlete_relationship_restored(request, link, restored_titles)
    name = athlete_name(link.athlete, link.label)
    messages.success(
        request,
        f"Restored {name}. Their program is back in their app."
        if restored_plans
        else f"Restored {name}.",
    )
    return redirect("meso:roster")


@login_required
@require_POST
def relationship_reinvite(request, token):
    """Coach re-invites a former athlete from the relationship-history surface.

    Reopens the existing closed (ended/declined) ``CoachAthlete`` link to a fresh
    ``pending_coach_invite`` (``CoachAthlete.invite`` rotates the token + clears
    the close timestamps), which the athlete — already a registered user — sees
    on their training home and accepts/declines. Coach-scoped (a foreign token is
    a 404). The seat gate (D4) applies: a free coach at the cap can't re-activate
    a seat they aren't paying for until they upgrade — accepting would create a
    billable seat. A non-closed link (already active/pending) is a friendly no-op.
    Locks the row so a re-invite can't race a concurrent claim. The pending peer
    link is then visible on this page's "Reconnecting" list (surfaced nowhere
    else), so the coach can see where the re-invited athlete went.

    Defense-in-depth: an ended self-link is excluded from this page (its reopen
    path is the roster's "Add yourself as an athlete" affordance), but a
    hand-crafted POST could still hit its token. ``CoachAthlete.invite`` would
    raise ``InvalidTransition`` for a coach == athlete pair, so reopen it the
    same way the roster does instead of 500ing.
    """
    with transaction.atomic():
        # LOCK ORDER (#596) — User precedes CoachAthlete. This must live here,
        # not inside add_self, because the ordinary re-invite branch and its
        # link lock need the same parent-first order too.
        locked_coach = (
            User.objects.select_for_update(no_key=True)
            .filter(pk=request.user.pk)
            .first()
        )
        if locked_coach is None:
            raise Http404("Unknown coach")
        link = get_object_or_404(
            CoachAthlete.objects.select_for_update(no_key=True),
            token=token,
            coach=request.user,
        )
        if not link.is_closed:
            messages.info(request, "That relationship isn't closed.")
            return redirect("meso:relationship_history")
        if link.is_self:
            CoachAthlete.add_self(request.user)
            messages.success(request, "You're back on your roster.")
            return redirect("meso:relationship_history")
        # Seat gate (D4): accepting the re-invite would consume a billable seat.
        if not billing_access.can_add_athlete(request.user):
            messages.error(request, SEAT_LIMIT_MESSAGE)
            return redirect("meso:relationship_history")
        athlete = link.athlete
        CoachAthlete.invite(coach=request.user, athlete=athlete)
    messages.success(
        request,
        f"Re-invited {athlete_name(athlete, link.label)} — they'll see it on their training home.",
    )
    return redirect("meso:relationship_history")


# -- athlete → coach requests (N4 Phase 2) ---------------------------------
#
# The reverse of the coach email invite: an athlete who already has an account
# asks to train under a coach (CoachAthlete.request → pending_athlete_request).
# The coach accepts/declines it via the recipient views above (invite_accept /
# invite_decline); the athlete may withdraw their own pending request.


@login_required
@require_POST
def athlete_request_coach(request):
    """An athlete asks to train under a coach, found by the coach's email.

    A plain form POST from the athlete's training home. The email is validated
    and resolved to a *coach* (a User with a ``CoachProfile`` — a non-coach or
    unknown address is rejected, as is the requester's own). An already-active
    link is left untouched; an already-pending request is a no-op; otherwise a
    pending request is opened (reopening a previously closed link). The coach is
    notified by email on ``transaction.on_commit``, best-effort — a mail failure
    is logged, never a 500 or a lost request. Always lands back on the home.

    Sandbox gate (S4), both sides of the link: a sandbox *requester* is bounced
    to the roster, and a resolved *target* who is a sandbox coach is treated
    exactly like an unknown email (same flash — a throwaway ``@sandbox.invalid``
    account is not a coach anyone can train under, and the response must not
    leak that the address exists).
    """
    if meso_sandbox.is_sandbox(request.user):
        messages.info(
            request,
            "Invites are disabled in the demo — create a free account to work "
            "with real athletes.",
        )
        return redirect("meso:roster")
    email = CoachInvite.normalize_email(request.POST.get("email"))
    try:
        validate_email(email)
    except ValidationError:
        messages.error(request, "Enter a valid email address.")
        return redirect("meso:athlete_home")
    if _invite_email_limited(request):
        return redirect("meso:athlete_home")
    coach = (
        User.objects.filter(email__iexact=email, coach_profile__isnull=False)
        .select_related("coach_profile")
        .exclude(pk=request.user.pk)
        .first()
    )
    if coach is None or meso_sandbox.is_sandbox(coach):
        messages.error(request, "We couldn't find a coach with that email.")
        return redirect("meso:athlete_home")

    with transaction.atomic():
        # LOCK ORDER (#611) — a CoachAthlete has two User parents. Reserve both
        # in ascending pk before the link, matching invite_claim and every
        # User-rooted cascade. This also preserves #540's same-athlete
        # double-submit mutex. NO KEY excludes peer writers without blocking a
        # deferred child-FK KEY SHARE at commit.
        expected_user_ids = {coach.pk, request.user.pk}
        locked_user_ids = set(
            User.objects.select_for_update(no_key=True)
            .filter(pk__in=expected_user_ids)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        if locked_user_ids != expected_user_ids:
            # The coach can disappear after the email lookup but before the
            # lock. Treat that window exactly like the original unknown lookup,
            # rather than attempting an insert that fails its deferred FK.
            messages.error(request, "We couldn't find a coach with that email.")
            return redirect("meso:athlete_home")
        existing = (
            CoachAthlete.objects.select_for_update(no_key=True)
            .filter(coach=coach, athlete=request.user)
            .first()
        )
        if existing and existing.is_active:
            messages.info(request, f"You're already training with {coach_name(coach)}.")
            return redirect("meso:athlete_home")
        if existing and existing.is_waiting:
            messages.info(request, f"You're already connected to {coach_name(coach)}.")
            return redirect("meso:athlete_home")
        if existing and existing.status == CoachAthlete.Status.PENDING_ATHLETE_REQUEST:
            messages.info(
                request, f"You've already asked to train with {coach_name(coach)}."
            )
            return redirect("meso:athlete_home")
        if existing and existing.status == CoachAthlete.Status.PENDING_COACH_INVITE:
            messages.info(
                request,
                f"{coach_name(coach)} already invited you — accept it below.",
            )
            return redirect("meso:athlete_home")

        link = CoachAthlete.request(athlete=request.user, coach=coach)
    track(EventName.COACH_REQUEST_SENT, actor=request.user, subject=link)
    athlete = request.user
    roster_url = request.build_absolute_uri(reverse("meso:roster"))

    def _send():
        try:
            sent = send_coach_request_email(
                athlete=athlete, coach=coach, roster_url=roster_url
            )
        except Exception:  # mail is best-effort; never fail the request on it
            logger.exception("Failed to send coach request email to %s", coach.email)
            sent = None
        _flash_send_result(
            request,
            sent=sent,
            success_message=f"Request sent to {coach_name(coach)}.",
            target=coach_name(coach),
            bounce_note="Consider telling them about your request directly.",
            noun="Request",
            saved_note="saved",
        )

    transaction.on_commit(_send)
    return redirect("meso:athlete_home")


@login_required
@require_POST
def request_withdraw(request, token):
    """The initiator of a pending link withdraws it (an athlete cancels a request).

    The mirror of ``invite_decline`` (the *recipient* declines): only the party
    who opened the pending link may withdraw it, which marks it declined. Lands
    the athlete back on their home, a coach on the roster.
    """
    link = get_object_or_404(CoachAthlete, token=token)
    if not link.is_pending or request.user != link.initiator():
        return HttpResponseForbidden("You cannot withdraw this request.")
    target = "meso:athlete_home" if request.user == link.athlete else "meso:roster"
    try:
        link.decline()
    except InvalidTransition:
        messages.info(request, "That request was already answered.")
        return redirect(target)
    messages.success(request, "Request withdrawn.")
    return redirect(target)


# -- email invites / onboarding (N4) ---------------------------------------
#
# The coach-initiated, email-addressed onboarding flow: a coach invites a person
# by email (who may not have an account yet), we send a tokened claim link, and
# whoever follows it while authenticated materializes — and immediately activates
# — a CoachAthlete link. Distinct from the peer-invite token views above, which
# act on an existing CoachAthlete between two Users. See docs/archive/meso/invites-plan.md.


def _flash_send_result(
    request, *, sent, success_message, target, bounce_note, noun, saved_note
):
    """Flash the outcome of a best-effort transactional-email send.

    Shared by every ``transaction.on_commit`` callback that sends a
    mail-server email and must not report success while blind to whether the
    message actually went out. ``sent`` is the mail helper's return value
    (``True``/``False``), or ``None`` when the caller caught an exception
    from it. ``AWS_SES_USE_BLACKLIST`` makes a helper return ``False`` for a
    hard-bounced/complained address — without branching on it, a caller was
    told the message went out even when nothing did.

    ``success_message`` is the full flash text for the ``True`` case.
    ``target`` names who we tried (and failed) to email, for the warning
    copy; ``bounce_note`` is the direction-specific suggestion appended to
    the ``False`` warning (e.g. what the sender can do about a paused
    address). ``noun`` ("Invite"/"Request") and ``saved_note`` describe what
    already happened to the underlying row, so the exception copy never
    claims the email went out when it didn't.
    """
    if sent is True:
        messages.success(request, success_message)
    elif sent is False:
        messages.warning(
            request,
            f"Couldn't email {target}: their address previously bounced or "
            f"reported our mail as spam, so sending to it is paused. {bounce_note}",
        )
    else:
        messages.warning(
            request,
            f"{noun} {saved_note}, but the email to {target} could not be "
            "sent right now.",
        )


@login_required
@require_POST
def coach_invite(request):
    """Coach invites an athlete by email → a pending ``CoachInvite`` + claim email.

    A plain form POST from the roster's "Invite an athlete" disclosure. The email
    is validated and normalized; a coach cannot invite their own address; a
    re-invite reuses the open pending row (``open_for``). The claim email is sent
    on ``transaction.on_commit`` and is best-effort — a mail backend failure is
    logged, never a 500 or a lost invite. Always lands back on the roster.

    Sandbox gate (S4): a sandbox coach can't invite a real email address.
    """
    if meso_sandbox.is_sandbox(request.user):
        messages.info(
            request,
            "Invites are disabled in the demo — create a free account to work "
            "with real athletes.",
        )
        return redirect("meso:roster")
    email = CoachInvite.normalize_email(request.POST.get("email"))
    label = clean_name(request.POST.get("name", ""))
    if len(label) > 255:
        messages.error(request, "Name must be 255 characters or fewer.")
        return redirect("meso:roster")
    try:
        validate_email(email)
    except ValidationError:
        messages.error(request, "Enter a valid email address.")
        return redirect("meso:roster")
    if email == CoachInvite.normalize_email(request.user.email):
        messages.error(request, "You can't invite yourself.")
        return redirect("meso:roster")
    if _invite_email_limited(request):
        return redirect("meso:roster")
    # No seat gate here (#649): the invite goes out even at the free cap, since
    # the coach may be about to upgrade. An invitee who can't be seated yet is
    # parked as a waiting acceptance when they claim; the warning below says so.
    with transaction.atomic():
        # LOCK ORDER (#611) — CoachInvite is a child of the coach User row.
        # Reserve the parent before open_for can insert, matching a User-rooted
        # cascade. Keep analytics and mail outside this short transaction.
        locked_coach = (
            User.objects.select_for_update(no_key=True)
            .filter(pk=request.user.pk)
            .first()
        )
        if locked_coach is None:
            raise Http404("Unknown coach")
        invite, created = CoachInvite.open_for(
            coach=request.user, email=email, label=label
        )
        # Counts this invite (it's claimable now): over the limit means this
        # invitee can't be seated until the coach starts a trial or subscribes.
        over_free_cover = billing_access.committed_seat_count(
            request.user
        ) > billing_access.effective_seat_limit(request.user)
    track(EventName.INVITE_SENT, actor=request.user, subject=invite, new=created)
    accept_url = request.build_absolute_uri(
        reverse("meso:invite_claim", kwargs={"token": invite.token})
    )
    coach = request.user

    def _send():
        try:
            sent = send_coach_invite_email(
                coach=coach,
                email=email,
                accept_url=accept_url,
                recipient_name=label,
            )
        except Exception:  # mail is best-effort; never fail the invite on it
            logger.exception("Failed to send coach invite email to %s", email)
            sent = None
        _flash_send_result(
            request,
            sent=sent,
            success_message=f"Invite sent to {email}.",
            target=email,
            bounce_note=(
                "Ask them for a different address, or clear it from the "
                "email dashboard if it was a mistake."
            ),
            noun="Invite",
            saved_note="saved",
        )

    transaction.on_commit(_send)
    if over_free_cover:
        messages.warning(
            request,
            f"Free covers {CoachSubscription.FREE_SEAT_LIMIT} "
            f"athlete{'s' if CoachSubscription.FREE_SEAT_LIMIT != 1 else ''}. "
            f"{label or email} won't be able to join until you start your trial "
            "or subscribe.",
        )
    return redirect("meso:roster")


@login_required
@require_POST
def coach_invite_revoke(request, token):
    """Coach cancels a pending invite they sent. Coach-scoped (foreign → 404).

    Locks the invite row so a revoke and a concurrent claim can't both win — the
    first to acquire the row decides the transition; the loser sees a non-pending
    invite and no-ops.
    """
    with transaction.atomic():
        invite = get_object_or_404(
            # STRENGTH (#611) — transition peers still exclude one another;
            # deferred children need not wait on a key-preserving transition.
            CoachInvite.objects.select_for_update(no_key=True),
            token=token,
            coach=request.user,
        )
        if invite.status in (CoachInvite.Status.PENDING, CoachInvite.Status.EXPIRED):
            invite.revoke()
            messages.success(request, "Invite revoked.")
    return redirect("meso:roster")


@login_required
@require_POST
def coach_invite_resend(request, token):
    """Coach re-arms an outstanding invite they sent (N4 Phase 3).

    Resends a pending **or expired** invite: ``resend`` rotates the token (the
    old emailed link dies), resets the TTL, and brings an expired invite back to
    pending; the fresh claim email goes out best-effort on
    ``transaction.on_commit``. Coach-scoped (a foreign invite is a 404). An
    already-answered invite (accepted/declined/revoked) is a friendly no-op, not
    a 500. Locks the row so a resend can't race a concurrent claim/revoke.

    Sandbox gate (S4): a sandbox coach can't re-arm a real invite.
    """
    if meso_sandbox.is_sandbox(request.user):
        messages.info(
            request,
            "Invites are disabled in the demo — create a free account to work "
            "with real athletes.",
        )
        return redirect("meso:roster")
    if _invite_email_limited(request):
        return redirect("meso:roster")
    with transaction.atomic():
        invite = get_object_or_404(
            # Same transition mutex and strength as revoke (#611).
            CoachInvite.objects.select_for_update(no_key=True),
            token=token,
            coach=request.user,
        )
        try:
            invite.resend()
        except InvalidTransition:
            messages.info(request, "That invite has already been answered.")
            return redirect("meso:roster")

    email = invite.email
    accept_url = request.build_absolute_uri(
        reverse("meso:invite_claim", kwargs={"token": invite.token})
    )
    coach = request.user

    def _send():
        try:
            sent = send_coach_invite_email(
                coach=coach,
                email=email,
                accept_url=accept_url,
                recipient_name=invite.label,
            )
        except Exception:  # mail is best-effort; never fail the resend on it
            logger.exception("Failed to resend coach invite email to %s", email)
            sent = None
        _flash_send_result(
            request,
            sent=sent,
            success_message=f"Invite resent to {email}.",
            target=email,
            bounce_note=(
                "Ask them for a different address, or clear it from the "
                "email dashboard if it was a mistake."
            ),
            noun="Invite",
            saved_note="refreshed",
        )

    transaction.on_commit(_send)
    return redirect("meso:roster")


def _claim_not_actionable(request, invite):
    """The redirect for a locked invite that can no longer be answered, else None.

    Call under the invite's row lock, with the invite re-read by token.
    """
    if not invite.is_pending:
        messages.info(request, "This invite has already been answered.")
        return redirect("meso:athlete_home")
    if invite.is_expired:
        invite.expire()
        messages.info(
            request,
            "This invite has expired. Ask your coach to resend it.",
        )
        return redirect("meso:athlete_home")
    return None


def _accept_claim(request, invite):
    """Accept the claimed invite as ``request.user`` and return the redirect.

    The one place an invite acceptance completes — the confirm page's POST and
    the auto-accept after signup/login (#642) both come through here. ``invite``
    is the caller's unlocked read; the transition runs under the locks below,
    re-reading by the *submitted token* so a resend that rotated it → 404.
    """
    token = invite.token
    invite_coach_id = invite.coach_id
    forget_claim(request)
    with transaction.atomic():
        # LOCK ORDER (#596) — CoachAthlete has two User parents, so reserve both
        # in ascending pk before the invite row. A User cascade takes its parent
        # first and only then deletes the CoachInvite; matching it here removes
        # the reverse edge.
        expected_user_ids = {invite_coach_id, request.user.pk}
        locked_user_ids = set(
            User.objects.select_for_update(no_key=True)
            .filter(pk__in=expected_user_ids)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        invite = get_object_or_404(
            CoachInvite.objects.select_for_update(no_key=True), token=token
        )
        if invite.coach_id != invite_coach_id or locked_user_ids != expected_user_ids:
            raise Http404("Invite participants changed")
        stale = _claim_not_actionable(request, invite)
        if stale is not None:
            return stale
        # Seat gate (D4): claiming materializes an active link — a billable seat
        # for the coach. A coach with no seat left still gets the athlete
        # recorded, as a waiting acceptance (#649): the athlete is told nothing
        # about the coach's plan; the coach is emailed.
        waiting = not billing_access.can_add_athlete(invite.coach)
        already_waiting = CoachAthlete.objects.filter(
            coach_id=invite.coach_id,
            athlete=request.user,
            status=CoachAthlete.Status.ACCEPTED_WAITING,
        ).exists()
        # #671: a second invite from a coach the athlete already trains with
        # opens nothing, so the coach is not told "X accepted" again.
        already_active = CoachAthlete.objects.filter(
            coach_id=invite.coach_id,
            athlete=request.user,
            status=CoachAthlete.Status.ACTIVE,
        ).exists()
        try:
            link = invite.accept(request.user, waiting=waiting)
        except InvalidTransition as exc:
            messages.error(request, str(exc))
            return redirect("meso:roster")
        track(EventName.INVITE_ACCEPTED, actor=request.user, subject=invite)
        if link.is_waiting:
            if not already_waiting:  # the coach already got this email
                _notify_coach_athlete_waiting(request, link)
            messages.success(request, _waiting_connected_message(invite.coach))
        else:
            # A successful, non-waiting accept completes HERE (#643: tell the
            # coach their athlete joined).
            if not already_active:
                _notify_coach_invite_accepted(request, link, invite)
            messages.success(
                request,
                f"You're now training with {coach_name(invite.coach)}.",
            )
        return redirect("meso:athlete_home")


def invite_claim(request, token):
    """An invited athlete follows the emailed claim link.

    A claimable token gives an anonymous visitor a focused login/signup landing;
    invalid or submitted anonymous requests redirect to login without revealing
    token state. Allauth carries ``next`` back here. An authenticated GET renders
    a confirm page; POST ``action=accept`` materializes an active
    ``CoachAthlete`` link and lands on the athlete's training home,
    ``action=decline`` marks the invite declined. The anonymous landing flags the
    session with its token (#642): allauth's signup page then prefills and brands
    itself for the invite, and coming back here authenticated with that flag
    accepts without a second click (an authenticated GET without it still asks).
    Bearer-token authorized — any authenticated user holding the token may claim
    (no email match; see ``CoachInvite``). An already-answered invite is a friendly
    no-op, never a crash.

    The POST transition runs under a row lock on the invite so two concurrent
    claims (or a claim racing a revoke) can't both pass the pending check and each
    materialize a link — the first to acquire the row wins; the loser sees a
    non-pending invite and no-ops.

    Sandbox gate (S4): the claim is bearer-token authorized, so a visitor still
    logged in as a throwaway sandbox account would bind a real coach to a
    disposable athlete the expiry sweep later deletes. End the sandbox session
    and retry the same URL anonymously, where the claim landing offers login and
    signup with ``?next=`` back here. (No flash: session storage doesn't survive
    the logout.)
    """
    if request.user.is_authenticated and meso_sandbox.is_sandbox(request.user):
        logout(request)
        return redirect(request.get_full_path())
    try:
        invite = get_object_or_404(
            CoachInvite.objects.select_related("coach", "coach__coach_profile"),
            token=token,
        )
    except Http404:
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        raise
    if not request.user.is_authenticated:
        if request.method == "POST" or not invite.is_pending or invite.is_expired:
            return redirect_to_login(request.get_full_path())
        if request.method == "GET":  # HEAD/OPTIONS must not mint the flag
            remember_claim(request, invite)
        return render(
            request,
            "meso/invite_claim.html",
            {
                "anonymous": True,
                "invite": invite,
                "coach_name": coach_name(invite.coach),
                "claim_path": request.get_full_path(),
            },
        )
    if request.method == "POST":
        action = request.POST.get("action")
        if action not in ("accept", "decline"):
            return HttpResponseBadRequest("action must be 'accept' or 'decline'.")
        if action == "accept":
            return _accept_claim(request, invite)
        with transaction.atomic():
            # Lock by the *submitted token*, not the pk: a resend that rotated the
            # token out from under this in-flight claim must invalidate the old
            # link (Phase-3 "resend kills the previous token"), so a superseded
            # token finds no row → 404 rather than acting on stale authority.
            invite = get_object_or_404(
                CoachInvite.objects.select_for_update(no_key=True), token=token
            )
            forget_claim(request)
            stale = _claim_not_actionable(request, invite)
            if stale is not None:
                return stale
            invite.decline()
        messages.success(request, "Invite declined.")
        return redirect("meso:athlete_home")
    # Arrived back from signup/login on the claim page this browser followed
    # while anonymous (#642): the visitor already chose "join", so accept now
    # instead of asking again. The flag is only ever set by the anonymous claim
    # page of this same token, so a crafted link can't force an accept.
    if (
        session_claim_token(request) == str(token)
        and invite.is_claimable
        and request.user != invite.coach
    ):
        return _accept_claim(request, invite)
    # Lazily age out an overdue link on view so the confirm page shows the
    # "expired" state (and the status sticks) rather than offering a dead Accept.
    # The cheap pre-check avoids locking on every GET; the real transition runs
    # under a row lock + re-check (like the POST path), reloading by the
    # *submitted token* so a concurrent resend — which rotates the token and
    # resets the clock — invalidates this stale link (→ 404) instead of letting
    # us render the claim form with, and leak, the freshly rotated token.
    if invite.is_pending and invite.is_expired:
        with transaction.atomic():
            invite = get_object_or_404(
                CoachInvite.objects.select_for_update(no_key=True), token=token
            )
            if invite.is_pending and invite.is_expired:
                invite.expire()
    return render(
        request,
        "meso/invite_claim.html",
        {
            "invite": invite,
            "coach_name": coach_name(invite.coach),
            "is_self": request.user == invite.coach,
        },
    )


# -- designer autosave API (Phase 3) --------------------------------------
#
# Plain JSON endpoints (no DRF) the designer grid POSTs edits to. Every call is
# scoped to a plan the requester coaches over an *active* relationship — an
# existing-but-unowned plan is a 403, never a silent no-op (N2 / the plan's
# "non-owner POST → 403"). Children (prescription, session) must belong to that
# plan, or it's a 404.

# The one freeform cell field the grid edits (text-first, Phase 2a), with a
# sanity cap — the model column is unbounded ``TextField``, but a cell is a
# spreadsheet cell, not a document. ``name``/``exercise`` are NOT here (P0
# fixed-lineup cutover): a row's name is its ``ExerciseSlot``'s (block-wide
# identity), handled by ``prescription_patch``'s own ``name`` branch.
PATCHABLE_FIELDS = {
    "text": 2000,
}

# Per-EXERCISE row columns (Phase 2a, D2) writable via ``exercise_slot_patch``,
# mapped to a length cap (``note`` is a TextField; same spreadsheet-cell cap
# rationale as ``text`` above).
SLOT_PATCHABLE_FIELDS = {
    "tempo": 64,
    "rest": 64,
    "note": 2000,
}

# Sub-line stacks are short (an RPE row, a cue or two, logged deviations) —
# cap the line index so a buggy client can't fabricate a huge stack.
MAX_CELL_LINE = 20


def _coach_plan_or_forbidden(request, plan_id):
    """The plan the requester coaches, or an ``HttpResponseForbidden``.

    404 when the plan does not exist; 403 when it exists but the requester may
    not edit it — its coach over an active relationship
    (``Plan.is_editable_by``).
    """
    plan = get_object_or_404(Plan, pk=plan_id)
    if not plan.is_editable_by(request.user):
        return None, HttpResponseForbidden("You do not own this plan.")
    return plan, None


def _editable_plan_or_response(request, plan_id):
    """The plan the requester may *edit*, or an error response (S6 Phase 3, D6).

    Ownership first (``_coach_plan_or_forbidden`` → 404/403), then the billing
    gate: a coach over their seat limit after a downgrade gets a 402 instead of
    mutating — they keep read access but can't change or deliver a program until
    back within the cap or re-subscribed. The freeze is **per athlete** (S6 Phase
    5, ``can_edit_plan``): only the soft-suspended links — the active ones beyond
    the oldest ``FREE_SEAT_LIMIT`` — are frozen; the kept athletes stay editable.
    """
    plan, forbidden = _coach_plan_or_forbidden(request, plan_id)
    if forbidden is not None:
        return None, forbidden
    if not billing_access.can_edit_plan(plan):
        return None, _over_limit_json()
    return plan, None


def _body_week_id(request):
    """A designer write's optional ``week_id``, parsed from the JSON request body.

    The real callers post ``application/json`` (``apiPost`` and the deliver
    ``fetch`` always set it, even for an empty ``body: null``); a bodyless / form /
    multipart post carries no ``week_id`` → fall back to the live week. A declared
    JSON body, though, is validated strictly: returns ``(None, HttpResponseBadRequest)``
    when it's malformed (bad JSON, not an object, or a non-integer ``week_id``) so a
    truncated / tampered request that meant to pin a week fails loudly rather than
    silently acting on the live week (which, for deliver, would email/push the wrong
    week). On success returns ``(week_id, None)`` — ``week_id`` is None when absent.
    ``week_id`` arrives from JSON, not an ``<int:...>`` URL segment, so the int
    coercion also guards the pk query against a 500.
    """
    if request.content_type != "application/json" or not request.body:
        return None, None
    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None, HttpResponseBadRequest("Expected a JSON object.")
    if not isinstance(payload, dict):
        return None, HttpResponseBadRequest("Expected a JSON object.")
    week_id = payload.get("week_id")
    if week_id is None:
        return None, None
    # A real client sends a JSON integer; accept only that. ``int()`` would
    # silently coerce ``1.9``→1 or ``True``→1 onto a valid pk — the exact
    # wrong-week action this strict path exists to reject. ``bool`` is an ``int``
    # subclass, so exclude it explicitly.
    if not isinstance(week_id, int) or isinstance(week_id, bool):
        return None, HttpResponseBadRequest("week_id must be an integer.")
    return week_id, None


def _touch_plan(plan):
    """Bump the plan's ``modified`` so it reads as the coach's working plan.

    The autosave/deliver endpoints write *child* rows (prescriptions, weeks),
    which would otherwise leave ``Plan.modified`` stale — and ``_coach_working_plan``
    orders the bare designer/deliver redirect target by it. ``modified`` is
    ``auto_now``, so a plain ``save`` would stamp it; the UPDATE below sets it
    explicitly instead.

    One statement: ``modified`` and the live-sync ``sync_version`` (#709 PR 2)
    move together in a single UPDATE, so a poller can never see one without the
    other. The stamp is mirrored onto the instance for callers that read
    ``plan.modified`` after.

    LOCK ORDER: every caller inside a transaction holds the Plan row lock
    already (``plan_deliver`` runs it in autocommit, holding no other row lock,
    so it cannot invert the order either) (its own
    ``select_for_update(no_key=True)`` or ``record_plan_action``) before this
    runs, so the UPDATE's row lock is a re-entrant no-op and adds nothing to the
    Plan -> Session -> Prescription order. Don't call it before that lock in a
    path that goes on to lock a Session or Prescription.
    """
    now = timezone.now()
    bump_plan_sync(plan.pk, modified=now)
    plan.modified = now


def _bump_sync(plan):
    """Sync-only bump (#709 PR 2): advance ``sync_version``, leave ``modified``.

    For athlete-side writes (Finish, notes, settle) that change what the coach's
    grid and the athlete's page show but must not reorder the coach's "working
    plan" redirect, which sorts on ``Plan.modified``. Same lock-order contract
    as ``_touch_plan``: the Plan row is already locked by the caller.
    """
    bump_plan_sync(plan.pk)


def _cell_or_404(plan, pk):
    """A live ``Prescription`` cell of ``plan`` by pk, or ``Http404`` (P0).

    The fixed-lineup analogue of the old flat per-week prescription lookup: a
    cell is live iff its ``ExerciseSlot``, that slot's ``SessionSlot``, and
    its own ``Week`` are all live, and the slot's mesocycle belongs to ``plan``.
    """
    return get_object_or_404(
        Prescription,
        pk=pk,
        exercise_slot__session_slot__mesocycle__plan=plan,
        exercise_slot__deleted_at__isnull=True,
        exercise_slot__session_slot__deleted_at__isnull=True,
        week__deleted_at__isnull=True,
    )


_UNSET = object()


@login_required
@require_POST
def prescription_patch(request, plan_id, pk):
    """Patch one prescription cell (or a small batch of cells).

    ``exercise_id`` (optional) links the row's block-shared ``ExerciseSlot`` to
    a catalog ``Exercise`` (a UUID string) or unlinks it (``null``). Present, it
    wins and applies even when the name did not change (picking "Back Squat"
    onto a row already typed "Back Squat" only links). ABSENT, a name change
    unlinks — a free-text rename must not keep a stale catalog FK — and no name
    change leaves the link alone. So an old client that only echoes ``name``
    keeps working through a rolling deploy (it just unlinks on a rename). The
    whole edit is ONE undo step, recorded only when something actually changes.
    """
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    cell = _cell_or_404(plan, pk)
    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return HttpResponseBadRequest("Malformed JSON.")
    if not isinstance(payload, dict):
        return HttpResponseBadRequest("Expected a JSON object.")

    updates = {}
    for field, max_length in PATCHABLE_FIELDS.items():
        if field not in payload:
            continue
        value = payload[field]
        if not isinstance(value, str):
            return HttpResponseBadRequest(f"{field} must be a string.")
        if len(value) > max_length:
            return HttpResponseBadRequest(f"{field} is too long.")
        updates[field] = value

    # ``name`` is identity — the block-shared ``ExerciseSlot``'s (P0 fixed
    # lineup; the one-week swap fields are gone, Phase 2a — a substitution is
    # sub-line text now). The React client echoes the name on every blur, so
    # treat it as an edit only when it actually differs.
    new_name = None
    if "name" in payload:
        new_name = payload["name"]
        if not isinstance(new_name, str):
            return HttpResponseBadRequest("name must be a string.")
        if len(new_name) > 255:
            return HttpResponseBadRequest("name is too long.")

    # Catalog link: ``wanted`` is the requested ``exercise_id`` (``None`` =
    # unlink); ``_UNSET`` = the key was absent.
    wanted = _UNSET
    if "exercise_id" in payload:
        raw = payload["exercise_id"]
        if raw is None:
            wanted = None
        elif isinstance(raw, str):
            try:
                wanted = uuid.UUID(raw)
            except ValueError:
                return HttpResponseBadRequest(
                    "exercise_id must be a UUID string or null."
                )
            if not Exercise.objects.filter(pk=wanted).exists():
                return HttpResponseBadRequest("exercise_id is unknown.")
        else:
            return HttpResponseBadRequest("exercise_id must be a UUID string or null.")

    with transaction.atomic():
        # Decide against the row's state UNDER the plan lock (the same lock
        # ``record_plan_action`` takes): two overlapping picks must each see the
        # other's write, or the later one compares against a stale slot, writes
        # nothing and leaves no undo step.
        Plan.objects.select_for_update(no_key=True).filter(pk=plan.pk).first()
        # Rule B (#709), the same one ``cell_line_write`` enforces: the coach
        # never overwrites a line the athlete entered. This endpoint takes any
        # live cell by pk, so without the check a pk-addressed patch was a way
        # around it. Judged against the row as it is NOW, under the lock.
        cell.refresh_from_db()
        if "text" in updates and cell.athlete_authored:
            if updates["text"] == cell.text:
                # Unchanged text on a performance line: nothing to write.
                del updates["text"]
            elif cell.is_athlete_entered and cell.text.strip():
                first_name = (
                    (link_athlete_name(plan.relationship) or "").split() or [""]
                )[0] or "The athlete"
                return JsonResponse(
                    {
                        "ok": False,
                        "code": "athlete_line",
                        "error": (
                            f"{first_name} logged this line — your text wasn’t "
                            "saved over it."
                        ),
                        "athlete_first_name": first_name,
                    },
                    status=422,
                )
            elif cell.is_coach_set:
                # A coach set line's text is only ever changed through
                # `cell_line_write`: this endpoint would bypass the writer and
                # leave the old set counting.
                return JsonResponse(
                    {
                        "ok": False,
                        "code": "coach_set",
                        "error": "Edit this line in the grid.",
                    },
                    status=422,
                )
            else:
                # A blank athlete-entered sub-line. Only `cell_line_write`
                # applies the kind rules (cue vs coach set, the started-session
                # default) and the #703 handback capture; written here the
                # coach's text would read as the athlete's own performance line
                # and derive a set no coach action can remove (#727).
                return JsonResponse(
                    {
                        "ok": False,
                        "code": "blank_athlete_line",
                        "error": "Edit this line in the grid.",
                    },
                    status=422,
                )
        if "text" in updates and updates["text"] != cell.text:
            # The text changes, so the new-line token (if any) no longer names
            # the write that is latest on this cell.
            updates["client_token"] = ""
        slot = cell.exercise_slot
        slot.refresh_from_db()
        name_edit = new_name if new_name is not None and new_name != slot.name else None
        link_edit = _UNSET
        if wanted is not _UNSET:
            if wanted != slot.exercise_id:
                link_edit = wanted
        elif name_edit is not None and slot.exercise_id is not None:
            link_edit = None

        if updates or name_edit is not None or link_edit is not _UNSET:
            record_plan_action(plan, f"Edited {slot.name or 'exercise'}")
            if updates:
                for field, value in updates.items():
                    setattr(cell, field, value)
                cell.save(update_fields=list(updates))
            slot_fields = []
            if name_edit is not None:
                slot.name = name_edit
                slot_fields.append("name")
            if link_edit is not _UNSET:
                slot.exercise_id = link_edit
                slot_fields.append("exercise")
            if slot_fields:
                slot.save(update_fields=slot_fields)
                # #715: the row's new identity has no stored 1RM yet.
                meso_one_rm.refresh_after_identity_change(plan, [slot])
            _touch_plan(plan)
        # The stamp AFTER this write (#709 PR 2), read in the same transaction
        # so it is at least this write's bump: the client records it as the
        # freshness of the cell it just adopted (#718).
        sync_v = read_plan_sync(plan.pk)
    # Row-level reply + refreshed history: this endpoint records an undo action
    # but doesn't re-serialize the plan, so without `history` the client's undo
    # affordance would stay stale until the next full envelope.
    return JsonResponse(
        {
            "ok": True,
            "prescription": serialize_prescription(cell),
            "history": serialize_plan_history(plan),
            "sync_v": sync_v,
        }
    )


@login_required
@require_POST
def prescription_delete(request, plan_id, pk):
    """Soft-delete one exercise row — block-wide (P0 fixed-lineup cutover).

    A row's identity is now the ``ExerciseSlot`` shared across every week, so
    removing it removes the row from the **whole block**, not just the viewed
    week (the old per-week semantics). The cell (and its slot/week) must be
    live, or this 404s — including a double-delete of the same row. Response
    is pinned to the cell's own week, not necessarily the plan's current one,
    so the client reopens onto the grid it was editing.
    """
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    cell = _cell_or_404(plan, pk)
    week = cell.week
    with transaction.atomic():
        record_plan_action(plan, f"Deleted {cell.name or 'exercise'}")
        cell.exercise_slot.soft_delete()
        _touch_plan(plan)
    return JsonResponse({"ok": True, **serialize_plan(plan, week=week)})


def _new_block_wide_row(session, *, week_id_only=None):
    """Create one ``ExerciseSlot`` + a starter cell for every live week (P0/P2).

    Shared by ``session_add_exercise``'s two paths (unscoped "add exercise" and
    the P2 ``week_id``-scoped "add this week"): both create the same block-wide
    row — one ``ExerciseSlot`` on the day's ``SessionSlot`` plus one starter
    ``Prescription`` cell per live week of the mesocycle — so the loop lives
    here once. ``week_id_only`` is the P2 exception: when given, every created
    cell is ``skipped=True`` except that week's (the new row trains only that
    one week); when ``None`` (the plain unscoped add), every cell trains.
    Returns ``(exercise_slot, cells_by_week_id)``.
    """
    slot = session.session_slot
    next_order = (
        slot.exercise_slots.filter(deleted_at__isnull=True).aggregate(m=Max("order"))[
            "m"
        ]
        or 0
    ) + 1
    exercise_slot = ExerciseSlot.objects.create(
        session_slot=slot, name="New exercise", order=next_order
    )
    cells_by_week = {}
    for week in Week.objects.filter(
        mesocycle=session.week.mesocycle, deleted_at__isnull=True
    ):
        skipped = week_id_only is not None and week.pk != week_id_only
        # A new row's cells start BLANK (Phase 2a): spreadsheet parity — the
        # coach types whatever notation they use, no seeded numbers.
        cells_by_week[week.pk] = Prescription.objects.create(
            exercise_slot=exercise_slot,
            week=week,
            skipped=skipped,
        )
    return exercise_slot, cells_by_week


@login_required
@require_POST
def session_add_exercise(request, plan_id, pk):
    """Append a blank exercise row to a session — block-wide (P0 fixed-lineup cutover).

    Adding a row is now block-wide: creates one ``ExerciseSlot`` on the day's
    ``SessionSlot`` (shared block identity) plus a starter ``Prescription``
    cell on it for EVERY live week of the mesocycle — the new row appears as
    a blank cell across the whole block, not just the viewed week. The reply
    serializes the new slot's cell for the viewed session's own week.

    An optional JSON ``week_id`` (P2 "add this week", issue #440) scopes the
    new row to train only that one week: every created cell is
    ``skipped=True`` except ``week_id``'s. ``week_id`` must resolve to a live
    ``Week`` of THIS session's own mesocycle, or it's a 400 (a nonexistent or
    foreign week is a bad reference, not a 404 — same bad-reference convention
    as the other body-referenced ids) — never silently falling back to the unscoped,
    train-everywhere behavior. Omitting ``week_id`` entirely keeps the
    unscoped behavior byte-identical to before P2.
    """
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    session = get_object_or_404(
        Session,
        pk=pk,
        week__mesocycle__plan=plan,
        deleted_at__isnull=True,
        week__deleted_at__isnull=True,
    )
    week_id, bad = _body_week_id(request)
    if bad is not None:
        return bad
    target_week = None
    if week_id is not None:
        target_week = Week.objects.filter(
            pk=week_id, mesocycle=session.week.mesocycle, deleted_at__isnull=True
        ).first()
        if target_week is None:
            return JsonResponse(
                {"ok": False, "error": "week_id must be a live week of this block."},
                status=400,
            )
    with transaction.atomic():
        label = (
            f"Added exercise (Week {target_week.index} only)"
            if target_week is not None
            else "Added exercise"
        )
        record_plan_action(plan, label)
        exercise_slot, cells_by_week = _new_block_wide_row(
            session, week_id_only=target_week.pk if target_week is not None else None
        )
        target_id = target_week.pk if target_week is not None else session.week_id
        cell = cells_by_week.get(target_id)
        _touch_plan(plan)
    # Row-level reply + refreshed history (see prescription_patch).
    return JsonResponse(
        {
            "ok": True,
            "prescription": serialize_prescription(cell),
            "history": serialize_plan_history(plan),
        },
        status=201,
    )


@login_required
@require_POST
def session_add(request, plan_id):
    """Append a blank training day (with a starter row) to the plan — block-wide.

    "Add a day" is now block-wide (P0 fixed-lineup cutover): it creates one
    ``SessionSlot`` (the day's shared identity) plus a ``Session`` instance and
    a starter ``ExerciseSlot``+cell for EVERY live week of the mesocycle — the
    new day appears in every week's grid, not just the one being viewed. An
    optional ``week_id`` in the body pins which week's ``Session`` is returned
    — the multi-week switcher can open a week other than the live one, and the
    reply must reflect where the coach is looking (else a reload shows it on
    the wrong week). It defaults to ``current_week`` for the first-time-UX
    caller that predates the switcher. The week is scoped to the plan (a
    foreign week is a 404). Scoped + edit-gated like the other designer writes
    via ``_editable_plan_or_response`` (403 foreign, 402 over-limit). Returns
    the viewed week's new day in the grid's day shape so the client can append
    it without a reload.
    """
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    # An empty body (the pre-switcher callers post none) means "no week_id" —
    # fall back to the live week; a present-but-malformed body is a 400.
    week_id, bad = _body_week_id(request)
    if bad is not None:
        return bad
    if week_id is not None:
        week = get_object_or_404(
            Week, pk=week_id, mesocycle__plan=plan, deleted_at__isnull=True
        )
    else:
        week = current_week(plan)
    if week is None:
        return HttpResponseBadRequest("This plan has no week to add a day to.")
    meso = week.mesocycle
    # Allocate the next day_number/order under a row lock on the mesocycle (the
    # SessionSlot is block-wide, not per-week) so a double-click or two
    # concurrent submits can't read the same max and create duplicate "Day N"
    # slots. The explicit transaction is required: prod views run in
    # autocommit (ATOMIC_REQUESTS is inert here), so the lock must own its own
    # transaction to be held.
    with transaction.atomic():
        # Lock ordering: plan BEFORE any child row (undo/redo and the deletes,
        # e.g. week_delete, all lock the plan first, then touch weeks) — taking
        # the mesocycle lock first here could deadlock against them.
        Plan.objects.select_for_update(no_key=True).filter(pk=plan.pk).first()
        # STRENGTH (#611) — same-row allocation exclusion needs NO KEY, not
        # conflict with a deferred child-FK check at commit.
        Mesocycle.objects.select_for_update(no_key=True).filter(pk=meso.pk).first()
        # Mirrors ``week_add``'s own indexing (over ALL slots, deleted
        # included) so a soft-deleted day's number/order is never reused.
        agg = meso.session_slots.aggregate(
            max_order=Max("order"), max_day=Max("day_number")
        )
        next_order = (agg["max_order"] or 0) + 1
        next_day = (agg["max_day"] or 0) + 1
        record_plan_action(plan, f"Added Day {next_day}")
        slot = SessionSlot.objects.create(
            mesocycle=meso,
            day_number=next_day,
            name=f"Day {next_day}",
            order=next_order,
        )
        live_weeks = list(Week.objects.filter(mesocycle=meso, deleted_at__isnull=True))
        session = None
        for w in live_weeks:
            new_session = Session.objects.create(week=w, session_slot=slot)
            if w.pk == week.pk:
                session = new_session
        exercise_slot = ExerciseSlot.objects.create(
            session_slot=slot, name="New exercise", order=0
        )
        for w in live_weeks:
            # Blank starter cell (Phase 2a) — see ``_new_block_wide_row``.
            Prescription.objects.create(exercise_slot=exercise_slot, week=w)
        _touch_plan(plan)
    # Row-level reply + refreshed history (see prescription_patch).
    return JsonResponse(
        {
            "ok": True,
            "session": serialize_session(session),
            "history": serialize_plan_history(plan),
        },
        status=201,
    )


@login_required
@require_POST
def session_delete(request, plan_id, pk):
    """Soft-delete one training day — block-wide (P0 fixed-lineup cutover).

    A day's identity is now the ``SessionSlot`` shared across every week, so
    removing it removes the day from the **whole block** (cascading to its
    ``ExerciseSlot``s and every week's ``Session`` instance), not just the
    viewed week (the old per-week semantics). Any ``SessionLog``/``LoggedSet``
    the athlete already logged are untouched — preserving them is the point.
    The row (and its week) must be live, or this 404s. Response is pinned to
    the session's own week.
    """
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    session = get_object_or_404(
        Session,
        pk=pk,
        week__mesocycle__plan=plan,
        deleted_at__isnull=True,
        week__deleted_at__isnull=True,
    )
    week = session.week
    with transaction.atomic():
        record_plan_action(plan, f"Deleted Day {session.day_number}")
        session.session_slot.soft_delete()
        _touch_plan(plan)
    return JsonResponse({"ok": True, **serialize_plan(plan, week=week)})


def _parse_id_list(request):
    """A designer reorder POST's ``{"order": [...]}`` body, or a bare 400.

    Structural failures — malformed JSON, a non-object body, a missing/non-list
    ``order``, or a non-int entry — are asserted as a bare 400 (mirrors
    ``prescription_patch``'s ``HttpResponseBadRequest`` convention for
    structurally-invalid bodies), as opposed to the *semantic* id-set mismatch
    a caller checks afterward against the live rows it's reordering (which the
    spec promises as ``{"ok": false, "error": ...}``). ``bool`` is an ``int``
    subclass, so it's excluded explicitly — the same guard ``_body_week_id`` uses.
    """
    try:
        payload = json.loads(request.body or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None, HttpResponseBadRequest("Malformed JSON.")
    if not isinstance(payload, dict):
        return None, HttpResponseBadRequest("Expected a JSON object.")
    order = payload.get("order")
    if not isinstance(order, list) or not all(
        isinstance(item, int) and not isinstance(item, bool) for item in order
    ):
        return None, HttpResponseBadRequest("order must be a list of integers.")
    return order, None


@login_required
@require_POST
def session_reorder(request, plan_id, pk):
    """Reorder one session's exercise rows (dnd-kit designer, Phase 4, #403).

    Body ``{"order": [<cell ids>]}`` must be EXACTLY the viewed week's live row
    cells (``session.cells()``) — one entry per live row, no missing/extra/
    duplicate/foreign/soft-deleted id — in the new order; any mismatch is a 400
    ``{"ok": false, "error": ...}`` (see ``_parse_id_list`` for the structural-
    vs-semantic 400 split). P0 fixed-lineup cutover: row order lives on the
    ``ExerciseSlot`` (block-wide identity), so each posted cell id is mapped to
    its slot and the write reorders the row block-wide, not just this week —
    consistent, since a row's position was always shared block identity, never
    a per-week fact. Writes dense 0-based ``ExerciseSlot.order`` values
    matching the posted order. Idempotent: posting the current order is a 200
    no-op that still records one action (the client never sends a no-op post,
    so this is the simplest contract rather than a special case).
    """
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    session = get_object_or_404(
        Session,
        pk=pk,
        week__mesocycle__plan=plan,
        deleted_at__isnull=True,
        week__deleted_at__isnull=True,
    )
    order, bad = _parse_id_list(request)
    if bad is not None:
        return bad

    week = session.week
    with transaction.atomic():
        # Lock ordering: plan first (see session_add) — the live id set is read
        # under this lock so a concurrent write to the same session's rows
        # can't slip in between the read and this reorder's write.
        Plan.objects.select_for_update(no_key=True).filter(pk=plan.pk).first()
        live = list(session.cells())
        live_ids = [c.pk for c in live]
        if len(order) != len(live_ids) or set(order) != set(live_ids):
            return JsonResponse(
                {
                    "ok": False,
                    "error": "order must be exactly the session's exercises.",
                },
                status=400,
            )
        record_plan_action(plan, "Reordered exercises")
        slot_id_by_cell = {c.pk: c.exercise_slot_id for c in live}
        for index, cell_id in enumerate(order):
            ExerciseSlot.objects.filter(pk=slot_id_by_cell[cell_id]).update(order=index)
        _touch_plan(plan)
    return JsonResponse({"ok": True, **serialize_plan(plan, week=week)})


@login_required
@require_GET
def week_view(request, plan_id, week_id):
    """Serialize one week's grid so the designer can switch to it (multi-week).

    A pure read — viewing a week never changes which week is live or what delivery
    targets — so it is scoped by ownership only (404/403), **not** billing-gated:
    an over-limit coach keeps read access to every week. A week that isn't this
    plan's is a flat 404. Returns the same ``serialize_plan`` shape the page hydrates
    from, pinned to ``week`` (``viewing`` reports it back).
    """
    plan, forbidden = _coach_plan_or_forbidden(request, plan_id)
    if forbidden is not None:
        return forbidden
    week = get_object_or_404(
        Week, pk=week_id, mesocycle__plan=plan, deleted_at__isnull=True
    )
    return JsonResponse({"ok": True, **serialize_plan(plan, week=week)})


def _default_grid_mesocycle(plan):
    """The block that opens/grounds when nothing pins one explicitly.

    Shared by the P1 grid default (§2.7) and the agent's block scope (§4b,
    ``agent_propose``/``_reserve_plan_draft`` when the request carries no
    ``mesocycle_id``): the plan's first block by ``order`` — full stop.
    ``None`` only when the plan has no block at all.

    This is a genuine simplification versus the old ``current_week``-routed
    version, not just a rename: that one preferred the earliest-LIVE-week's
    block, falling back to the first block only when that block had no
    materialized weeks yet. Dropping the live-week detour means the answer no
    longer depends on which weeks happen to be materialized/deleted — "the
    plan's first block" is a single, stable fact, and it's what a coach
    opening a fresh designer/grid/agent run actually expects to land on.
    """
    return plan.mesocycles.order_by("order").first()


@login_required
@require_GET
def api_mesocycle_grid(request, plan_id):
    """The P1 multi-week table's data: every live day × row × week cell.

    A pure read (mirrors ``week_view``) — scoped by ownership only (404/403),
    **not** billing-gated: an over-limit coach keeps read access. Defaults to
    ``_default_grid_mesocycle`` (the plan's earliest-live-week block);
    ``?mesocycle=<id>`` views another block of the same plan (404 for one
    that doesn't belong to it, 400 for a non-integer). A plan with no block at
    all is a 404; a block with no materialized weeks yet returns a valid,
    empty-ish grid.
    """
    plan, forbidden = _coach_plan_or_forbidden(request, plan_id)
    if forbidden is not None:
        return forbidden
    mesocycle, bad = _grid_mesocycle_or_400(request, plan)
    if bad is not None:
        return bad
    return JsonResponse(
        {
            "ok": True,
            **serialize_mesocycle_grid(mesocycle, sync_v=plan.sync_version),
        }
    )


def _grid_mesocycle_or_400(request, plan):
    """The block a grid read targets: ``?mesocycle=<id>`` or the plan's default.

    Shared by ``api_mesocycle_grid`` and the live-sync poll so both resolve a
    block identically. Returns ``(mesocycle, None)`` or ``(None, 400 response)``;
    404s (foreign block, plan with no block) raise.
    """
    raw_mesocycle_id = request.GET.get("mesocycle")
    if raw_mesocycle_id is not None:
        try:
            mesocycle_id = int(raw_mesocycle_id)
        except (TypeError, ValueError):
            return None, HttpResponseBadRequest("mesocycle must be an integer.")
        return get_object_or_404(Mesocycle, pk=mesocycle_id, plan=plan), None
    mesocycle = _default_grid_mesocycle(plan)
    if mesocycle is None:
        raise Http404("This plan has no block yet.")
    return mesocycle, None


def _sync_since_or_400(request):
    """The client's last-seen ``sync_version`` from ``?v=``, or a 400.

    Returns ``(v, None)`` / ``(None, response)``. A bare ``int()`` would accept
    ``" 7 "`` and ``"+7"``; ``isdecimal`` keeps the contract to plain digits.
    """
    raw = request.GET.get("v", "")
    # 18 digits stays inside a signed bigint (and a JS safe integer's reach in
    # practice); a longer string is never a real stamp and would overflow the
    # database comparison's parameter, so it is a 400 rather than a 500.
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 18:
        return None, HttpResponseBadRequest("v must be a non-negative integer.")
    return int(raw), None


@login_required
@require_GET
@never_cache
def api_plan_sync(request, plan_id):
    """Live-sync poll for the designer (#709 PR 2): "did anything change?".

    ``?v=<last seen sync_v>`` (required). Unchanged costs exactly ONE query —
    the plan row with its relationship, enough for the same access rule as
    ``api_mesocycle_grid`` (``Plan.is_editable_by``; 404 unknown, 403 foreign) —
    so a tab polling every few seconds is cheap. Changed returns the whole grid
    (``serialize_mesocycle_grid``, whose own ``sync_v`` is read before its rows,
    so the stamp is never newer than the rows). Read-only and not
    billing-gated, like the grid read: an over-limit coach still sees live
    changes. The service worker never answers ``/meso/api/``, so this always
    reaches the network.
    """
    since, bad = _sync_since_or_400(request)
    if bad is not None:
        return bad
    plan = Plan.objects.select_related("relationship").filter(pk=plan_id).first()
    if plan is None:
        raise Http404("Unknown plan")
    if not plan.is_editable_by(request.user):
        return HttpResponseForbidden("You do not own this plan.")
    if plan.sync_version == since:
        return JsonResponse({"ok": True, "changed": False, "sync_v": plan.sync_version})
    mesocycle, bad = _grid_mesocycle_or_400(request, plan)
    if bad is not None:
        return bad
    grid = serialize_mesocycle_grid(mesocycle, sync_v=plan.sync_version)
    return JsonResponse(
        {"ok": True, "changed": True, "sync_v": grid["sync_v"], "grid": grid}
    )


@login_required
@require_POST
def week_add(request, plan_id):
    """Materialize the next week in the plan's active block and open onto it.

    The designer's "+ Add week": grows the block the coach is **viewing** by
    copying its latest week's grid (``Mesocycle.append_week``). The new week is
    live and editable immediately (programs are date-less; there's no "current"
    week it could preempt). Scoped + edit-gated like the other designer writes
    (403 foreign, 402 over-limit). Row-locks the mesocycle so two concurrent
    submits can't both read the same max index and collide on
    ``unique_week_index`` (explicit transaction — prod views run in
    autocommit). Returns the plan pinned to the new week so the client
    switches to it.

    The client posts ``mesocycle_id`` (the grid's open block); the ``plan=plan``
    filter is the security check, so a foreign block 404s. Lacking one, this
    falls back to ``_default_grid_mesocycle`` — the SAME default the grid itself
    opens on. It used to fall back to ``current_week(plan).mesocycle``, the
    earliest *live* week's block, which disagreed with the grid whenever the
    plan's first block had no materialized weeks: the coach saw an empty block 1
    but "+ Add week" appended to block 2, and the refetched grid still showed
    block 1 empty — the week was unreachable.
    """
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    # This body now SELECTS THE TARGET BLOCK (mesocycle_id), unlike the old
    # single-block plan — silently downgrading malformed JSON to `{}` (the
    # prior behavior) would add the week to the DEFAULT block instead of the
    # one the coach's client actually meant, and valid-but-non-object JSON
    # (e.g. `[]`) would reach `.get()` below and 500. A bodyless / form /
    # multipart post (no DECLARED JSON body) still means "use the default
    # block" — same `_body_week_id` convention just above (content_type !=
    # application/json, or an empty body, is absence, not an error; `apiPost`
    # always sets the JSON content-type even for `body: null`, which lands
    # empty here). A body that DOES declare itself JSON, though, is validated
    # strictly, same as `agent_propose`: malformed JSON or anything that
    # isn't an object fails loudly (400) before any write, rather than
    # silently landing on the default block or 500ing on `.get()`.
    if request.content_type == "application/json" and request.body:
        try:
            payload = json.loads(request.body)
        except json.JSONDecodeError:
            return HttpResponseBadRequest("Malformed JSON.")
        if not isinstance(payload, dict):
            return HttpResponseBadRequest("Expected a JSON object.")
    else:
        payload = {}
    mesocycle_id = payload.get("mesocycle_id")
    if mesocycle_id is not None:
        try:
            mesocycle_id = int(mesocycle_id)
        except (TypeError, ValueError):
            return HttpResponseBadRequest("mesocycle_id must be an integer.")
        mesocycle = get_object_or_404(Mesocycle, pk=mesocycle_id, plan=plan)
    else:
        mesocycle = _default_grid_mesocycle(plan)
    if mesocycle is None:
        return HttpResponseBadRequest("This plan has no block to add a week to.")
    with transaction.atomic():
        # Lock ordering: plan first (see session_add).
        Plan.objects.select_for_update(no_key=True).filter(pk=plan.pk).first()
        # Same block-allocation mutex and strength as session_add (#611).
        Mesocycle.objects.select_for_update(no_key=True).filter(pk=mesocycle.pk).first()
        # Mirrors ``Mesocycle.append_week``'s own indexing (over ALL weeks,
        # deleted included) so the recorded label matches the week it creates —
        # computed under the same lock, so there's no race between the two.
        next_index = (mesocycle.weeks.aggregate(m=Max("index"))["m"] or 0) + 1
        record_plan_action(plan, f"Added Week {next_index}")
        new_week = mesocycle.append_week()
        _touch_plan(plan)
    return JsonResponse({"ok": True, **serialize_plan(plan, week=new_week)}, status=201)


@login_required
@require_POST
def week_delete(request, plan_id, week_id):
    """Soft-delete one week (designer framework Phase 0, issue #401).

    ``week.soft_delete()`` stamps ``deleted_at`` on the target ``Week`` and
    cascades to its ``Session`` instances (P0 fixed-lineup cutover) — a
    session independently soft-deleted earlier stays deleted if a later undo
    restores this week, since the cascade only ever stamps still-live rows.
    Cells carry no ``deleted_at`` of their own; they're hidden via the join to
    this dead week regardless.

    One rule gates the action itself (400, not the row's own 404 — it exists
    and is live): the plan's **last remaining live week** can't be deleted (a
    plan always needs at least one). Any other live week is deletable —
    programs are date-less and the app no longer tracks a "current" week, so
    there's nothing left to make current first (docs/meso/remove-current-
    week-plan.md §2.8). Row-locks the plan and re-reads the row's liveness
    under that lock, so a concurrent second delete can't race the
    last-live-week count. Response is *not* pinned to a week —
    ``serialize_plan`` falls back to its own default (the plan's earliest live
    week), which the client uses to reopen even if the deleted week was the
    one being viewed.
    """
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    week = get_object_or_404(
        Week, pk=week_id, mesocycle__plan=plan, deleted_at__isnull=True
    )
    with transaction.atomic():
        Plan.objects.select_for_update(no_key=True).filter(pk=plan.pk).first()
        week.refresh_from_db()
        if week.deleted_at is not None:
            raise Http404("Week not found.")
        live_week_count = Week.objects.filter(
            mesocycle__plan=plan, deleted_at__isnull=True
        ).count()
        if live_week_count <= 1:
            return JsonResponse(
                {"ok": False, "error": "A plan needs at least one week."},
                status=400,
            )
        record_plan_action(plan, f"Deleted Week {week.index}")
        week.soft_delete()
        _touch_plan(plan)
    return JsonResponse({"ok": True, **serialize_plan(plan)})


@login_required
@require_POST
def week_reorder_sessions(request, plan_id, week_id):
    """Reorder one week's training days (dnd-kit designer, Phase 4, #403).

    Body ``{"order": [<session ids>]}`` must be EXACTLY the week's live session
    id set, in the new order — validation mirrors ``session_reorder`` (see
    ``_parse_id_list`` for the structural-vs-semantic 400 split). P0
    fixed-lineup cutover: a day's order lives on the ``SessionSlot``
    (block-wide identity, ``Session.order`` is now just a delegating
    property), so each posted session id is mapped to its slot and the write
    reorders the day block-wide, not just this week — consistent, since a
    day's position was always shared block identity. Writes dense 0-based
    ``SessionSlot.order`` values only; ``day_number``/``name`` stay untouched —
    "Day 1" keeps its label, since ``order`` is presentation order, not the
    day's identity.
    """
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    week = get_object_or_404(
        Week, pk=week_id, mesocycle__plan=plan, deleted_at__isnull=True
    )
    order, bad = _parse_id_list(request)
    if bad is not None:
        return bad

    with transaction.atomic():
        # Lock ordering: plan first (see session_add).
        Plan.objects.select_for_update(no_key=True).filter(pk=plan.pk).first()
        live = list(week.sessions.filter(deleted_at__isnull=True))
        live_ids = [s.pk for s in live]
        if len(order) != len(live_ids) or set(order) != set(live_ids):
            return JsonResponse(
                {"ok": False, "error": "order must be exactly the week's days."},
                status=400,
            )
        record_plan_action(plan, "Reordered days")
        slot_id_by_session = {s.pk: s.session_slot_id for s in live}
        for index, session_id in enumerate(order):
            SessionSlot.objects.filter(pk=slot_id_by_session[session_id]).update(
                order=index
            )
        _touch_plan(plan)
    return JsonResponse({"ok": True, **serialize_plan(plan, week=week)})


def _undo_redo_week_response(plan, week_id):
    """The (week, week) tuple to pin an undo/redo reply to (viewed-week rule).

    The posted ``week_id`` wins when it's still a live week of this plan (the
    coach stays where they were looking); otherwise ``serialize_plan`` falls
    back to the plan's current week — the case where the just-undone/redone
    action itself un-created or re-created the viewed week.
    """
    if week_id is None:
        return None
    return Week.objects.filter(
        pk=week_id, mesocycle__plan=plan, deleted_at__isnull=True
    ).first()


@login_required
@require_POST
def plan_title_patch(request, plan_id):
    """Rename a program from the designer header."""
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    payload, bad = _json_object_body(request)
    if bad is not None:
        return bad

    title = payload.get("title")
    if not isinstance(title, str):
        return JsonResponse(
            {"ok": False, "error": "title must be a string."}, status=400
        )
    title = title.strip()
    if not title:
        return JsonResponse({"ok": False, "error": "title is required."}, status=400)
    if len(title) > 255:
        return JsonResponse({"ok": False, "error": "title is too long."}, status=400)

    if title != plan.title:
        with transaction.atomic():
            record_plan_action(plan, "Renamed program")
            plan.title = title
            plan.save(update_fields=["title"])
            _touch_plan(plan)
    return JsonResponse(
        {
            "ok": True,
            "plan": {"title": plan.title},
            "history": serialize_plan_history(plan),
        }
    )


@login_required
@require_POST
def mesocycle_name_patch(request, plan_id, mesocycle_id):
    """Rename one of a program's blocks from the periodization view."""
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    mesocycle = get_object_or_404(Mesocycle, pk=mesocycle_id, plan=plan)
    payload, bad = _json_object_body(request)
    if bad is not None:
        return bad

    name = payload.get("name")
    if not isinstance(name, str):
        return JsonResponse(
            {"ok": False, "error": "name must be a string."}, status=400
        )
    name = name.strip()
    if not name:
        return JsonResponse({"ok": False, "error": "name is required."}, status=400)
    if len(name) > 255:
        return JsonResponse({"ok": False, "error": "name is too long."}, status=400)

    if name != mesocycle.name:
        with transaction.atomic():
            record_plan_action(plan, "Renamed block")
            mesocycle.name = name
            mesocycle.save(update_fields=["name"])
            _touch_plan(plan)
    return JsonResponse(
        {
            "ok": True,
            "mesocycle": {"id": mesocycle.pk, "name": mesocycle.name},
            "history": serialize_plan_history(plan),
        }
    )


@login_required
@require_POST
def session_slot_name_patch(request, plan_id, slot_id):
    """Rename one of a block's day columns from the designer table."""
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    slot = get_object_or_404(
        SessionSlot,
        pk=slot_id,
        mesocycle__plan=plan,
        deleted_at__isnull=True,
    )
    payload, bad = _json_object_body(request)
    if bad is not None:
        return bad

    name = payload.get("name")
    if not isinstance(name, str):
        return JsonResponse(
            {"ok": False, "error": "name must be a string."}, status=400
        )
    name = name.strip()
    if len(name) > 255:
        return JsonResponse({"ok": False, "error": "name is too long."}, status=400)

    if name != slot.name:
        with transaction.atomic():
            record_plan_action(plan, "Renamed day")
            slot.name = name
            slot.save(update_fields=["name"])
            _touch_plan(plan)
    return JsonResponse(
        {
            "ok": True,
            "day": {
                "session_slot_id": slot.pk,
                "name": slot.name,
                "day_number": slot.day_number,
            },
            "history": serialize_plan_history(plan),
        }
    )


@login_required
@require_POST
def api_plan_undo(request, plan_id):
    """Pop the plan's most recent undo action and restore it (Phase 1 op-log).

    Every mutating designer endpoint records one ``PlanAction`` — a plan-wide
    snapshot of editable state taken just before its write (``history.py``).
    This pops the max-seq undo row, pushes its mirror-image redo row (same
    seq+label, snapshot = the *current* state, so redo can put it right back),
    and restores the popped snapshot — flipping fields/``deleted_at`` only,
    never hard-deleting or recreating a row, so an undone add redoes onto the
    same pk and an undone delete resurfaces with its athlete's logs untouched.
    Optional JSON body ``{"week_id"}`` pins the reply's viewed week (see
    ``_undo_redo_week_response``). A snapshot referencing a row that no longer
    exists (history rot — soft delete bypassed) is a 409 that rolls back the
    whole attempt, leaving the stacks untouched.
    """
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    week_id, bad = _body_week_id(request)
    if bad is not None:
        return bad
    try:
        with transaction.atomic():
            Plan.objects.select_for_update(no_key=True).filter(pk=plan.pk).first()
            popped = (
                PlanAction.objects.filter(plan=plan, stack=PlanAction.Stack.UNDO)
                .order_by("-seq")
                .first()
            )
            if popped is None:
                return JsonResponse(
                    {"ok": False, "error": "Nothing to undo"}, status=400
                )
            restore_snapshot, seq, label = popped.snapshot, popped.seq, popped.label
            redo_snapshot = serialize_plan_snapshot(plan, restoring=restore_snapshot)
            popped.delete()
            PlanAction.objects.create(
                plan=plan,
                stack=PlanAction.Stack.REDO,
                seq=seq,
                label=label,
                snapshot=redo_snapshot,
            )
            restore_plan_snapshot(plan, restore_snapshot)
            _touch_plan(plan)
    except HistoryUnavailable:
        return JsonResponse({"ok": False, "error": "History unavailable"}, status=409)
    week = _undo_redo_week_response(plan, week_id)
    return JsonResponse({"ok": True, **serialize_plan(plan, week=week)})


@login_required
@require_POST
def api_plan_redo(request, plan_id):
    """Mirror of ``api_plan_undo``: pop the plan's min-seq redo row and re-apply it."""
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    week_id, bad = _body_week_id(request)
    if bad is not None:
        return bad
    try:
        with transaction.atomic():
            Plan.objects.select_for_update(no_key=True).filter(pk=plan.pk).first()
            popped = (
                PlanAction.objects.filter(plan=plan, stack=PlanAction.Stack.REDO)
                .order_by("seq")
                .first()
            )
            if popped is None:
                return JsonResponse(
                    {"ok": False, "error": "Nothing to redo"}, status=400
                )
            restore_snapshot, seq, label = popped.snapshot, popped.seq, popped.label
            undo_snapshot = serialize_plan_snapshot(plan, restoring=restore_snapshot)
            popped.delete()
            PlanAction.objects.create(
                plan=plan,
                stack=PlanAction.Stack.UNDO,
                seq=seq,
                label=label,
                snapshot=undo_snapshot,
            )
            restore_plan_snapshot(plan, restore_snapshot)
            _touch_plan(plan)
    except HistoryUnavailable:
        return JsonResponse({"ok": False, "error": "History unavailable"}, status=409)
    week = _undo_redo_week_response(plan, week_id)
    return JsonResponse({"ok": True, **serialize_plan(plan, week=week)})


def _json_object_body(request):
    """The request's JSON object body, tolerantly parsed (P2 exceptions, #440).

    A real client always posts ``application/json`` — even a bodyless write
    sets an explicit empty/`null` JSON body (mirrors ``apiPost``). A bodyless
    or non-JSON POST (a bare ``client.post(url)`` with no ``data=``, or a
    form/multipart body) carries no JSON payload at all, so it's treated as
    ``{}`` rather than a parse error (same content-type guard as
    ``_body_week_id``) — the multipart test client still sends a *non-empty*
    trailing-boundary body for a bodyless post, so checking ``content_type``
    first (not just "is the body truthy") is required. A *declared* JSON body
    that fails to parse, or isn't an object, is a 400.
    """
    if request.content_type != "application/json" or not request.body:
        return {}, None
    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None, JsonResponse({"ok": False, "error": "Malformed JSON."}, status=400)
    if not isinstance(payload, dict):
        return None, JsonResponse(
            {"ok": False, "error": "Expected a JSON object."}, status=400
        )
    return payload, None


def _reap_empty_pending_log(log, *, by_coach=False):
    """Delete ``log`` if it now holds nothing at all. Returns whether it went.

    ``_scroll_hint``, ``_athlete_default_plan_id`` and ``serialize_recent_logs``
    all read ANY ``SessionLog`` as athlete activity, so a log with no sets and no
    notes is not harmless — it keeps moving the athlete's last-trained week and
    polluting recent-log grounding, for work that was mistyped and cleared, or
    never landed at all.

    Only PENDING, only with no notes, only with no remaining sets. A DONE log is
    a finished performance and is never reaped, and neither is one carrying the
    athlete's notes — those hold information even with zero sets.

    A coach action (``by_coach``) reaps only a log its own set opened
    (``opened_by_coach``): an athlete-started log (created by their blur or the
    log endpoint, or one they dated or annotated since) is theirs even when
    empty (#719.1). The athlete's own paths are unchanged.
    """
    if by_coach and not log.opened_by_coach:
        return False
    if (
        log.status != SessionLog.Status.PENDING
        or (log.notes or "").strip()
        or log.sets.exists()
    ):
        return False
    log.delete()
    return True


@login_required
@require_POST
def prescription_skip(request, plan_id, pk):
    """Toggle a cell's one-week ``skipped`` exception (P2 exceptions, issue #440).

    Body ``{"skipped": <bool>}`` — required; a missing or non-bool value is a
    400 ``{"ok": false, ...}`` rather than a silent no-op. Renders as the
    grid's em-dash cell (``skipped=True``) without touching any other week's
    cell or the block-shared ``ExerciseSlot``.
    """
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    cell = _cell_or_404(plan, pk)
    payload, bad = _json_object_body(request)
    if bad is not None:
        return bad

    skipped = payload.get("skipped")
    if not isinstance(skipped, bool):
        return JsonResponse(
            {"ok": False, "error": "skipped must be a boolean."}, status=400
        )
    if cell.line != 0:
        return JsonResponse(
            {
                "ok": False,
                "code": "not_line_zero",
                "error": (
                    "Only an exercise's prescription line can be skipped, "
                    "not one of its sub-lines."
                ),
            },
            status=422,
        )

    with transaction.atomic():
        # Plan lock first (``record_plan_action`` takes it), then Session, then
        # the Prescription — decisions.md § Row-lock order.
        record_plan_action(
            plan, f"Skipped {cell.name}" if skipped else f"Restored {cell.name}"
        )
        if plan.athlete is not None:
            # The same Session lock ``cell_line_write`` takes, so an un-skip's
            # re-derive can't interleave with the athlete's blur.
            Session.objects.select_for_update(of=("self",)).filter(
                week=cell.week,
                session_slot=cell.exercise_slot.session_slot,
                deleted_at__isnull=True,
            ).first()
        was_skipped = (
            Prescription.objects.filter(pk=cell.pk)
            .values_list("skipped", flat=True)
            .first()
        )
        cell.skipped = skipped
        cell.save(update_fields=["skipped"])
        # Skipping deliberately does NOT touch already-derived LoggedSets.
        # Skipping a row the athlete has already performed does not un-perform
        # it: this codebase's settled position is that a set logged against a
        # since-skipped cell is HISTORY, not draft state, and wiping it would
        # silently destroy the athlete's record. A parsed set is no different
        # from a structured (legacy) one here. `_upsert_parsed_set` also won't
        # mint a NEW set for a row that is currently skipped. Un-skipping DOES
        # re-derive (#717): edits made to the row's lines while it was skipped
        # (a coach set line cleared by the writer, an athlete's typed text)
        # left set lines without their sets.
        if was_skipped and not skipped:
            _rederive_unskipped_row(plan, cell)
        _touch_plan(plan)
    return JsonResponse({"ok": True, "history": serialize_plan_history(plan)})


def _session_log_payload(session, athlete):
    """The designer's ``session_log`` for one day's session (#756).

    ``{"session_id", "logged", "date"}``: ``logged`` says whether a log exists
    for the athlete and ``date`` is its date (None when it has none), so "no
    log" and "a log whose date is NULL" can be told apart. The designer shows or
    hides its workout-date control from a write's own response. ``None`` when
    there is no athlete or no live session (a template, a row with no live
    day). Reads the newest log by the shared rule (``models.newest_session_logs``).
    """
    if athlete is None or session is None:
        return None
    rows = list(
        newest_session_logs(session, athlete).values_list("date", flat=True)[:1]
    )
    return {
        "session_id": session.pk,
        "logged": bool(rows),
        "date": rows[0].isoformat() if rows and rows[0] else None,
    }


@login_required
@require_POST
def cell_line_write(request, plan_id, slot_id):
    """Upsert one freeform (week × line) cell of an exercise row (Phase 2a, #709).

    The sub-line write path (plan §2.3/§2.6): a row's per-week stack is
    sparse, so the client addresses a cell by ``(exercise_slot, week, line)``
    rather than pk — the cell may not exist yet. Body
    ``{"week_id", "line", "text", "intent"?, "kind"?}``; the row is
    ``get_or_create``d and its text set (blank text clears the sub-line in
    place — spreadsheet semantics, never a delete). ``line`` 0 is allowed
    (it's just the prescription line, pre-created by every constructive
    write, so the get half hits). Line > ``MAX_CELL_LINE`` is a 400.

    Replaces the retired one-week ``prescription_swap`` endpoint: a
    substitution is typed into a sub-line now, not stored as a field.

    A sub-line is one of three kinds (see ``Prescription.athlete_authored``): a
    cue, an athlete set line, or a coach set line — a set the coach logged for
    the athlete. This endpoint never overwrites an athlete's line:

    * ``intent: "new"`` says the client believed the line empty. If it holds
      different text by now (the athlete typed there first), the write lands on
      the next free line instead and the response says ``relocated_from``.
      That relocation exists so text is never lost; the optional ``token``
      (1-64 chars, meaningful only with ``intent: "new"``) makes it safe to
      REPLAY. A repeat of a write that already landed — its response was lost
      — is found by its token, answered with the cell it made, and writes
      nothing, instead of relocating again onto a second line. Two different
      tokens with identical text are two sets.
    * Otherwise a CHANGED write to an athlete-entered line is a 422
      ``code: "athlete_line"`` and nothing is written (the mirror of #524's
      refusal of an athlete overwriting a coach cue); an unchanged one is a 200
      no-op with no ``PlanAction``.

    ``kind`` is the designer's cue/set chip. ``"set"`` makes the line a coach
    set line (422 ``not_a_set`` if the text doesn't read as a set, ``no_athlete``
    on a template or an unstarted-session-less row, ``skipped`` on a skipped
    exercise); ``"cue"`` makes it a cue. Without ``kind`` an edit keeps its
    kind, and a NEW line becomes a coach set line only when the athlete has
    already started the session and the text unambiguously reads as one set
    (``parsing.reads_as_one_set``) — otherwise it stays a cue, so ``3x5``
    never turns into a logged set by accident.

    A coach set line derives its ``LoggedSet`` through ``_upsert_parsed_set``,
    the same writer the athlete's blur uses, so it counts everywhere the
    athlete's own sets count. It never changes a log's status, and never fires
    the athlete's ``set_logged`` event (the coach, not the athlete, entered it).
    """
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    slot = get_object_or_404(
        ExerciseSlot,
        pk=slot_id,
        session_slot__mesocycle__plan=plan,
        deleted_at__isnull=True,
        session_slot__deleted_at__isnull=True,
    )
    payload, bad = _json_object_body(request)
    if bad is not None:
        return bad

    week_id = payload.get("week_id")
    if not isinstance(week_id, int) or isinstance(week_id, bool):
        return JsonResponse(
            {"ok": False, "error": "week_id must be an integer."}, status=400
        )
    week = Week.objects.filter(
        pk=week_id,
        mesocycle=slot.session_slot.mesocycle,
        deleted_at__isnull=True,
    ).first()
    if week is None:
        return JsonResponse(
            {"ok": False, "error": "week_id must be a live week of this block."},
            status=400,
        )
    line = payload.get("line")
    if not isinstance(line, int) or isinstance(line, bool) or line < 0:
        return JsonResponse(
            {"ok": False, "error": "line must be a non-negative integer."}, status=400
        )
    if line > MAX_CELL_LINE:
        return JsonResponse({"ok": False, "error": "line is too large."}, status=400)
    text = payload.get("text")
    if not isinstance(text, str):
        return JsonResponse(
            {"ok": False, "error": "text must be a string."}, status=400
        )
    if len(text) > PATCHABLE_FIELDS["text"]:
        return JsonResponse({"ok": False, "error": "text is too long."}, status=400)
    intent = payload.get("intent")
    if intent is not None and intent not in ("new", "edit"):
        return JsonResponse(
            {"ok": False, "error": 'intent must be "new" or "edit".'}, status=400
        )
    kind = payload.get("kind")
    if kind is not None and kind not in ("set", "cue"):
        return JsonResponse(
            {"ok": False, "error": 'kind must be "set" or "cue".'}, status=400
        )
    if kind is not None and line == 0:
        return JsonResponse(
            {"ok": False, "error": "kind only applies to a sub-line."}, status=400
        )
    token = payload.get("token")
    if token is not None and (not isinstance(token, str) or not 1 <= len(token) <= 64):
        return JsonResponse(
            {"ok": False, "error": "token must be a string of 1 to 64 characters."},
            status=400,
        )
    # Only a new-line write is replayable (see the replay check below).
    # A blank write is never a new line: nothing to place, so it never relocates.
    new_intent = intent == "new" and bool(text.strip())
    write_token = token if (new_intent and token) else ""

    athlete = plan.athlete  # None on a template
    exercise_label = slot.name or "exercise"

    def refuse(code, error, **extra):
        # 422 bodies always carry the whole cell as the server sees it, so the
        # designer can show what is really there instead of what it typed.
        return JsonResponse(
            {
                "ok": False,
                "code": code,
                "error": error,
                "grid_cell": serializers.grid_cell_for(slot, week),
                # #709 PR 2: always called inside the write's transaction, so
                # this is the stamp as that transaction sees it (a refusal
                # bumps nothing, but its ``grid_cell`` is a fresh read the
                # client may adopt, and it needs the stamp to rank it, #718).
                "sync_v": read_plan_sync(plan.pk),
                **extra,
            },
            status=422,
        )

    with transaction.atomic():
        # LOCK ORDER (#562) — the Plan row, then the Session row, then the
        # Prescriptions, per ``docs/meso/decisions.md`` ("Row-lock order") and
        # the same order ``athlete_cell_write`` takes. `record_plan_action`
        # below takes the Plan lock too (a no-op re-acquire once it's held), so
        # this line exists to move the acquisition AHEAD of any Prescription
        # read or write under it.
        Plan.objects.select_for_update(no_key=True).filter(pk=plan.pk).first()
        # The Session lock serializes this write against the athlete's blur on
        # the same line: both read the line's text, decide what it means, and
        # write — without it the coach could judge a line blank that the athlete
        # filled a moment ago. Only a plan with an athlete has sessions that
        # take logged sets, and a row with no live session has nothing to lock.
        session = None
        if athlete is not None:
            session = (
                Session.objects.select_for_update(of=("self",))
                .filter(
                    week=week,
                    session_slot=slot.session_slot,
                    deleted_at__isnull=True,
                )
                .first()
            )
        line_zero = Prescription.objects.filter(
            exercise_slot=slot, week=week, line=0
        ).first()
        existing = Prescription.objects.filter(
            exercise_slot=slot, week=week, line=line
        ).first()
        relocated_from = None

        # The token is a handle for the line a new-line write created (#709);
        # see `athlete_cell_write`. A match means the first post may have
        # relocated and committed with its response lost; relocating AGAIN
        # would put the same text on two lines and count its set twice.
        #   (a) same text: a replay — nothing is written, no PlanAction, the
        #       writer doesn't run;
        #   (b) new text and the line is still the coach's own: an EDIT of that
        #       line, with no relocation;
        #   (c) the athlete has taken the line since: the normal new-line flow.
        edit_prior = False
        if write_token:
            prior = Prescription.objects.filter(
                exercise_slot=slot, week=week, client_token=write_token
            ).first()
            if prior is not None and prior.text == text:
                body = {
                    "ok": True,
                    "cell": _coach_cell_payload(prior, slot, week),
                    "grid_cell": serializers.grid_cell_for(slot, week),
                    "history": serialize_plan_history(plan),
                    "sync_v": read_plan_sync(plan.pk),
                }
                if (replayed_log := _session_log_payload(session, athlete)) is not None:
                    body["session_log"] = replayed_log
                if prior.line != line:
                    body["relocated_from"] = line
                return JsonResponse(body)
            if prior is not None and not prior.is_athlete_entered:
                edit_prior = True
                if prior.line != line:
                    relocated_from = line
                line, existing = prior.line, prior

        if (
            not edit_prior
            and existing is not None
            and existing.text.strip()
            and existing.text != text
        ):
            if new_intent:
                # The client believed this line empty and it is not (the
                # athlete, or another tab, got there first). Never overwrite:
                # land on the next free line.
                later = {
                    c.line: c.text
                    for c in Prescription.objects.filter(
                        exercise_slot=slot, week=week, line__gt=line
                    )
                }
                free = next(
                    (
                        n
                        for n in range(line + 1, MAX_CELL_LINE + 1)
                        if not later.get(n, "").strip()
                    ),
                    None,
                )
                if free is None:
                    return refuse(
                        "no_free_line",
                        "There is no free line left on this exercise.",
                    )
                relocated_from, line = line, free
                existing = Prescription.objects.filter(
                    exercise_slot=slot, week=week, line=line
                ).first()
            elif existing.is_athlete_entered:
                first_name = (
                    (link_athlete_name(plan.relationship) or "").split() or [""]
                )[0] or "The athlete"
                return refuse(
                    "athlete_line",
                    f"{first_name} logged this line — your text wasn’t saved over it.",
                    athlete_first_name=first_name,
                )
        elif (
            existing is not None
            and existing.is_athlete_entered
            and existing.text.strip()
        ):
            # Unchanged text on the athlete's own line: the designer re-posts a
            # cell it merely focused. Nothing to record, nothing to write.
            unchanged_body = {
                "ok": True,
                "cell": _coach_cell_payload(existing, slot, week),
                "grid_cell": serializers.grid_cell_for(slot, week),
                "history": serialize_plan_history(plan),
                "sync_v": read_plan_sync(plan.pk),
            }
            if (log_now := _session_log_payload(session, athlete)) is not None:
                unchanged_body["session_log"] = log_now
            return JsonResponse(unchanged_body)

        was_coach_set = existing is not None and existing.is_coach_set

        # What kind of line this write leaves behind.
        if line == 0:
            new_is_set = False
        elif kind == "set":
            if not parsing.performed_set_values(text):
                return refuse(
                    "not_a_set",
                    "That line doesn’t read as a set (e.g. 225 x 5), so it stays a cue.",
                )
            if athlete is None or session is None:
                return refuse("no_athlete", "Only a client’s program can log sets.")
            if line_zero is not None and line_zero.skipped:
                return refuse(
                    "skipped",
                    "This exercise is skipped this week, so it can’t take a set.",
                )
            new_is_set = True
        elif kind == "cue" or not text.strip():
            new_is_set = False  # a blank line is free
        elif (
            existing is not None
            and existing.text.strip()
            and not existing.is_athlete_entered
        ):
            new_is_set = was_coach_set  # an edit keeps its kind
        else:
            # A new line: absent, blank, or a blank athlete line. A coach's text
            # is a logged set only once the athlete has started the session and
            # it unambiguously reads as ONE set; everything else is a cue.
            started = (
                athlete is not None
                and session is not None
                and newest_session_logs(session, athlete).exists()
            )
            new_is_set = bool(
                started
                and not (line_zero is not None and line_zero.skipped)
                and parsing.reads_as_one_set(text)
            )

        # A blank athlete line being taken over is captured as the athlete's row
        # so a later undo hands it back (#703). Text on an athlete line is never
        # overwritten above, so only a blank one can reach here.
        taken_from_athlete = (
            [existing.pk]
            if existing is not None and existing.is_athlete_entered
            else ()
        )
        if new_is_set and not was_coach_set:
            label = f"Logged a set on {exercise_label}"
        elif kind == "cue" and was_coach_set:
            label = f"Made a cue on {exercise_label}"
        else:
            label = f"Edited {exercise_label}"
        record_plan_action(plan, label, athlete_cell_pks=taken_from_athlete)
        previous_text = existing.text if existing is not None else ""
        cell, _created = Prescription.objects.get_or_create(
            exercise_slot=slot, week=week, line=line
        )
        cell.text = text
        cell.athlete_authored = new_is_set
        cell.entered_by_coach = new_is_set
        # Cleared only when the text actually changes (an unchanged repair
        # re-post must keep the handle a replay needs).
        if write_token:
            cell.client_token = write_token
            # A token found on a line that changed hands (case c) stays with
            # this write, never with both lines.
            if prior is not None and prior.pk != cell.pk:
                Prescription.objects.filter(pk=prior.pk).update(client_token="")
        elif text != previous_text:
            cell.client_token = ""
        cell.save(
            update_fields=[
                "text",
                "athlete_authored",
                "entered_by_coach",
                "client_token",
            ]
        )
        # A coach set line (or one that just stopped being one) derives its
        # LoggedSet through the SAME writer the athlete's blur uses — this is
        # the one place the "what set does this text make" rule lives. For a
        # plain cue edit nothing derives and nothing is touched: a cue never
        # owned a set, and an athlete-entered line is never reached here.
        if athlete is not None and session is not None and line >= 1:
            if was_coach_set or new_is_set:
                if line_zero is None:
                    line_zero, _ = Prescription.objects.get_or_create(
                        exercise_slot=slot, week=week, line=0
                    )
                sets_before = _line_sets(session, athlete, cell)
                _upsert_parsed_set(
                    session,
                    athlete,
                    line_zero,
                    cell,
                    previous_text=previous_text,
                    unit=plan.unit,
                    by_coach=True,
                )
                # Someone is working on this log, so settle (5b) shouldn't
                # finish it from under them. The bump can only delay settle,
                # never produce a wrong status — this path never sets one.
                if not connection.needs_rollback and (
                    text != previous_text
                    or _line_sets(session, athlete, cell) != sets_before
                ):
                    SessionLog.objects.filter(session=session, athlete=athlete).update(
                        last_activity_at=timezone.now()
                    )
        _touch_plan(plan)
        # The stamp after this write's own bump, read in the same transaction
        # (#709 PR 2): the designer records it against this cell (#718).
        sync_v = read_plan_sync(plan.pk)
        # #756: the day's log date as this write left it (a blanked set may have
        # reaped the log it opened), so the designer shows or hides its
        # workout-date control without a reload.
        session_log = _session_log_payload(session, athlete)
    body = {
        "ok": True,
        "cell": _coach_cell_payload(cell, slot, week),
        "grid_cell": serializers.grid_cell_for(slot, week),
        "history": serialize_plan_history(plan),
        "sync_v": sync_v,
    }
    if session_log is not None:
        body["session_log"] = session_log
    if relocated_from is not None:
        body["relocated_from"] = relocated_from
    return JsonResponse(body)


def _coach_cell_payload(cell, slot, week):
    """The ``cell`` object of a coach sub-line write response."""
    return {
        "id": cell.pk,
        "exercise_slot_id": slot.pk,
        "week_id": week.pk,
        "line": cell.line,
        "text": cell.text,
        "athlete_authored": cell.athlete_authored,
        "entered_by_coach": cell.entered_by_coach,
    }


def _log_date_refusal(plan, user):
    """The refusal ``session_log_date`` owes for this plan row, or None.

    One helper, called twice: once on the unlocked read (cheap early refusal)
    and again on the Plan row once it is locked, which is the one that counts.
    """
    if not plan.is_editable_by(user):
        return _coach_message_error("You do not own this plan.", 403)
    if not billing_access.can_edit_plan(plan):
        return _coach_message_error(
            "You're over your plan's athlete limit. Re-subscribe or end a "
            "relationship to keep editing.",
            402,
            over_limit=True,
        )
    if plan.status == Plan.Status.ARCHIVED:
        # An archived program is read-only history: its logs are not the
        # coach's to re-date (nor the athlete's, see ``_athlete_session_or_404``).
        return _coach_message_error("This program is archived.", 409)
    if plan.athlete is None:
        return _coach_message_error("Only a client's program has logged workouts.", 409)
    return None


def _coach_message_error(message, status, **extra):
    """A coach-side JSON error carrying both ``error`` and a readable ``message``."""
    return JsonResponse(
        {"ok": False, "error": message, "message": message, **extra}, status=status
    )


@login_required
@require_POST
def session_log_date(request, plan_id, pk):
    """Move the workout date of the athlete's log for one session (#756).

    Body ``{"date": "YYYY-MM-DD"}``. The coach who types an athlete's sets
    from the designer dates them here: ``_upsert_parsed_set`` stamps a new log
    with today, and a coach backfilling a spreadsheet needs it in the past.

    Same gate as ``cell_line_write``: the coach's own editable plan (not over
    the seat limit), live session of that plan, and a plan with an athlete (a
    template has no log). Every error is JSON with a readable ``message``. The
    date is validated first (``_parse_workout_date``: ISO, not in the future);
    a past date is always fine.

    Locks Plan then Session (the app-wide order), then moves the date on the
    NEWEST log for ``(session, plan.athlete)``. No log is a 409 and creates
    nothing: a date alone never mints a log (the empty-PENDING-log invariant).
    ``status`` and ``opened_by_coach`` are untouched, no ``PlanAction`` is
    written (it is not a plan edit, and undo must never move athlete data), and
    ``last_activity_at`` plus the live-sync stamp move only when the date
    actually changed, so a re-post is a quiet no-op. The date can turn the log
    BACKDATED, which is what lets the short settle period apply.
    """
    plan = Plan.objects.select_related("relationship").filter(pk=plan_id).first()
    if plan is None:
        return _coach_message_error("Unknown plan.", 404)
    refusal = _log_date_refusal(plan, request.user)
    if refusal is not None:
        return refusal
    try:
        payload = json.loads(request.body or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _coach_message_error("Malformed JSON.", 400)
    if not isinstance(payload, dict):
        return _coach_message_error("Expected a JSON object.", 400)
    new_date, date_error = _parse_workout_date(payload.get("date"))
    if date_error is None and new_date is None:
        date_error = "A date is required."
    if date_error:
        return _coach_message_error(date_error, 400)

    with transaction.atomic():
        # LOCK ORDER (#588): Plan, then Session, like every athlete/coach log write.
        # The checks above ran on an unlocked read, and a relationship end that
        # archives the plan can commit while this request waits for the lock:
        # judge the FRESHLY LOCKED row, with the very same checks.
        # ``of=("self",)``: ``relationship`` is a nullable FK, so the
        # ``select_related`` is a LEFT OUTER JOIN, and PostgreSQL refuses a row
        # lock on the nullable side of one (a 500 on every call; SQLite drops
        # the clause, so only test_past_date_756_postgres.py sees it).
        plan = (
            Plan.objects.select_for_update(no_key=True, of=("self",))
            .select_related("relationship")
            .filter(pk=plan.pk)
            .first()
        )
        if plan is None:
            return _coach_message_error("Unknown plan.", 404)
        refusal = _log_date_refusal(plan, request.user)
        if refusal is not None:
            return refusal
        athlete = plan.athlete
        session = (
            Session.objects.select_for_update(of=("self",))
            .filter(
                pk=pk,
                week__mesocycle__plan=plan,
                deleted_at__isnull=True,
                week__deleted_at__isnull=True,
            )
            .first()
        )
        if session is None:
            return _coach_message_error("Unknown session.", 404)
        log = newest_session_logs(session, athlete).first()
        if log is None:
            return _coach_message_error("Nothing is logged for this day yet.", 409)
        if log.date != new_date:
            SessionLog.objects.filter(pk=log.pk).update(
                date=new_date, last_activity_at=timezone.now()
            )
            _touch_plan(plan)
        sync_v = read_plan_sync(plan.pk)
    return JsonResponse(
        {
            "ok": True,
            "session_log": {
                "session_id": session.pk,
                "logged": True,
                "date": new_date.isoformat(),
            },
            "sync_v": sync_v,
        }
    )


@login_required
@require_POST
def exercise_slot_patch(request, plan_id, slot_id):
    """Patch a row's per-exercise columns — Tempo / Rest / instructions (D2).

    These are block-wide row attributes (one value across every week), so they
    live on the ``ExerciseSlot``, not a cell. Body: any of
    ``{"tempo", "rest", "note"}`` as strings (see ``SLOT_PATCHABLE_FIELDS``
    caps). Unknown keys are ignored, matching ``prescription_patch``.
    """
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    slot = get_object_or_404(
        ExerciseSlot,
        pk=slot_id,
        session_slot__mesocycle__plan=plan,
        deleted_at__isnull=True,
        session_slot__deleted_at__isnull=True,
    )
    payload, bad = _json_object_body(request)
    if bad is not None:
        return bad

    updates = {}
    for field, max_length in SLOT_PATCHABLE_FIELDS.items():
        if field not in payload:
            continue
        value = payload[field]
        if not isinstance(value, str):
            return JsonResponse(
                {"ok": False, "error": f"{field} must be a string."}, status=400
            )
        if len(value) > max_length:
            return JsonResponse(
                {"ok": False, "error": f"{field} is too long."}, status=400
            )
        updates[field] = value

    if updates:
        with transaction.atomic():
            record_plan_action(plan, f"Edited {slot.name or 'exercise'}")
            for field, value in updates.items():
                setattr(slot, field, value)
            slot.save(update_fields=list(updates))
            _touch_plan(plan)
    return JsonResponse(
        {
            "ok": True,
            "row": {
                "exercise_slot_id": slot.pk,
                "tempo": slot.tempo,
                "rest": slot.rest,
                "note": slot.note,
            },
            "history": serialize_plan_history(plan),
        }
    )


@login_required
@require_POST
def prescription_fill(request, plan_id, pk):
    """Copy a coach-authored text stack to sibling weeks of the same row (P2, #440).

    Body OPTIONAL ``{"week_ids": [<int>...]}`` — the target weeks; absent or
    empty means every OTHER live week of this cell's ``exercise_slot``. Copies
    the row's coach-owned freeform stack for the source week (line 0 + sub-lines,
    Phase 2a); athlete-authored source lines are ignored, and athlete-authored
    target lines are never overwritten or blanked. A target week's stale higher
    coach sub-lines are blanked in place (spreadsheet semantics), never deleted.
    """
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    cell = _cell_or_404(plan, pk)
    payload, bad = _json_object_body(request)
    if bad is not None:
        return bad

    week_ids = payload.get("week_ids")
    if week_ids is not None:
        if not isinstance(week_ids, list) or not all(
            isinstance(w, int) and not isinstance(w, bool) for w in week_ids
        ):
            return JsonResponse(
                {"ok": False, "error": "week_ids must be a list of integers."},
                status=400,
            )

    target_weeks = Week.objects.filter(
        mesocycle=cell.exercise_slot.session_slot.mesocycle,
        deleted_at__isnull=True,
    ).exclude(pk=cell.week_id)
    if week_ids:
        target_weeks = target_weeks.filter(pk__in=week_ids)
    target_weeks = list(target_weeks)

    source_lines = {
        c.line: c.text
        for c in Prescription.objects.filter(
            exercise_slot_id=cell.exercise_slot_id,
            week_id=cell.week_id,
            athlete_authored=False,
        )
    }
    max_source_line = max(source_lines) if source_lines else 0

    with transaction.atomic():
        record_plan_action(plan, f"Filled {cell.name} across weeks")
        for week in target_weeks:
            for line, text in source_lines.items():
                target, _created = Prescription.objects.get_or_create(
                    exercise_slot_id=cell.exercise_slot_id, week=week, line=line
                )
                if target.athlete_authored:
                    continue
                if target.text != text:
                    target.text = text
                    target.client_token = ""
                    target.save(update_fields=["text", "client_token"])
            Prescription.objects.filter(
                exercise_slot_id=cell.exercise_slot_id,
                week=week,
                line__gt=max_source_line,
            ).exclude(athlete_authored=True).exclude(text="").update(
                text="", client_token=""
            )
        _touch_plan(plan)
    return JsonResponse(
        {
            "ok": True,
            "filled": len(target_weeks),
            "history": serialize_plan_history(plan),
        }
    )


@login_required
@require_POST
def coach_set_one_rm(request, plan_id, pk):
    """Set or clear an athlete's 1RM from the designer's %1RM badge (1RM Phase 3).

    The coach-side companion to ``athlete_set_one_rm``: a coach prescribing a
    %1RM target needs the athlete's max for it to mean anything, so they can set
    it here directly — useful before the athlete has ever logged the lift.
    Coach-scoped
    via ``_coach_plan_or_forbidden`` (403); the prescription must belong to the
    plan (404). Body ``{"value": "140"}`` — a blank/absent ``value`` *clears* it
    back to the log-derived estimate. The 1RM is the athlete's own
    (``source=manual``, global across their coaches), persisted through the same
    ``set_manual_one_rm`` the athlete logger uses. Returns ``{one_rm, source}`` so
    the badge repaints.
    """
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    # A 1RM belongs to an athlete; a template plan has none (parity plan §3.4).
    if plan.athlete is None:
        return HttpResponseBadRequest("A template plan has no athlete 1RM.")
    prescription = _cell_or_404(plan, pk)
    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return HttpResponseBadRequest("Malformed JSON.")
    if not isinstance(payload, dict):
        return HttpResponseBadRequest("Expected a JSON object.")

    value, ok = meso_one_rm.clean_manual_value(payload.get("value"))
    if not ok:
        return HttpResponseBadRequest("value must be a positive number or blank.")

    with transaction.atomic():
        # #709 PR 2: see ``athlete_set_one_rm``: Plan lock first, sync-only
        # bump on every accepted call, no Session/Prescription lock taken.
        Plan.objects.select_for_update(no_key=True).filter(pk=plan.pk).first()
        row = meso_one_rm.set_manual_one_rm(
            plan.athlete, prescription, value, plan.unit
        )
        _bump_sync(plan)
    return JsonResponse(
        {
            "ok": True,
            "one_rm": presenters._one_rm_label(row),
            "source": row.source if row is not None else "",
        }
    )


@login_required
@require_POST
def plan_deliver(request, plan_id):
    """Deliver a **block**: notify the athlete + snapshot its whole mesocycle.

    2d (parity plan §3.3): the athlete already sees every edit live, so
    delivering doesn't *release* anything — it sends the one-time "your block
    is ready" nudge (email + push) and records history: every live week of the
    target block is stamped ``delivered_at`` (one shared timestamp — the notify
    marker) and gets a ``WeekDelivery`` snapshot (retention; feeds the deliver
    screen's optional what-changed diff and, later, PRs). The target week is
    resolved as before — the ``week_id`` in the body (the multi-week designer's
    "send the week I'm viewing"), else the plan's earliest live week
    (``current_week``'s default — the bare "Deliver" button rarely fires this,
    the designer normally posts an explicit ``week_id``) — and only *selects
    which block* to nudge about. The chosen week must belong to the plan (a
    foreign week is a 404). Re-delivering re-stamps every week and writes
    fresh ``WeekDelivery`` rows.
    """
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden
    # A template plan has no athlete to nudge (parity plan §3.4) — deliver a
    # COPY to clients instead (``plan_batch_deliver`` works from a template).
    if plan.is_template:
        return HttpResponseBadRequest("A template has no athlete to deliver to.")
    # An empty body (the bare deliver button) means "no week_id" — target the
    # live week's block, as before; a present-but-malformed body is a 400, not a
    # silent delivery of the wrong block.
    week_id, bad = _body_week_id(request)
    if bad is not None:
        return bad
    if week_id is not None:
        target_week = get_object_or_404(
            Week, pk=week_id, mesocycle__plan=plan, deleted_at__isnull=True
        )
    else:
        target_week = current_week(plan)
    if target_week is None:
        return HttpResponseBadRequest("This plan has no week to deliver.")
    block = target_week.mesocycle
    now = timezone.now()
    live_weeks = list(block.weeks.filter(deleted_at__isnull=True))
    for week in live_weeks:
        week.delivered_at = now
        week.save(update_fields=["delivered_at"])
        WeekDelivery.objects.create(
            week=week, delivered_at=now, payload=serialize_week_snapshot(week)
        )
    _touch_plan(plan)
    _notify_athlete_block_delivered(request, plan, block, len(live_weeks))
    # #441 P3-5: the deliver step auto-advances the moment the coach delivers
    # their *own* self-link block — gated on the step's predicate so delivering
    # for another athlete they coach doesn't skip it. A no-op unless parked on
    # deliver.
    meso_tour.advance_self_step_if_complete(request.user, "deliver")
    return JsonResponse(
        {
            "ok": True,
            "delivered_at": now.isoformat(),
            "mesocycle": {"id": block.pk, "name": block.name},
            "week_count": len(live_weeks),
        },
        status=201,
    )


def _target_week_for_batch_copy(copy, source_block):
    """Map the coach's *viewed* block onto one just-duplicated batch copy.

    remove-current-week-plan.md §2.6 FIX 1: before this branch,
    ``Plan.duplicate_for`` mirrored ``is_current`` onto the copy, so
    ``current_week(copy)`` inherited whichever block the coach had open on the
    source plan. That mirror is gone, so left to its own default
    ``current_week(copy)`` always resolves to the copy's FIRST live block —
    a coach batch-delivering from block 2's deliver screen would silently
    stamp + notify every recipient about block 1 instead, with no visible
    signal.

    ``duplicate_for`` preserves both ``mesocycle.order`` and week ``index``
    verbatim (it deep-copies the whole live tree in ``order``/``index``
    sequence onto fresh rows), so "the copy's block at the same ``order`` as
    the block the coach was viewing" IS that block — just re-homed onto new
    pks. Map by position, never by pk.

    Returns the copy's matching block's first live week, or ``None`` when
    there is no ``source_block`` (no explicit/valid ``week_id`` was posted) or
    the copy has nothing at that ``order`` / that block has no live week of
    its own. The latter shouldn't normally happen — ``duplicate_for`` mirrors
    every block unconditionally — but a concurrent edit to the source plan
    mid-batch is a real, if rare, race; callers degrade to
    ``current_week(copy)`` rather than error.
    """
    if source_block is None:
        return None
    copy_block = copy.mesocycles.filter(order=source_block.order).first()
    return first_live_week(copy_block)


@login_required
@require_POST
def plan_batch_deliver(request, plan_id):
    """Deliver an independent COPY of this plan to several clients at once (2c).

    The replacement for the removed group fan-out (parity plan §3.1, D1):
    instead of one shared program + per-member overrides + live-linked
    materialized snapshots, the coach picks clients on the deliver screen and
    each gets their own ``Plan.duplicate_for`` copy — fully independent and
    live-editable per client from that moment on. Each copy's TARGET block —
    the one the coach was viewing on the source plan's deliver screen, see
    ``_target_week_for_batch_copy`` — is stamped + snapshotted exactly like an
    individual deliver (P3), and each athlete gets the one block-level nudge.

    Form POST from the deliver screen (``relationships`` = checkbox ids, plus
    a hidden ``week_id`` mirroring ``deliver.week_id`` — the block the
    ``?week=``-aware deliver screen is confirming); redirects back with a
    flash. Targets must be *active* athletes of this coach; the plan's own
    athlete and soft-suspended (over-seat-limit, D6) links are silently
    dropped from the selection — the screen never offers them, so their
    presence in the POST is a stale/forged form, not a flow to
    error-message. ``week_id`` gets the same treatment: it must resolve to a
    live week of *this* plan or it's ignored (a foreign/other-plan id is a
    stale/forged form too, never honoured) — see the resolution below. The
    whole fan-out runs in one explicit ``transaction.atomic()``
    (``ATOMIC_REQUESTS`` is inert in this deployment, and a half-delivered
    batch would be worse than a clean retry); notifications ride
    ``transaction.on_commit`` so a rollback never nudges.
    """
    plan, forbidden = _editable_plan_or_response(request, plan_id)
    if forbidden is not None:
        return forbidden

    # A template has no deliver screen to return to (parity plan §3.4) — send the
    # coach back to their library; a normal plan returns to its deliver screen.
    def _back():
        if plan.is_template:
            return redirect("meso:template_library")
        return redirect("meso:deliver_plan", plan_id=plan.pk)

    if current_week(plan) is None:
        messages.error(request, "This plan has no week to deliver.")
        return _back()
    try:
        picked_ids = [int(raw) for raw in request.POST.getlist("relationships")]
    except (TypeError, ValueError):
        return HttpResponseBadRequest("relationships must be ids.")
    if not picked_ids:
        messages.error(request, "Pick at least one client to deliver a copy to.")
        return _back()
    # The block the coach was viewing on the SOURCE plan (FIX 1) — resolved
    # once, here, and mapped onto each copy inside the loop below. A blank
    # field (no hidden input rendered, or an older cached form) means "no
    # opinion" and degrades silently, same as a picked relationship id that
    # doesn't resolve; only a malformed (non-integer) value is a 400, mirroring
    # the ``relationships`` parsing just above.
    raw_week_id = request.POST.get("week_id", "").strip()
    source_block = None
    if raw_week_id:
        try:
            source_week_id = int(raw_week_id)
        except ValueError:
            return HttpResponseBadRequest("week_id must be an id.")
        source_week = Week.objects.filter(
            pk=source_week_id, mesocycle__plan=plan, deleted_at__isnull=True
        ).first()
        source_block = source_week.mesocycle if source_week else None
    targets = list(
        CoachAthlete.objects.for_coach(request.user)
        .active()
        .filter(pk__in=picked_ids)
        .exclude(pk=plan.relationship_id)
        .exclude(pk__in=billing_access.suspended_athlete_ids(request.user))
        .select_related("athlete")
        .order_by("athlete__name", "athlete__email")
    )
    if not targets:
        messages.error(request, "No deliverable clients in that selection.")
        return _back()
    delivered_names = []
    with transaction.atomic():
        # LOCK ORDER (#596) — reserve every target CoachAthlete row in
        # ascending pk before inserting a Plan beneath it. Re-qualify under
        # the lock so a link ended or suspended while the form was open is
        # dropped rather than receiving a new plan mid-cascade.
        locked_target_pks = list(
            CoachAthlete.objects.select_for_update(no_key=True)
            .for_coach(request.user)
            .active()
            .filter(pk__in=[relationship.pk for relationship in targets])
            .exclude(pk__in=billing_access.suspended_athlete_ids(request.user))
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        targets = list(
            CoachAthlete.objects.filter(pk__in=locked_target_pks)
            .select_related("athlete")
            .order_by("athlete__name", "athlete__email")
        )
        if not targets:
            messages.error(request, "No deliverable clients in that selection.")
            return _back()
        for relationship in targets:
            copy = plan.duplicate_for(relationship, status=Plan.Status.ACTIVE)
            target_week = _target_week_for_batch_copy(
                copy, source_block
            ) or current_week(copy)
            block = target_week.mesocycle
            now = timezone.now()
            live_weeks = list(block.weeks.filter(deleted_at__isnull=True))
            for week in live_weeks:
                week.delivered_at = now
                week.save(update_fields=["delivered_at"])
                WeekDelivery.objects.create(
                    week=week,
                    delivered_at=now,
                    payload=serialize_week_snapshot(week),
                )
            _notify_athlete_block_delivered(
                request, copy, block, len(live_weeks), via="batch"
            )
            delivered_names.append(link_athlete_name(relationship))
    messages.success(
        request,
        f"Delivered an independent copy to {', '.join(delivered_names)}.",
    )
    return _back()


@login_required
@require_POST
def template_create(request):
    """Create a blank, scaffolded template and open it in the designer.

    An optional ``invite`` POST field (the roster's "Write it as a template",
    #643) is the token of one of the coach's pending invites; the template then
    remembers it (``for_invite``). An unknown, foreign, malformed or no-longer-
    pending token is ignored — the result is a plain blank template.
    """
    try:
        invite = (
            CoachInvite.objects.for_coach(request.user)
            .pending()
            .filter(token=request.POST.get("invite", ""))
            .first()
        )
    except (ValidationError, ValueError):
        invite = None
    with transaction.atomic():
        if invite is not None:
            # #668: the lookup above is unlocked, so the invite may have been
            # revoked, answered or deleted since. Re-read it under the lock (the
            # coach ``User`` first, then the invite, as in ``_accept_claim``) and
            # link only a still-pending one; otherwise write an unlinked template.
            list(User.objects.select_for_update(no_key=True).filter(pk=request.user.pk))
            invite = (
                CoachInvite.objects.select_for_update(no_key=True)
                .for_coach(request.user)
                .pending()
                .filter(pk=invite.pk)
                .first()
            )
        plan = Plan.objects.create(
            owner=request.user,
            relationship=None,
            is_template=True,
            status=Plan.Status.ACTIVE,
            title="New template",
            unit=_coach_default_unit(request.user),
            for_invite=invite,
        )
        plan.scaffold()
    return redirect("meso:designer_plan", plan_id=plan.pk)


@login_required
@require_POST
def plan_save_as_template(request, plan_id):
    """Save an editable live plan into the coach's template library."""
    plan = get_object_or_404(
        Plan.objects.editable_by(request.user).filter(is_template=False),
        pk=plan_id,
    )
    with transaction.atomic():
        copy = plan.save_as_template(request.user)
    messages.success(request, f'Saved "{copy.title}" as a template.')
    return redirect("meso:template_library")


@login_required
@require_POST
def template_use(request, plan_id):
    """Start-for-client — deep-copy a template into a fresh client plan (§3.4).

    The working-copy door of the template library: the owner picks one active
    client and the template is deep-copied (``duplicate_for``) into a live,
    ACTIVE, *undelivered* plan for that relationship, then opened in the
    designer. Nothing is stamped or notified — the copy is live per the 2d
    model (the athlete sees it), but no delivery snapshot is written and no
    nudge is sent; batch-deliver is the separate "notify" door.

    Only serves templates the requester owns (``editable_by`` + ``is_template``
    → 404 for a foreign or non-template plan). A missing / non-numeric / foreign
    ``relationship`` creates nothing and flashes back to the library — as does a
    soft-suspended (over-seat-limit, D6) link, which the library never offers, so
    its presence in a POST is a stale/forged form; the suspended-id exclusion
    mirrors ``plan_batch_deliver`` so a frozen client can't be started. The copy
    is written in one explicit ``transaction.atomic()`` (``ATOMIC_REQUESTS`` is
    inert here).
    """
    plan = get_object_or_404(
        Plan.objects.editable_by(request.user).filter(is_template=True),
        pk=plan_id,
    )
    try:
        rel_id = int(request.POST.get("relationship", ""))
    except (TypeError, ValueError):
        rel_id = None
    relationship = None
    if rel_id is not None:
        relationship = (
            CoachAthlete.objects.for_coach(request.user)
            .active()
            .filter(pk=rel_id)
            .exclude(pk__in=billing_access.suspended_athlete_ids(request.user))
            .select_related("athlete")
            .first()
        )
    if relationship is None:
        messages.error(
            request, "Pick one of your active clients to start this template."
        )
        return redirect("meso:template_library")
    if (
        relationship.effective_unit() != plan.unit
        and request.POST.get("confirm_unit") != "1"
    ):
        return render(
            request,
            "meso/template_use_confirm.html",
            {
                "active": "roster",
                "template": plan,
                "relationship": relationship,
                "athlete_name": link_athlete_name(relationship),
                "template_unit": plan.unit,
                "athlete_unit": relationship.effective_unit(),
            },
            status=200,
        )
    with transaction.atomic():
        # LOCK ORDER (#596) — the link is the parent of the Plan about to be
        # inserted. Re-read every eligibility predicate while holding its
        # no-key row lock so a concurrent cascade/closure wins cleanly.
        # ``of=("self",)`` is load-bearing: ``select_related("athlete")`` would
        # otherwise lock the athlete's ``User`` row too — CoachAthlete then
        # User, the inversion of a User-rooted cascade (same trap as #588).
        relationship = (
            CoachAthlete.objects.select_for_update(no_key=True, of=("self",))
            .for_coach(request.user)
            .active()
            .filter(pk=rel_id)
            .exclude(pk__in=billing_access.suspended_athlete_ids(request.user))
            .select_related("athlete")
            .first()
        )
        if relationship is None:
            messages.error(
                request, "Pick one of your active clients to start this template."
            )
            return redirect("meso:template_library")
        copy = plan.duplicate_for(relationship, status=Plan.Status.ACTIVE)
    track(
        EventName.TEMPLATE_IMPORTED,
        actor=request.user,
        subject=copy,
        template=plan.pk,
        athlete=str(relationship.athlete_id),
        demo=relationship.is_demo,
    )
    messages.success(
        request,
        f"Started {copy.title} for {link_athlete_name(relationship)}.",
    )
    return redirect("meso:designer_plan", plan_id=copy.pk)


def _notify_athlete_block_delivered(
    request, plan, mesocycle, week_count, *, via="deliver"
):
    """Best-effort: ONE email + ONE push that a whole **block** was delivered.

    The deliver nudge (P3; per-week notification retired with the 2d live+notify
    model): the deliver path nudges about the whole mesocycle at once, so the
    athlete gets a single "your new block is ready" heads-up — not one
    notification per week. Sandbox-gated at the coach check, deferred
    to ``transaction.on_commit`` (under ``ATOMIC_REQUESTS`` a rolled-back deliver
    must not notify a false "your block is ready"), and each channel is
    independently best-effort — a failure in one is swallowed and logged, never a
    500 or a rolled-back deliver, and never blocks the other.

    Also the ``block_delivered`` analytics choke point (#509) for both callers
    (``plan_deliver`` via ``via="deliver"``, ``plan_batch_deliver`` via
    ``via="batch"``) — tracked synchronously here, not inside ``_send``, which
    only runs once the transaction actually commits.

    Sandbox gate (S4): a sandbox coach's deliveries never notify — there is no
    real person behind a seeded demo athlete.
    """
    if meso_sandbox.is_sandbox(plan.coach):
        return
    track(
        EventName.BLOCK_DELIVERED,
        actor=request.user,
        subject=mesocycle,
        plan=plan.pk,
        athlete=str(plan.athlete.pk),
        weeks=week_count,
        via=via,
        demo=plan.is_demo,
    )
    home_url = request.build_absolute_uri(reverse("meso:athlete_home"))
    unsubscribe_url = request.build_absolute_uri(
        reverse(
            "meso:unsubscribe_delivery_email",
            kwargs={"token": make_unsubscribe_token(plan.athlete)},
        )
    )

    def _send():
        try:
            # The athlete can opt out of delivery emails (the email's
            # List-Unsubscribe link). Push is a separate, browser-opt-in channel
            # and is never gated by the email opt-out.
            if not athlete_opted_out(plan.athlete):
                send_block_delivered_email(
                    athlete=plan.athlete,
                    coach=plan.coach,
                    plan=plan,
                    week_count=week_count,
                    home_url=home_url,
                    unsubscribe_url=unsubscribe_url,
                    athlete_label=plan.relationship.label,
                )
        except Exception:  # mail is best-effort; never fail a delivery on it
            logger.exception(
                "Failed to send block delivery email for plan %s mesocycle %s",
                plan.pk,
                mesocycle.pk,
            )
        try:
            meso_push.notify_block_delivered(
                athlete=plan.athlete,
                coach=plan.coach,
                plan=plan,
                mesocycle=mesocycle,
                week_count=week_count,
                home_url=home_url,
            )
        except Exception:  # push is best-effort too; never fail a delivery on it
            logger.exception(
                "Failed to send block delivery push for plan %s mesocycle %s",
                plan.pk,
                mesocycle.pk,
            )

    transaction.on_commit(_send)


@csrf_exempt
def unsubscribe_delivery_email(request, token):
    """Login-free, tokened opt-out from training-delivery emails.

    Reached from the delivery email's ``List-Unsubscribe`` link. A mail client
    honoring RFC 8058 one-click POSTs here directly (``List-Unsubscribe=
    One-Click``, no CSRF token — hence ``@csrf_exempt``); a human who clicks the
    visible footer link lands on a GET confirm page and POSTs the form. We never
    mutate on GET: mail scanners and link prefetchers issue GETs and must not
    silently unsubscribe anyone. The signed token authorizes — no login needed
    (the recipient may not be signed in, or signed in under a different address).
    """
    user = resolve_unsubscribe_user(token)
    if user is None:
        return render(request, "meso/unsubscribe_invalid.html", status=400)
    if request.method == "POST":
        set_delivery_email_opt_out(user, True)
        return render(request, "meso/unsubscribe_done.html", {"email": user.email})
    return render(request, "meso/unsubscribe_confirm.html", {"email": user.email})


# -- agent proposal engine (agent slice Phase 1 / Phase 4 — B6) -----------
#
# Runs the Claude proposal engine for an owned plan and persists a reviewable
# batch (the coach still approves at the review gate). Phase 4 runs it off the
# request thread: the endpoint creates a ``drafting`` batch, dispatches the job,
# and returns 202 + a ``status_url``; the frontend polls ``batch_status`` until
# the batch resolves to ``pending`` (changes + review link) or ``failed`` (with
# the reason). Returns 503 — before creating a batch — when no API key is
# configured, so the feature degrades cleanly in envs without creds.

MAX_INSTRUCTION_LENGTH = 2000


@login_required
@require_POST
def agent_propose(request, plan_id):
    """Kick off an agent run for a plan and return a drafting batch to poll."""
    plan, forbidden = _coach_plan_or_forbidden(request, plan_id)
    if forbidden is not None:
        return forbidden
    # The agent grounds on the plan's athlete (contraindications, logs); a
    # template plan has none (parity plan §3.4), so there's nothing to ground
    # on — refuse cleanly rather than crash building the context.
    if plan.is_template:
        return JsonResponse(
            {
                "ok": False,
                "error": (
                    "The agent needs an athlete to program for — "
                    "open a client's plan to use it."
                ),
            },
            status=400,
        )
    # Sandbox gate (S3): the sandbox never calls Anthropic — the agent is the
    # one capability held back, gated behind creating a real account. Checked
    # before any metering/API-key work so a throwaway visitor never reserves a
    # run or touches the client.
    if meso_sandbox.is_sandbox(request.user):
        return JsonResponse(
            {
                "ok": False,
                "error": (
                    "Create a free account and start a "
                    f"{CoachSubscription.TRIAL_DAYS}-day free trial to run "
                    "the AI agent."
                ),
                "signup_required": True,
                "signup_url": reverse("meso:sandbox_signup"),
            },
            status=403,
        )
    # Reserve the run atomically (S6 Phase 5 metering): lock the coach row, check
    # the allowance, and create the batch in one transaction so concurrent
    # agent_propose calls serialize — the lock is held until the batch row commits,
    # so a second request blocks and then re-counts against the cap. The
    # transaction must be *explicit*: this project does not set
    # ``DATABASES["default"]["ATOMIC_REQUESTS"]`` (see the note in
    # ``config/settings/base.py`` for why it must stay that way), so without
    # this ``select_for_update`` would raise in autocommit
    # on Postgres and the count-then-create gate would be racy. (On SQLite/tests the
    # lock is a no-op; the real serialization is on Postgres in prod.) Early returns
    # below just commit an empty transaction — nothing is written on those paths.
    with transaction.atomic():
        User.objects.select_for_update(no_key=True).filter(pk=request.user.pk).first()
        # Agent gate (D4, flat plan D14): the Claude agent has real per-call cost,
        # so every tier is metered per month except comped. Over the cap → 402 (the
        # designer shows the CTA in place of the composer once exhausted). A *free*
        # coach can upgrade; a *paid* coach has hit their plan cap and just waits for
        # the monthly reset (no higher tier to sell). Defended here, not just in the
        # UI, because the API cost is real.
        if not billing_access.can_use_agent(request.user):
            cap = billing_access.agent_allowance(request.user)
            if billing_access.is_active(request.user):
                error = (
                    f"You've used all {cap} agent runs this month. "
                    "Your allowance resets on the 1st."
                )
                upgrade = False
            else:
                error = (
                    f"You've used all {cap} free agent runs this month. "
                    "Start your free trial or subscribe for more."
                )
                upgrade = True
            return JsonResponse(
                {"ok": False, "error": error, "upgrade": upgrade},
                status=402,
            )
        try:
            payload = json.loads(request.body or "{}")
        except json.JSONDecodeError:
            return HttpResponseBadRequest("Malformed JSON.")
        if not isinstance(payload, dict):
            return HttpResponseBadRequest("Expected a JSON object.")
        instruction = payload.get("instruction")
        if not isinstance(instruction, str) or not instruction.strip():
            return HttpResponseBadRequest("An instruction is required.")
        instruction = instruction.strip()
        if len(instruction) > MAX_INSTRUCTION_LENGTH:
            return HttpResponseBadRequest("Instruction is too long.")

        # §4b (docs/meso/remove-current-week-plan.md): capture which block the
        # coach had open, ONCE, right now, and freeze it onto the batch —
        # grounding runs in a background job and apply on a later request, so
        # neither can re-read a live "current" pointer without risking a
        # different (or, post-``is_current``, silently wrong-block) answer each
        # time. ``plan=plan`` in the lookup IS the security check: a block from
        # a foreign plan 404s exactly like a foreign plan id would, never
        # leaking whether it exists. A request without ``mesocycle_id`` (a
        # legacy or non-designer client) falls back to the plan's first block,
        # the same default the grid uses.
        mesocycle_id = payload.get("mesocycle_id")
        if mesocycle_id is not None:
            try:
                mesocycle_id = int(mesocycle_id)
            except (TypeError, ValueError):
                return HttpResponseBadRequest("mesocycle_id must be an integer.")
            mesocycle = get_object_or_404(Mesocycle, pk=mesocycle_id, plan=plan)
        else:
            mesocycle = _default_grid_mesocycle(plan)
        if mesocycle is None:
            return HttpResponseBadRequest("This plan has no block to program yet.")

        # Guard on the key here so we answer 503 without persisting a dead batch.
        if agent_client.get_default_client() is None:
            return JsonResponse(
                {
                    "ok": False,
                    "error": "The Meso agent is not configured (no API key).",
                },
                status=503,
            )

        batch = agent_service.create_drafting_batch(
            plan,
            instruction,
            coach=request.user,
            mesocycle=mesocycle,
            trigger=AgentProposalBatch.Trigger.MANUAL,
        )
    # The batch is committed; enqueue the worker run and bump the plan outside the
    # lock so neither holds the coach row.
    agent_jobs.dispatch_proposal(batch.pk)
    _touch_plan(plan)
    track(
        EventName.AGENT_PROPOSAL_RUN,
        actor=request.user,
        subject=batch,
        trigger=batch.trigger,
        demo=plan.is_demo,
    )
    return JsonResponse(
        {
            "ok": True,
            "batch_id": batch.pk,
            "status": batch.status,
            "status_url": reverse(
                "meso:api_batch_status", kwargs={"batch_id": batch.pk}
            ),
        },
        status=202,
    )


@login_required
@require_GET
def batch_status(request, batch_id):
    """Poll a proposal batch's state while/after the background job runs.

    Scoped to a batch the requester coaches (404 otherwise). ``drafting`` while
    the job runs; ``pending`` with the serialized changes + a review link once it
    lands; ``failed`` with the reason when the provider/run failed.
    """
    batch = _coach_batch_or_404(request, batch_id)
    data = {"ok": True, "status": batch.status, "summary": batch.summary}
    if batch.status == AgentProposalBatch.Status.FAILED:
        data["error"] = batch.error
    elif batch.status != AgentProposalBatch.Status.DRAFTING:
        changes = [serialize_proposed_change(c) for c in batch.changes.all()]
        data["changes"] = changes
        if changes:
            data["review_url"] = reverse(
                "meso:review_batch", kwargs={"batch_id": batch.pk}
            )
    return JsonResponse(data)


# -- review gate: approve/reject + apply (agent slice Phase 2 — B6) --------
#
# The human gate is the review screen; these endpoints persist the coach's
# per-change decisions and then write the approved edits back into the program.
# Every action is scoped to a batch the requester coaches over an *active*
# relationship (``Plan.objects.for_coach``) — a foreign/unknown batch is a 404,
# never a silent write. Apply/dismiss only act on a still-``pending`` batch, so a
# double-submit is a clean 409 rather than a re-apply.


def _coach_batch_or_404(request, batch_id):
    """The batch the requester coaches, or raise ``Http404``.

    Scoped to a plan the coach may *edit* (``editable_by``) — an individual plan
    over an active relationship; a foreign/unknown batch is a 404.
    """
    batch = (
        AgentProposalBatch.objects.filter(
            pk=batch_id, plan__in=Plan.objects.editable_by(request.user)
        )
        .select_related("plan", "plan__relationship")
        .first()
    )
    if batch is None:
        raise Http404("Unknown proposal batch")
    return batch


@login_required
@require_POST
def change_set_status(request, pk):
    """Persist a coach's approve/reject decision on one proposed change."""
    change = (
        ProposedChange.objects.filter(
            pk=pk, batch__plan__in=Plan.objects.editable_by(request.user)
        )
        .select_related("batch")
        .first()
    )
    if change is None:
        raise Http404("Unknown proposed change")
    if change.batch.status != AgentProposalBatch.Status.PENDING:
        return JsonResponse(
            {"ok": False, "error": "This batch has already been resolved."}, status=409
        )
    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return HttpResponseBadRequest("Malformed JSON.")
    if not isinstance(payload, dict):
        return HttpResponseBadRequest("Expected a JSON object.")
    status = payload.get("status")
    allowed = {ProposedChange.Status.APPROVED, ProposedChange.Status.REJECTED}
    if status not in allowed:
        return HttpResponseBadRequest("status must be 'approved' or 'rejected'.")
    # The pre-check above is unlocked, so this can land after a concurrent
    # ``batch_apply`` commits (#540) — lock the batch and re-check before
    # writing, so a reject can't mark a change REJECTED after the batch that
    # applied it.
    #
    # LOCK ORDER (#559): batch, then its ``ProposedChange`` — no ``Plan`` lock,
    # deliberately. This endpoint never touches the Plan row, and the app-wide
    # order (``docs/meso/decisions.md``) forbids taking two locks out of
    # sequence, not skipping a level. So it stays consistent with both
    # ``batch_apply`` (Plan -> batch -> children) and ``demo.clear_demo``
    # (Plan -> batches -> cascade), and a "Remove demo data" that already holds
    # this batch simply makes this request wait and then answer 404 for a row
    # that is now gone, rather than deadlock with it.
    with transaction.atomic():
        batch = (
            # STRENGTH (#611) — NO KEY preserves batch/child exclusion without
            # blocking a deferred ProposedChange.batch FK check at commit.
            AgentProposalBatch.objects.select_for_update(no_key=True)
            .filter(pk=change.batch_id)
            .first()
        )
        if batch is None:
            raise Http404("Unknown proposal batch")
        if batch.status != AgentProposalBatch.Status.PENDING:
            return JsonResponse(
                {"ok": False, "error": "This batch has already been resolved."},
                status=409,
            )
        change.status = status
        change.save(update_fields=["status"])
    return JsonResponse({"ok": True, "id": change.pk, "status": change.status})


@login_required
@require_POST
def batch_apply(request, batch_id):
    """Apply the batch's approved changes back into the program."""
    batch = _coach_batch_or_404(request, batch_id)
    # Applying a batch writes the approved edits into the program — an edit, so it
    # respects the D6 over-limit freeze (a batch drafted before a downgrade can't be
    # applied while its athlete's link is soft-suspended). Per-plan (S6 Phase 5), so
    # a batch for a kept athlete still applies while the coach is over the cap.
    if not billing_access.can_edit_plan(batch.plan):
        return _over_limit_json()
    if batch.status != AgentProposalBatch.Status.PENDING:
        return JsonResponse(
            {"ok": False, "error": "This batch has already been resolved."}, status=409
        )
    # ONE undo action for the whole batch, snapshotted before any of its
    # changes land — undo reverts every change the batch applied in one step.
    with transaction.atomic():
        # The pre-check above is unlocked, so two concurrent Applies can both
        # pass it (#540). Lock the batch row and re-check, so only the winner
        # records the undo action and applies. (No ``select_related``: it would
        # lock the joined rows too.)
        #
        # LOCK ORDER (#559) — the Plan row FIRST, then the batch. This used to
        # read the other way round ("the batch, then the Plan row
        # ``record_plan_action`` locks; nothing locks them the other way
        # round"), which was true until ``demo.clear_demo`` started locking a
        # plan and then its batches ahead of its cascade delete. That made this
        # endpoint the inversion: an Apply holding the batch and waiting on the
        # Plan, against a "Remove demo data" holding the Plan and waiting on
        # the batch. Plan-before-child is the app-wide order
        # (``docs/meso/decisions.md``), and this path took the Plan lock a few
        # statements later anyway (via ``record_plan_action``), so hoisting it
        # costs nothing: that call now re-acquires a lock already held.
        Plan.objects.select_for_update(no_key=True).filter(pk=batch.plan_id).first()
        batch = (
            AgentProposalBatch.objects.select_for_update(no_key=True)
            .filter(pk=batch.pk)
            .first()
        )
        if batch is None:  # its plan was deleted since the lookup above
            raise Http404("Unknown proposal batch")
        if batch.status != AgentProposalBatch.Status.PENDING:
            return JsonResponse(
                {"ok": False, "error": "This batch has already been resolved."},
                status=409,
            )
        record_plan_action(batch.plan, "Applied agent changes")
        result = agent_apply.apply_batch(batch)
        # An apply rewrites the program but never went through ``_touch_plan``
        # (#709 PR 2): without it the coach's other tab and the athlete's page
        # would never see the agent's edits until a reload. The Plan row lock
        # was taken at the top of this block, so the UPDATE re-enters it.
        _touch_plan(batch.plan)
    track(
        EventName.BATCH_APPLIED,
        actor=request.user,
        subject=batch,
        applied=result["applied"],
        skipped=result["skipped"],
        demo=batch.plan.is_demo,
    )
    # Where the review screen sends the coach next: the deliver screen, pinned to
    # the block the batch actually edited. A bare deliver URL resolves its own
    # week via ``current_week(plan)`` — the plan's earliest live week — so a coach
    # who ran the agent on block 2 would land on block 1 and see none of the
    # changes they just applied. ``?week=`` is the deliver screen's own selector.
    # Falls back to the bare URL when the batch has no block (a legacy row, or one
    # hard-deleted since — ``SET_NULL``) or its block has no live weeks.
    next_url = reverse("meso:deliver_plan", kwargs={"plan_id": batch.plan_id})
    applied_week = first_live_week(batch.mesocycle)
    if applied_week is not None:
        next_url = f"{next_url}?week={applied_week.pk}"
    return JsonResponse(
        {
            "ok": True,
            "applied": result["applied"],
            "skipped": result["skipped"],
            "deliver_url": next_url,
        }
    )


@login_required
@require_POST
def batch_dismiss(request, batch_id):
    """Discard a batch without applying anything."""
    batch = _coach_batch_or_404(request, batch_id)
    if batch.status != AgentProposalBatch.Status.PENDING:
        return JsonResponse(
            {"ok": False, "error": "This batch has already been resolved."}, status=409
        )
    with transaction.atomic():
        # The same lock and re-check as ``batch_apply`` (#540), so a Dismiss
        # racing an Apply can't mark the applied batch DISMISSED.
        batch = (
            AgentProposalBatch.objects.select_for_update(no_key=True)
            .filter(pk=batch.pk)
            .first()
        )
        if batch is None:
            raise Http404("Unknown proposal batch")
        if batch.status != AgentProposalBatch.Status.PENDING:
            return JsonResponse(
                {"ok": False, "error": "This batch has already been resolved."},
                status=409,
            )
        agent_apply.dismiss_batch(batch)
    return JsonResponse(
        {
            "ok": True,
            "designer_url": reverse(
                "meso:designer_plan", kwargs={"plan_id": batch.plan_id}
            ),
        }
    )


# -- billing (S6 — multi-coach SaaS) ---------------------------------------
#
# A coach subscribes (per-seat, monthly) via a Stripe subscription Checkout
# Session and manages the subscription (card / cancel / invoices) in Stripe's
# hosted Customer Portal. State flows back through ``billing_webhook`` →
# ``billing.webhooks`` into the local ``CoachSubscription`` mirror. The paywall /
# upgrade UI + enforcement choke points land in Phase 3; these are the plumbing.

#: Session keys behind the "Finishing your subscription…" placeholder
#: (adversarial review of #556). The bare ``?billing=success`` query param
#: Checkout's ``success_url`` carries can't tell a just-completed Checkout
#: apart from a stale bookmark, browser history, or a typed URL — any of
#: which would otherwise show the placeholder forever, since no webhook is
#: actually coming. ``billing_subscribe`` sets the *started* marker right
#: before it sends the coach to a real Checkout (or the *pending* marker
#: directly when Stripe itself reports an existing subscription);
#: ``_checkout_pending`` is the only place either is read.
#:
#: The *started* marker is a ``{"id": <Checkout Session id>, "at": <unix ts>}``
#: dict (round 2 of the adversarial review, Fix B) — not just a timestamp — so
#: ``_checkout_pending`` can ask Stripe whether THAT session actually
#: completed before trusting ``?billing=success``. A bare ``?billing=success``
#: is reachable from an abandoned Checkout too (the coach never left the tab,
#: or came back to a stale bookmark): the old bare-timestamp marker had no way
#: to tell that apart from a real completion, so it showed the placeholder
#: over the coach's real state — Subscribe hidden — for up to 15 minutes,
#: and starting the free local trial in between didn't clear it either.
CHECKOUT_STARTED_SESSION_KEY = "meso_checkout_started_at"
CHECKOUT_PENDING_SESSION_KEY = "meso_checkout_pending_at"
#: How long a real Checkout redirect stays eligible to convert into the
#: pending state once ``?billing=success`` comes back — comfortably longer
#: than paying actually takes, short enough that a days-old abandoned tab
#: can't resurrect it.
CHECKOUT_STARTED_MAX_AGE = datetime.timedelta(hours=2)
#: How long the "Finishing…" placeholder itself is shown before giving up on
#: the webhook and falling back to the real (still free/trial) state.
CHECKOUT_PENDING_MAX_AGE = datetime.timedelta(minutes=15)

#: One accurate message for every "couldn't reach Stripe, so we didn't touch
#: Checkout" bounce in ``billing_subscribe``. The old wording promised
#: "nothing was charged" — not something this code can vouch for, since a
#: concurrent tab may have completed a Checkout of its own while this
#: particular call to Stripe failed.
STRIPE_UNAVAILABLE_MESSAGE = (
    "We couldn't reach Stripe just now, so we didn't open checkout. Try "
    "again in a minute."
)


def _checkout_pending(request):
    """Should the billing surfaces show the "Finishing…" placeholder right now?

    Driven by the coach's own session, not the bare ``?billing=success`` query
    param alone (adversarial review of #556): that param can't tell a
    just-completed Checkout apart from a stale bookmark, browser history, a
    typed URL, or an abandoned tab that's simply still sitting on the success
    URL — and it disappears the instant the coach clicks the nav's plain
    "Billing" link, which would otherwise contradict whatever the Checkout
    redirect just showed. ``billing_subscribe`` sets
    ``CHECKOUT_STARTED_SESSION_KEY`` right before redirecting to a real
    Checkout, carrying that Checkout Session's own id; an incoming
    ``?billing=success`` while that marker is fresh asks Stripe whether THAT
    session actually completed (round 2 of the adversarial review, Fix B)
    before converting it into the pending state — a query param alone (no
    Checkout ever started in this session, or one that never finished) does
    nothing. ``?billing=cancel`` clears both markers — the coach abandoned
    Checkout, so there's nothing to finish.

    The started→pending conversion:

    - Stripe says the session is ``complete`` → the pending marker is set and
      the started one dropped.
    - Stripe says it isn't (``open``/``expired`` — abandoned, or its own TTL
      passed) → the started marker is dropped and this returns the real
      state. Starting the free local trial in between (the review's own
      counterexample) is unaffected either way, since it never touches either
      marker.
    - The Stripe lookup itself raises → transient; the started marker is left
      alone (so a reload can try again) and this returns the real state for
      now, never a placeholder it can't back.
    - A legacy bare-float marker (pre-Fix-B, from a coach mid-Checkout across
      the deploy that shipped this) carries no session id to verify — treated
      as if there's no started marker at all rather than trusted blind.

    Once converted, the pending marker persists across requests with no query
    string at all (until it ages out, ``CHECKOUT_PENDING_MAX_AGE``), so the
    roster and the billing page agree regardless of which one the Checkout
    redirect landed on. ``billing_state`` ANDs this with "the mirror has no
    live Stripe subscription yet", so the placeholder disappears the moment
    the webhook actually lands, whatever is still sitting in the session.
    """
    now = timezone.now().timestamp()
    started = request.session.get(CHECKOUT_STARTED_SESSION_KEY)
    if isinstance(started, dict):
        started_at = started.get("at")
        started_session_id = started.get("id")
    elif started is not None:
        # Legacy bare-float marker — no session id to verify against.
        started_at = started
        started_session_id = None
    else:
        started_at = None
        started_session_id = None
    if (
        request.GET.get("billing") == "success"
        and started_session_id is not None
        and started_at is not None
        and now - started_at < CHECKOUT_STARTED_MAX_AGE.total_seconds()
    ):
        try:
            complete = billing_gateway.checkout_session_is_complete(started_session_id)
        except Exception:  # noqa: BLE001 — transient; try again on reload
            logger.exception(
                "Stripe Checkout Session status check failed for %s (coach %s)",
                started_session_id,
                request.user.pk,
            )
        else:
            if complete:
                request.session[CHECKOUT_PENDING_SESSION_KEY] = now
                request.session.pop(CHECKOUT_STARTED_SESSION_KEY, None)
            else:
                # Not complete: abandoned or expired. Nothing to finish.
                request.session.pop(CHECKOUT_STARTED_SESSION_KEY, None)
    if request.GET.get("billing") == "cancel":
        request.session.pop(CHECKOUT_STARTED_SESSION_KEY, None)
        request.session.pop(CHECKOUT_PENDING_SESSION_KEY, None)
        return False
    pending_at = request.session.get(CHECKOUT_PENDING_SESSION_KEY)
    if pending_at is None:
        return False
    if now - pending_at < CHECKOUT_PENDING_MAX_AGE.total_seconds():
        return True
    request.session.pop(CHECKOUT_PENDING_SESSION_KEY, None)
    return False


@login_required
@require_POST
def billing_subscribe(request):
    """Start a subscription Checkout — redirect the coach to Stripe to pay."""
    if not _is_coach(request.user):
        return redirect("meso:roster")
    # Sandbox gate (S4): there's no real coach behind a throwaway sandbox
    # account to bill — never open a Checkout session for one.
    if meso_sandbox.is_sandbox(request.user):
        messages.info(request, "Billing is disabled in the demo.")
        return redirect("meso:roster")
    # The flat Pro plan (D14) needs its one Price configured; ship dormant (bounce
    # gracefully) until the owner creates it, so a deploy never opens a broken Checkout.
    if not settings.MESO_PRO_PRICE_ID:
        messages.error(request, "Subscriptions aren't configured yet.")
        return redirect("meso:roster")
    # Cheap early exits off the coach's possibly-stale, already-loaded mirror
    # (adversarial review, round 2 of #556, Fix A) — a comped coach or one who
    # already has a live Stripe subscription is blocked either way, so there's
    # no reason to pay for a Stripe customer lookup first. Both are
    # re-checked authoritatively under the lock below, off a freshly re-read
    # row, so a stale read here can only cost an unnecessary bounce-and-retry,
    # never a wrong Checkout.
    precheck_sub = getattr(request.user, "coach_subscription", None)
    if precheck_sub and precheck_sub.status == CoachSubscription.Status.COMPED:
        messages.info(request, "Your plan changed. Nothing was charged.")
        return redirect("meso:billing")
    if precheck_sub and precheck_sub.has_live_stripe_subscription:
        messages.info(
            request,
            "You already have a subscription. Manage it in Manage billing.",
        )
        return redirect("meso:billing")
    # The Stripe customer must exist BEFORE the lock below, not inside it
    # (adversarial review, round 2 of #556, Fix A): the atomic block holds the
    # coach's row lock across several Stripe calls (the open-subscription
    # check, expiring other Checkouts, creating the new one), and
    # stripe-python's own read timeout on those (80s) outlives gunicorn's
    # default worker timeout (30s) — if the worker died mid-transaction, the
    # customer id write would roll back with it, orphaning the customer
    # Stripe already has. Creating the customer here, in autocommit, makes
    # the id durable the instant it's written, independent of anything that
    # happens later in this request. This is still safe under a race: two
    # concurrent first-time requests both reaching this line converge on ONE
    # customer because ``stripe_customer_get_or_create`` writes the id
    # write-once (see ``payments/utils.py``) — the loser here simply reads
    # back the winner's id instead of racing it for real.
    try:
        billing_gateway.ensure_customer(request.user)
    except Exception:  # noqa: BLE001 — fail closed, never silently charge
        logger.exception("Stripe customer lookup failed for coach %s", request.user.pk)
        messages.error(request, STRIPE_UNAVAILABLE_MESSAGE)
        return redirect("meso:billing")
    # Two concurrent Subscribe POSTs for one coach (two tabs, or a double
    # submit) must not both pass the checks below and both create a Checkout
    # Session — completing both would double-bill. The mirror can also lag
    # the webhook by a few seconds, long enough for a double-click or an
    # older Checkout tab to slip a second subscription past a mirror-only
    # guard. Lock the coach's user row — ``no_key=True`` for the same reason
    # ``billing.webhooks._lock_mirror`` / ``CoachSubscription.start_trial_for``
    # need it (a plain ``FOR UPDATE`` would deadlock against the commit-time
    # ``FOR KEY SHARE`` a concurrent insert referencing this user row takes) —
    # and hold it across every Stripe call below: the open-subscription check,
    # expiring the coach's other open Checkouts, and creating the new one must
    # happen as one atomic step for a single coach, or a second request can
    # still slip through the gap between them exactly like the bug this fixes.
    # The customer itself is deliberately created ABOVE, outside this block
    # (see the comment there) — only the Checkout-creation steps need the
    # lock's atomicity.
    with transaction.atomic():
        User.objects.select_for_update(no_key=True).filter(pk=request.user.pk).first()
        # The loser of the lock wakes up holding stale reads — the winner may
        # have just changed exactly what these checks depend on (the
        # customer id above all).
        request.user.refresh_from_db(fields=["stripe_customer_id"])
        sub = CoachSubscription.objects.filter(coach=request.user).first()
        # A comped coach has no Subscribe button — any Subscribe POST from one is
        # stale (an admin comped them between page load and this POST, with or
        # without a stray `first_charge` marker) and must not open a real
        # Checkout (#556, item 6).
        if sub and sub.status == CoachSubscription.Status.COMPED:
            messages.info(request, "Your plan changed. Nothing was charged.")
            return redirect("meso:billing")
        # Don't open a second Checkout for a coach who already has a live Stripe
        # subscription — completing it would create a duplicate (double-billing).
        # They manage the existing one in the Portal; a canceled mirror re-subscribes
        # freely. A Stripe trial (#555) counts as live here too: it already has a
        # real subscription, just not yet a charge.
        if sub and sub.has_live_stripe_subscription:
            messages.info(
                request,
                "You already have a subscription. Manage it in Manage billing.",
            )
            return redirect("meso:billing")
        # The local mirror can lag the webhook by a few seconds — long enough for
        # a double-click, or an older Checkout tab, to slip a second subscription
        # past the mirror-only guard above (#556, item 2). Ask Stripe directly.
        try:
            open_sub = billing_gateway.customer_has_open_subscription(request.user)
        except Exception:  # noqa: BLE001 — fail closed, never silently charge
            logger.exception(
                "Stripe subscription check failed for coach %s", request.user.pk
            )
            messages.error(request, STRIPE_UNAVAILABLE_MESSAGE)
            return redirect("meso:billing")
        if open_sub:
            # The mirror hasn't seen this subscription yet (its webhook is most
            # likely still in flight) — land on the billing page's pending
            # state instead of a bare bounce. Stripe just told us a
            # subscription exists, so set the pending marker directly rather
            # than a ``?billing=success`` round trip a plain "Billing" nav
            # click would immediately drop.
            messages.info(
                request,
                "You already have a subscription. Manage it in Manage billing.",
            )
            request.session[CHECKOUT_PENDING_SESSION_KEY] = timezone.now().timestamp()
            request.session.pop(CHECKOUT_STARTED_SESSION_KEY, None)
            return redirect("meso:billing")
        # A coach subscribing during their local trial keeps the rest of it (#555):
        # ``deferred_first_charge`` is the local trial_end when there's enough of it
        # left for Stripe to accept as ``subscription_data.trial_end``, else None.
        trial_end = billing_access.deferred_first_charge(request.user, sub=sub)
        # Stale-page guard: the billing page promised a deferred charge, rendering
        # a hidden ``first_charge=<unix timestamp>`` on the Subscribe form carrying
        # the *promised* date (#555 P2) — but the trial may have since dropped
        # under the 48h+margin threshold, or its end date moved (an admin edit, a
        # Stripe event) between page load and this POST. Either way, don't
        # silently charge on a date other than what the coach saw.
        promised = request.POST.get("first_charge")
        if promised:
            if trial_end is None:
                # `deferred_first_charge` is also None once the row is no longer
                # a local trial at all (round 2 nit) — e.g. the coach subscribed
                # and canceled in another tab between page load and this POST.
                # "your trial has less than 2 days left" would be wrong there, and
                # for a trial that has already lapsed; keep it only for a live
                # local trial with a clock.
                still_local_trial = (
                    sub is not None
                    and sub.status == CoachSubscription.Status.TRIALING
                    and not sub.stripe_subscription_id
                    and sub.trial_end is not None
                    and sub.is_active
                )
                if still_local_trial:
                    messages.info(
                        request,
                        "Your trial has less than 2 days left, so subscribing now "
                        "starts billing today. Click Subscribe again to continue.",
                    )
                else:
                    messages.info(
                        request,
                        "Your plan changed since this page loaded, so subscribing "
                        "now starts billing today. Click Subscribe again to "
                        "continue.",
                    )
                return redirect("meso:roster")
            if promised != str(int(trial_end.timestamp())):
                messages.info(
                    request,
                    "Your trial end date changed since this page loaded. Check "
                    "when you'll be charged and click Subscribe again.",
                )
                return redirect("meso:roster")
        # Right before opening the new Checkout, expire the customer's other open
        # subscription Checkout Sessions (#556, item 2) — the open-subscription
        # check above can't stop an *older* tab that was already open before the
        # first subscription existed, so this is what keeps only the newest one
        # completable.
        try:
            billing_gateway.expire_open_subscription_checkouts(request.user)
        except billing_gateway.SubscriptionCheckoutCompleted:
            # The coach finished paying in another tab while this request was
            # mid-flight (#556 review, round 3) — a subscription exists now,
            # even though the check above didn't see one yet. Same landing as
            # the Stripe-reported-subscription branch: the mirror is about to
            # catch up, so show the "finishing" state rather than a Subscribe
            # button that would open a second billable Checkout.
            logger.info(
                "Checkout completed under coach %s while opening another; "
                "bouncing instead of opening a second one.",
                request.user.pk,
            )
            messages.info(
                request,
                "You already have a subscription. Manage it in Manage billing.",
            )
            request.session[CHECKOUT_PENDING_SESSION_KEY] = timezone.now().timestamp()
            request.session.pop(CHECKOUT_STARTED_SESSION_KEY, None)
            return redirect("meso:billing")
        except Exception:  # noqa: BLE001 — fail closed, never silently charge
            logger.exception(
                "Stripe checkout expiry failed for coach %s", request.user.pk
            )
            messages.error(request, STRIPE_UNAVAILABLE_MESSAGE)
            return redirect("meso:billing")
        roster_url = request.build_absolute_uri(reverse("meso:roster"))
        try:
            session = billing_gateway.create_subscription_checkout_session(
                request.user,
                success_url=f"{roster_url}?billing=success",
                cancel_url=f"{roster_url}?billing=cancel",
                trial_end=trial_end,
            )
        except Exception:  # noqa: BLE001 — surface a friendly error, never a 500
            logger.exception(
                "Stripe checkout session failed for coach %s", request.user.pk
            )
            messages.error(request, "Could not start checkout. Please try again.")
            return redirect("meso:roster")
        # Carries the Checkout Session's own id, not just a timestamp (round 2
        # of the adversarial review, Fix B) — ``_checkout_pending`` verifies
        # THIS session actually completed before trusting a later
        # ``?billing=success``, rather than trusting the query param alone.
        request.session[CHECKOUT_STARTED_SESSION_KEY] = {
            "id": session.id,
            "at": timezone.now().timestamp(),
        }
        return redirect(session.url)


@login_required
@require_POST
def billing_portal(request):
    """Open Stripe's hosted Customer Portal so the coach can manage billing."""
    if not _is_coach(request.user):
        return redirect("meso:roster")
    # Sandbox gate (S4): no real Stripe customer behind a throwaway account.
    if meso_sandbox.is_sandbox(request.user):
        messages.info(request, "Billing is disabled in the demo.")
        return redirect("meso:roster")
    if not request.user.stripe_customer_id:
        messages.error(request, "You don't have a subscription to manage yet.")
        return redirect("meso:roster")
    return_url = request.build_absolute_uri(reverse("meso:roster"))
    try:
        session = billing_gateway.create_billing_portal_session(
            request.user, return_url=return_url
        )
    except Exception:  # noqa: BLE001 — surface a friendly error, never a 500
        logger.exception("Stripe portal session failed for coach %s", request.user.pk)
        messages.error(request, "Could not open the billing portal. Please try again.")
        return redirect("meso:roster")
    return redirect(session.url)


@login_required
@require_POST
def billing_start_trial(request):
    """Start the no-card 14-day local trial for a coach (S6 Phase 3, D3).

    The free path to the full toolkit — no Stripe, no card. Get-or-creates the
    coach's ``CoachSubscription`` row and flips it ``trialing`` for
    ``TRIAL_DAYS``. Single-use: a coach who has already trialed (even if it
    lapsed) gets a friendly "already used" notice, never a 500. Coach-surface
    only; a non-coach is bounced to the roster (which redirects them home).

    Sandbox gate (S4): a sandbox coach never starts a real trial.
    """
    if not _is_coach(request.user):
        return redirect("meso:roster")
    if meso_sandbox.is_sandbox(request.user):
        messages.info(request, "Billing is disabled in the demo.")
        return redirect("meso:roster")
    try:
        CoachSubscription.start_trial_for(request.user)
    except InvalidTransition:
        messages.info(request, "You've already used your free trial.")
    else:
        messages.success(
            request,
            f"Your {CoachSubscription.TRIAL_DAYS}-day free trial has started — "
            "the full Meso toolkit is unlocked.",
        )
    return redirect("meso:roster")


# -- self-serve coach signup (S6 Phase 4, D11) ----------------------------
#
# The public funnel that turns a visitor into a coach. Until now a
# ``CoachProfile`` was created only by admin or the demo seed (B1 made Meso a
# multi-coach SaaS, but there was no front door). The landing page pitches the
# plan tiers; ``start_coaching`` creates the ``CoachProfile``. Plan choice after
# signup is the existing Phase 3 roster billing card — this slice only needs to
# create the coach. See ``docs/meso/billing-plan.md``.


_COACH_PLAN_SIGNER = TimestampSigner(salt="meso.become_coach.plan")
_COACH_PLAN_MAX_AGE = 24 * 60 * 60
_COACH_PLAN_FRESH_ACCOUNT = datetime.timedelta(minutes=30)


def _signed_plan(params):
    """The trial/free plan a ``next`` URL carries, only if our CTA signed it."""
    plan = params.get("plan")
    try:
        signed = _COACH_PLAN_SIGNER.unsign(
            params.get("plan_sig", ""), max_age=_COACH_PLAN_MAX_AGE
        )
    except BadSignature:
        return None
    return plan if plan == signed and plan in {"trial", "free"} else None


class BecomeCoachView(TemplateView):
    """Public "become a coach" landing — the front door to self-serve signup.

    Pitches Meso coaching and the plan tiers (free / no-card trial / per-seat
    paid), then routes the visitor:

    - an **existing coach** has no use for the pitch → straight to the roster;
    - an **anonymous** visitor is sent through allauth signup/login first (the
      template offers those CTAs with ``?next=`` back here) — the POST action is
      login-required and a login redirect would return as a GET it rejects;
    - a **logged-in non-coach** sees the "start coaching" form.
    """

    template_name = "meso/become_coach.html"

    def get(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            intent = request.GET.get("plan")
            if intent in {"trial", "free"}:
                request.session["meso_coach_intent"] = intent
            else:
                request.session.pop("meso_coach_intent", None)
            return super().get(request, *args, **kwargs)

        # The choice also rides in ``?plan=`` (via ``next``) because allauth's
        # login() flushes a session that carried another account (#644). A bare
        # ``?plan=`` from a link does nothing (it would start a trial on a GET);
        # only the signed one our own CTA minted counts. It wins over the session.
        # The signature is public (any anonymous visit mints one), so it only
        # counts for an account created moments ago: a crafted link can't start
        # a trial for someone who has been here a while.
        session_intent = request.session.pop("meso_coach_intent", None)
        fresh = timezone.now() - request.user.date_joined < _COACH_PLAN_FRESH_ACCOUNT
        intent = (_signed_plan(request.GET) or session_intent) if fresh else None
        if _is_coach(request.user):
            return redirect("meso:roster")
        if intent in {"trial", "free"}:
            return _start_coaching(request, intent)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["free_seats"] = CoachSubscription.FREE_SEAT_LIMIT
        ctx["trial_days"] = CoachSubscription.TRIAL_DAYS
        ctx["free_agent_runs"] = CoachSubscription.FREE_AGENT_ALLOWANCE
        ctx["paid_agent_runs"] = CoachSubscription.PAID_AGENT_ALLOWANCE
        ctx["price_summary"] = presenters.PRICE_SUMMARY
        intent = self.request.session.get("meso_coach_intent")
        ctx["intent"] = intent
        # allauth returns here after signup/login (?next=); the chosen plan is
        # carried in the URL so it survives a session flush (#644).
        next_url = reverse("meso:become_coach")
        if intent in {"trial", "free"}:
            next_url += "?" + urlencode(
                {"plan": intent, "plan_sig": _COACH_PLAN_SIGNER.sign(intent)}
            )
        ctx["next_url"] = next_url
        return ctx


@login_required
@require_POST
def start_coaching(request):
    """Create the coach's ``CoachProfile`` and land them on the roster (Phase 4).

    The funnel's payoff: turns a logged-in visitor into a coach. Idempotent — a
    user who already has a profile just goes to the roster (a re-POST / double
    submit is harmless). With ``plan=trial`` it also starts the no-card local
    trial in the same step (single-use; an already-trialed coach is silently left
    as-is, never a 500). The free path creates **no** subscription row — free is
    "no row" — and subscribing is the roster's Subscribe CTA (Phase 3).
    """
    return _start_coaching(request, request.POST.get("plan"))


def _start_coaching(request, plan):
    """Create a coach profile and apply the selected self-serve plan."""
    CoachProfile.objects.get_or_create(user=request.user)
    started_trial = False
    if plan == "trial":
        try:
            CoachSubscription.start_trial_for(request.user)
        except InvalidTransition:
            # Already trialed (e.g. a returning coach) — keep their current state.
            pass
        else:
            started_trial = True
    if started_trial:
        messages.success(
            request,
            f"Welcome! Your {CoachSubscription.TRIAL_DAYS}-day free trial has "
            "started — the full Meso toolkit is unlocked.",
        )
    else:
        messages.success(
            request,
            "Welcome to Meso coaching! Invite your first athlete to get started.",
        )
    return redirect("meso:roster")


@csrf_exempt
@require_POST
def billing_webhook(request):
    """Stripe billing webhook — verify, then mirror subscription state locally.

    A separate endpoint (and signing secret) from the products webhook (D9). An
    unsigned/unverifiable request is a 400; a verified event is applied
    idempotently and answered 200.
    """
    sig_header = request.headers.get("stripe-signature")
    if sig_header is None:
        return HttpResponse(status=400)
    try:
        event = billing_webhooks.construct_event(request.body, sig_header)
    except (ValueError, stripe.error.SignatureVerificationError):
        return HttpResponse(status=400)
    billing_webhooks.handle_event(event)
    return HttpResponse(status=200)


# -- still on fixtures until their own slices ------------------------------


class ChangeReviewView(LoginRequiredMixin, TemplateView):
    """Review the batch of edits the agent proposes before they hit the program.

    ``review/<batch_id>/`` renders a real, owned ``AgentProposalBatch``; the coach
    approves/rejects per change and applies the batch (Phase 2). The bare
    ``review/`` redirects to the coach's latest pending batch (fixtures retired).
    """

    template_name = "meso/review.html"

    def get(self, request, *args, **kwargs):
        if kwargs.get("batch_id") is None:
            # The latest pending batch across *any* plan the coach owns — a
            # proposal on one athlete shouldn't be missed because another is the
            # working plan.
            batch = (
                AgentProposalBatch.objects.filter(
                    plan__in=Plan.objects.editable_by(request.user),
                    status=AgentProposalBatch.Status.PENDING,
                )
                .order_by("-created_at")
                .first()
            )
            if batch is None:
                messages.info(request, "No proposals to review yet.")
                return redirect("meso:designer")
            return redirect("meso:review_batch", batch_id=batch.pk)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["active"] = "designer"
        batch = (
            AgentProposalBatch.objects.filter(
                pk=kwargs["batch_id"],
                plan__in=Plan.objects.editable_by(self.request.user),
            )
            .select_related("plan", "plan__relationship__athlete")
            .first()
        )
        if batch is None:
            raise Http404("Unknown proposal batch")
        ctx.update(presenters.review_changes(batch))
        ctx["batch_id"] = batch.pk
        ctx["plan_id"] = batch.plan_id
        ctx["is_pending"] = batch.status == AgentProposalBatch.Status.PENDING
        return ctx


class DeliverView(LoginRequiredMixin, TemplateView):
    """Confirm what gets sent to the athlete, when, and how.

    The screen binds to a real, owned plan: it shows that plan's athlete +
    current week and its "Deliver" button POSTs to ``plan_deliver`` (stamp +
    snapshot). The bare URL redirects to the coach's working plan (or the
    roster) now that the prototype fixtures are retired (Phase 5).
    """

    template_name = "meso/deliver.html"

    def get(self, request, *args, **kwargs):
        if kwargs.get("plan_id") is None:
            plan = _coach_working_plan(request.user)
            if plan is None:
                messages.info(request, "Pick an athlete to deliver a program.")
                return redirect("meso:roster")
            return redirect("meso:deliver_plan", plan_id=plan.pk)
        # A template plan has no athlete to deliver to (parity plan §3.4) —
        # bounce back to the designer instead of a confusing 404. (Fanning
        # copies out to clients FROM a template works at the endpoint level —
        # ``plan_batch_deliver`` — but has no screen yet.)
        template = Plan.objects.filter(
            pk=kwargs["plan_id"], is_template=True, owner=request.user
        ).first()
        if template is not None:
            messages.info(
                request,
                "Templates aren't delivered — deliver a client's copy instead.",
            )
            return redirect("meso:designer_plan", plan_id=template.pk)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["active"] = "designer"
        plan = (
            Plan.objects.for_coach(self.request.user)
            .filter(pk=kwargs["plan_id"])
            .first()
        )
        if plan is None:
            raise Http404("Unknown plan")
        ctx["plan_id"] = plan.pk
        # Back link: only the literal ``from=designer`` is honoured (never a
        # user-supplied URL); anything else keeps the review default.
        if self.request.GET.get("from") == "designer":
            ctx["back_url"] = reverse("meso:designer_plan", kwargs={"plan_id": plan.pk})
            ctx["back_label"] = "← Back to designer"
        else:
            ctx["back_url"] = reverse("meso:review")
            ctx["back_label"] = "← Back to changes"
        ctx.update(presenters.deliver_screen(plan, week=self._target_week(plan)))
        # Batch-deliver (2c, parity plan §3.1): the coach's OTHER deliverable
        # clients, offered as "send each an independent copy" checkboxes.
        # Soft-suspended (over-seat-limit, D6) links are omitted — the POST
        # re-checks, this just keeps the screen honest.
        ctx["batch_candidates"] = _client_choices(
            CoachAthlete.objects.for_coach(self.request.user)
            .active()
            .exclude(pk=plan.relationship_id)
            .exclude(pk__in=billing_access.suspended_athlete_ids(self.request.user))
            .select_related("athlete")
        )
        return ctx

    def _target_week(self, plan):
        """The week the deliver screen targets, from the ``?week=`` query param.

        Resolves ``?week=`` to a *live* week of this plan, or None (the presenter
        falls back to the live week). A missing / foreign / removed / non-numeric
        ``week`` is ignored rather than a 404: the confirm screen always renders
        something deliverable, and the deliver POST itself validates the chosen
        week strictly (it 404s a soft-deleted target — the screen must agree).
        """
        raw = self.request.GET.get("week")
        if not raw:
            return None
        try:
            week_id = int(raw)
        except (TypeError, ValueError):
            return None
        return Week.objects.filter(
            pk=week_id, mesocycle__plan=plan, deleted_at__isnull=True
        ).first()


class ResultsView(LoginRequiredMixin, TemplateView):
    """Logged session results vs targets — closes the loop back to the agent.

    Binds to a real, owned session (``results/<session_id>/``): the athlete's
    logged sets scored against the prescribed grid (athlete slice Phase 3, the
    coach-side fixtures retired). The bare ``results/`` redirects to the coach's
    most-recently-logged session, or back to the roster if none — mirroring the
    designer/deliver bare redirects.
    """

    template_name = "meso/results.html"

    def get(self, request, *args, **kwargs):
        if kwargs.get("session_id") is None:
            session = _coach_latest_logged_session(request.user)
            if session is None:
                messages.info(request, "No logged sessions yet.")
                return redirect("meso:roster")
            return redirect("meso:results_session", session_id=session.pk)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        session = _coach_session_or_404(self.request.user, kwargs["session_id"])
        ctx["active"] = "roster"
        ctx.update(presenters.session_results(session))
        return ctx
