"""#756 — record a workout on a past date, without PR/cadence side effects.

A coach backfilling an athlete from a spreadsheet, or an athlete catching up,
dates the session log in the past. The set still counts in the records book
with its real date, but it fires no "New PR!" toast, it doesn't read as
training today (cadence and the feed key a BACKDATED log on its ``date``), and
it settles after a short quiet period instead of 24h.

Definitions, kept in step with the code:

* future date: later than ``now + 14h`` as a UTC date (a day that has not
  started anywhere on Earth);
* backdated: ``date < (created_at - 12h)`` as a UTC date, so a US evening
  session dated with the athlete's local day is NOT backdated.
"""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from store_project.meso import adherence
from store_project.meso import personal_records
from store_project.meso import presenters
from store_project.meso import serializers
from store_project.meso import settle
from store_project.meso.factories import MesocycleFactory
from store_project.meso.factories import PlanFactory
from store_project.meso.factories import WeekFactory
from store_project.meso.models import LoggedSet
from store_project.meso.models import Plan
from store_project.meso.models import PlanAction
from store_project.meso.models import SessionLog
from store_project.meso.models import bump_plan_sync
from store_project.meso.models import read_plan_sync
from store_project.meso.tests._helpers import day
from store_project.meso.tests._helpers import presc
from store_project.meso.tests.test_parse_at_commit import cell_post
from store_project.meso.tests.test_parse_at_commit import coach_write
from store_project.meso.tests.test_parse_at_commit import log_post
from store_project.meso.tests.test_parse_at_commit import seed
from store_project.meso.tests.test_parse_at_commit import the_log
from store_project.meso.tests.test_parse_at_commit import write_cell
from store_project.users.factories import UserFactory

pytestmark = pytest.mark.django_db

FUTURE_MESSAGE = "The workout date can't be in the future."
YEAR_MESSAGE = "Check the year in the workout date."


def today():
    return timezone.now().date()


def days_ago(n):
    return today() - timedelta(days=n)


def iso(d):
    return d.isoformat()


def dated_write(client, s, text, date, line=1, exercise=None):
    return cell_post(
        client,
        s.session,
        {
            "exercise_id": (exercise or s.squat).pk,
            "line": line,
            "text": text,
            "date": date,
        },
    )


def date_url(s, session=None):
    return reverse(
        "meso:api_session_log_date",
        kwargs={"plan_id": s.plan.pk, "pk": (session or s.session).pk},
    )


def post_date(client, url, date, **extra):
    return client.post(
        url,
        data=json.dumps({"date": date, **extra}),
        content_type="application/json",
    )


def coach_set(client, s, text="225 x 5"):
    """The coach logs a set; the log is created dated today (no date yet)."""
    resp = coach_write(client, s, text, kind="set")
    assert resp.status_code == 200, resp.content
    return the_log(s.session, s.athlete)


def make_log(session, athlete, *, date, status=SessionLog.Status.DONE, created=None):
    log = SessionLog.objects.create(
        session=session, athlete=athlete, date=date, status=status
    )
    if created is not None:
        SessionLog.objects.filter(pk=log.pk).update(created_at=created)
        log.refresh_from_db()
    return log


# -- the definitions ---------------------------------------------------------


class TestBackdatedDefinition:
    def log_at(self, s, created, date):
        log = make_log(s.session, s.athlete, date=date, created=created)
        return log

    def test_a_us_evening_session_dated_the_previous_day_is_not_backdated(self):
        s = seed()
        created = timezone.now().replace(hour=1, minute=0, second=0, microsecond=0)
        log = self.log_at(s, created, created.date() - timedelta(days=1))
        assert log.is_backdated is False

    def test_dated_two_days_earlier_is_backdated(self):
        s = seed()
        created = timezone.now().replace(hour=1, minute=0, second=0, microsecond=0)
        log = self.log_at(s, created, created.date() - timedelta(days=2))
        assert log.is_backdated is True

    def test_a_dated_yesterday_log_written_late_in_the_day_is_backdated(self):
        s = seed()
        created = timezone.now().replace(hour=13, minute=0, second=0, microsecond=0)
        log = self.log_at(s, created, created.date() - timedelta(days=1))
        assert log.is_backdated is True

    def test_an_undated_log_is_never_backdated(self):
        s = seed()
        log = self.log_at(s, timezone.now(), None)
        assert log.is_backdated is False

    def test_the_queryset_expression_agrees_with_the_property(self):
        s = seed()
        created = timezone.now().replace(hour=1, minute=0, second=0, microsecond=0)
        near = self.log_at(s, created, created.date() - timedelta(days=1))
        far_session = day(s.week, day_number=2)
        far = make_log(
            far_session,
            s.athlete,
            date=created.date() - timedelta(days=2),
            created=created,
        )
        flagged = set(SessionLog.objects.backdated().values_list("pk", flat=True))
        assert flagged == {far.pk}
        unflagged = set(SessionLog.objects.not_backdated().values_list("pk", flat=True))
        assert unflagged == {near.pk}


# -- athlete cell write ------------------------------------------------------


class TestAthleteCellWriteDate:
    def test_a_past_date_creates_the_log_on_that_date_with_no_pr_toast(self, client):
        s = seed()
        client.force_login(s.athlete)
        past = days_ago(14)
        resp = dated_write(client, s, "225 x 5", iso(past))
        assert resp.status_code == 200, resp.content
        assert the_log(s.session, s.athlete).date == past
        # The first set of a lift is a record, but a backdated one never toasts.
        assert resp.json()["new_records"] == []
        # ...yet it counts in the records book, with its own date.
        records = personal_records.personal_records(s.athlete, unit=s.plan.unit)
        assert len(records) == 1
        assert next(iter(records.values())).date == past

    def test_the_same_write_dated_today_still_fires_the_toast(self, client):
        s = seed()
        client.force_login(s.athlete)
        resp = dated_write(client, s, "225 x 5", iso(today()))
        assert resp.status_code == 200
        assert len(resp.json()["new_records"]) == 1
        assert the_log(s.session, s.athlete).date == today()

    def test_no_date_behaves_as_before(self, client):
        s = seed()
        client.force_login(s.athlete)
        resp = write_cell(client, s.session, s.squat, 1, "225 x 5")
        assert resp.status_code == 200
        assert the_log(s.session, s.athlete).date == timezone.localdate()
        assert len(resp.json()["new_records"]) == 1

    def test_the_posted_date_is_ignored_when_the_log_exists(self, client):
        s = seed()
        client.force_login(s.athlete)
        dated_write(client, s, "225 x 5", iso(days_ago(14)))
        resp = dated_write(client, s, "100 x 5", iso(days_ago(3)), line=2)
        assert resp.status_code == 200
        assert the_log(s.session, s.athlete).date == days_ago(14)

    def test_a_later_write_on_a_backdated_log_still_has_no_toast(self, client):
        s = seed()
        client.force_login(s.athlete)
        dated_write(client, s, "100 x 5", iso(days_ago(14)))
        resp = dated_write(client, s, "300 x 5", iso(days_ago(14)), line=2)
        assert resp.json()["new_records"] == []

    @pytest.mark.parametrize(
        "bad",
        [
            "yesterday",
            "2026-13-40",
            20260101,
            ["x"],
            "future",
            "0026-11-30",
            "1999-12-31",
        ],
    )
    def test_a_bad_date_is_ignored_and_the_line_is_still_saved(self, client, bad):
        """A bad date must never cost the athlete their typed line (#756).

        The log, if created, is dated today as before, and the response's
        ``log_date`` tells the page which date was kept.
        """
        s = seed()
        client.force_login(s.athlete)
        if bad == "future":
            bad = iso(days_ago(-3))
        resp = dated_write(client, s, "225 x 5", bad)
        assert resp.status_code == 200, resp.content
        log = the_log(s.session, s.athlete)
        assert log.date == timezone.localdate()
        assert resp.json()["log_date"] == iso(timezone.localdate())
        assert LoggedSet.objects.filter(session_log=log).count() == 1
        from store_project.meso.models import Prescription

        assert (
            Prescription.objects.get(
                exercise_slot=s.squat.exercise_slot, week=s.week, line=1
            ).text
            == "225 x 5"
        )

    def test_a_bad_date_does_not_move_an_existing_log(self, client):
        s = seed()
        client.force_login(s.athlete)
        dated_write(client, s, "225 x 5", iso(days_ago(14)))
        resp = dated_write(client, s, "100 x 5", iso(days_ago(-3)), line=2)
        assert resp.status_code == 200
        assert the_log(s.session, s.athlete).date == days_ago(14)

    def test_tomorrow_in_utc_is_the_latest_date_a_write_will_use(self, client):
        """The future bound is ``now + 14h`` (UTC+14 is the furthest-ahead zone)."""
        s = seed()
        client.force_login(s.athlete)
        ahead = (timezone.now() + timedelta(hours=14)).date()
        resp = dated_write(client, s, "225 x 5", iso(ahead))
        assert resp.status_code == 200, resp.content
        assert the_log(s.session, s.athlete).date == ahead

        s2 = seed()
        client.force_login(s2.athlete)
        beyond = ahead + timedelta(days=1)
        resp = dated_write(client, s2, "230 x 5", iso(beyond))
        assert resp.status_code == 200
        assert the_log(s2.session, s2.athlete).date == timezone.localdate()

    def test_a_blank_set_with_a_date_creates_no_log(self, client):
        """Never an empty dated PENDING log: the date alone mints nothing."""
        s = seed()
        client.force_login(s.athlete)
        resp = dated_write(client, s, "", iso(days_ago(14)))
        assert resp.status_code == 200
        assert not SessionLog.objects.exists()


# -- athlete date change -----------------------------------------------------


class TestAthleteDateOnly:
    def test_changes_only_the_date(self, client):
        s = seed()
        client.force_login(s.athlete)
        write_cell(client, s.session, s.squat, 1, "225 x 5")
        log_post(client, s.session, {"notes": "felt good", "status": "pending"})
        before = the_log(s.session, s.athlete)
        SessionLog.objects.filter(pk=before.pk).update(opened_by_coach=True)
        v0 = read_plan_sync(s.plan.pk)

        resp = log_post(
            client, s.session, {"date": iso(days_ago(14)), "date_only": True}
        )
        assert resp.status_code == 200, resp.content
        after = the_log(s.session, s.athlete)
        assert after.date == days_ago(14)
        assert after.status == SessionLog.Status.PENDING
        assert after.notes == "felt good"
        assert after.opened_by_coach is False
        assert resp.json()["log"]["date"] == iso(days_ago(14))
        assert read_plan_sync(s.plan.pk) > v0

    def test_never_flips_a_pending_log_to_done_nor_downgrades_a_done_one(self, client):
        s = seed()
        client.force_login(s.athlete)
        write_cell(client, s.session, s.squat, 1, "225 x 5")
        log_post(client, s.session, {"date": iso(days_ago(5)), "date_only": True})
        assert the_log(s.session, s.athlete).status == SessionLog.Status.PENDING
        log_post(client, s.session, {})  # Finish
        assert the_log(s.session, s.athlete).status == SessionLog.Status.DONE
        log_post(client, s.session, {"date": iso(days_ago(9)), "date_only": True})
        log = the_log(s.session, s.athlete)
        assert log.status == SessionLog.Status.DONE
        assert log.date == days_ago(9)

    def test_is_a_no_op_success_without_a_log(self, client):
        s = seed()
        client.force_login(s.athlete)
        v0 = read_plan_sync(s.plan.pk)
        resp = log_post(
            client, s.session, {"date": iso(days_ago(14)), "date_only": True}
        )
        assert resp.status_code == 200, resp.content
        body = resp.json()
        assert body["ok"] is True
        assert body["log"]["id"] is None
        assert not SessionLog.objects.exists()
        assert read_plan_sync(s.plan.pk) == v0

    def test_an_unchanged_date_does_not_bump_the_sync_stamp(self, client):
        s = seed()
        client.force_login(s.athlete)
        dated_write(client, s, "225 x 5", iso(days_ago(14)))
        v0 = read_plan_sync(s.plan.pk)
        resp = log_post(
            client, s.session, {"date": iso(days_ago(14)), "date_only": True}
        )
        assert resp.status_code == 200
        assert read_plan_sync(s.plan.pk) == v0

    def test_a_future_date_is_rejected_in_every_form(self, client):
        s = seed()
        client.force_login(s.athlete)
        dated_write(client, s, "225 x 5", iso(days_ago(2)))
        future = iso(days_ago(-3))
        for body in (
            {"date": future, "date_only": True},
            {"date": future},  # Finish with an explicit date
            {"date": future, "notes": "x"},
        ):
            resp = log_post(client, s.session, body)
            assert resp.status_code == 400
            assert FUTURE_MESSAGE in resp.content.decode()
        log = the_log(s.session, s.athlete)
        assert log.date == days_ago(2)
        assert log.status == SessionLog.Status.PENDING
        assert log.notes == ""

    @pytest.mark.parametrize("old", ["0026-11-30", "1999-12-31"])
    def test_a_year_before_2000_is_a_400_in_every_form(self, client, old):
        s = seed()
        client.force_login(s.athlete)
        dated_write(client, s, "225 x 5", iso(days_ago(2)))
        for body in ({"date": old, "date_only": True}, {"date": old}):
            resp = log_post(client, s.session, body)
            assert resp.status_code == 400
            assert YEAR_MESSAGE in resp.content.decode()
        log = the_log(s.session, s.athlete)
        assert log.date == days_ago(2)
        assert log.status == SessionLog.Status.PENDING

    def test_2000_01_01_is_the_first_accepted_date(self, client):
        s = seed()
        client.force_login(s.athlete)
        dated_write(client, s, "225 x 5", iso(days_ago(2)))
        resp = log_post(client, s.session, {"date": "2000-01-01", "date_only": True})
        assert resp.status_code == 200
        assert the_log(s.session, s.athlete).date.isoformat() == "2000-01-01"

    def test_date_only_without_a_date_is_a_400(self, client):
        s = seed()
        client.force_login(s.athlete)
        dated_write(client, s, "225 x 5", iso(days_ago(2)))
        resp = log_post(client, s.session, {"date_only": True})
        assert resp.status_code == 400

    def test_posts_without_date_only_are_unchanged(self, client):
        s = seed()
        client.force_login(s.athlete)
        resp = log_post(client, s.session, {"date": iso(days_ago(4))})
        assert resp.status_code == 200
        log = the_log(s.session, s.athlete)
        assert log.status == SessionLog.Status.DONE
        assert log.date == days_ago(4)


# -- coach date change -------------------------------------------------------


class TestCoachLogDate:
    def test_moves_the_date_and_returns_the_contract_body(self, client):
        s = seed()
        client.force_login(s.coach)
        log = coach_set(client, s)
        assert log.opened_by_coach is True
        before_activity = log.last_activity_at
        v0 = read_plan_sync(s.plan.pk)
        actions = PlanAction.objects.count()

        resp = post_date(client, date_url(s), iso(days_ago(14)))
        assert resp.status_code == 200, resp.content
        body = resp.json()
        assert body["ok"] is True
        assert body["session_log"] == {
            "session_id": s.session.pk,
            "logged": True,
            "date": iso(days_ago(14)),
        }
        assert body["sync_v"] > v0
        log.refresh_from_db()
        assert log.date == days_ago(14)
        assert log.status == SessionLog.Status.PENDING
        assert log.opened_by_coach is True
        assert log.last_activity_at > before_activity
        assert PlanAction.objects.count() == actions

    def test_the_whole_story_training_log_records_and_cadence(self, client):
        s = seed()
        client.force_login(s.coach)
        log = coach_set(client, s)
        resp = post_date(client, date_url(s), iso(days_ago(14)))
        assert resp.status_code == 200
        # The athlete finishes it (DONE-only reads need that).
        client.force_login(s.athlete)
        log_post(client, s.session, {})
        log.refresh_from_db()
        assert log.status == SessionLog.Status.DONE
        assert log.date == days_ago(14)

        # Training log shows that date.
        entry = presenters.training_log_logs(s.athlete).get()
        assert entry.pk == log.pk
        assert entry.date == days_ago(14)
        # Records book shows the lift with that date.
        records = personal_records.personal_records(s.athlete, unit=s.plan.unit)
        assert [r.date for r in records.values()] == [days_ago(14)]
        # Cadence does not read as today.
        last = adherence.link_last_trained(s.rel)
        assert last is not None and last.pk == log.pk
        assert adherence.link_recency_days(s.rel) == 14
        assert adherence.link_session_count(s.rel, days=7) == 0
        assert adherence.link_session_count(s.rel, days=30) == 1

    def test_no_log_is_a_409_that_creates_nothing(self, client):
        s = seed()
        client.force_login(s.coach)
        resp = post_date(client, date_url(s), iso(days_ago(3)))
        assert resp.status_code == 409
        assert resp.json()["message"] == "Nothing is logged for this day yet."
        assert not SessionLog.objects.exists()

    def test_future_date_rejected_with_nothing_persisted(self, client):
        s = seed()
        client.force_login(s.coach)
        log = coach_set(client, s)
        resp = post_date(client, date_url(s), iso(days_ago(-3)))
        assert resp.status_code == 400
        assert resp.json()["message"] == FUTURE_MESSAGE
        log.refresh_from_db()
        assert log.date == timezone.localdate()

    @pytest.mark.parametrize("old", ["0026-11-30", "1999-12-31"])
    def test_a_year_before_2000_is_a_400(self, client, old):
        s = seed()
        client.force_login(s.coach)
        log = coach_set(client, s)
        resp = post_date(client, date_url(s), old)
        assert resp.status_code == 400
        assert resp.json()["message"] == YEAR_MESSAGE
        log.refresh_from_db()
        assert log.date == timezone.localdate()

    @pytest.mark.parametrize("bad", [None, "", "soon", 5, "2026-02-30"])
    def test_bad_dates_are_400_with_a_message(self, client, bad):
        s = seed()
        client.force_login(s.coach)
        coach_set(client, s)
        resp = post_date(client, date_url(s), bad)
        assert resp.status_code == 400
        assert isinstance(resp.json()["message"], str)

    def test_same_date_changes_nothing(self, client):
        s = seed()
        client.force_login(s.coach)
        log = coach_set(client, s)
        v0 = read_plan_sync(s.plan.pk)
        activity = SessionLog.objects.get(pk=log.pk).last_activity_at
        resp = post_date(client, date_url(s), iso(log.date))
        assert resp.status_code == 200
        assert read_plan_sync(s.plan.pk) == v0
        assert SessionLog.objects.get(pk=log.pk).last_activity_at == activity

    def test_anonymous_is_redirected_to_login(self, client):
        s = seed()
        coach_set_client = client
        coach_set_client.force_login(s.coach)
        coach_set(coach_set_client, s)
        coach_set_client.logout()
        resp = post_date(client, date_url(s), iso(days_ago(3)))
        assert resp.status_code in (302, 401, 403)
        assert the_log(s.session, s.athlete).date == timezone.localdate()

    def test_another_coach_is_refused_with_json(self, client):
        s = seed()
        client.force_login(s.coach)
        coach_set(client, s)
        client.force_login(UserFactory())
        resp = post_date(client, date_url(s), iso(days_ago(3)))
        assert resp.status_code == 403
        assert isinstance(resp.json()["message"], str)
        assert the_log(s.session, s.athlete).date == timezone.localdate()

    def test_the_athlete_cannot_use_the_coach_endpoint(self, client):
        s = seed()
        client.force_login(s.coach)
        coach_set(client, s)
        client.force_login(s.athlete)
        resp = post_date(client, date_url(s), iso(days_ago(3)))
        assert resp.status_code == 403
        assert the_log(s.session, s.athlete).date == timezone.localdate()

    def test_a_template_is_refused(self, client):
        s = seed()
        template = PlanFactory(
            relationship=None, owner=s.coach, is_template=True, title="Tpl"
        )
        meso = MesocycleFactory(plan=template, name="T", order=0)
        week = WeekFactory(mesocycle=meso, index=1)
        session = day(week, day_number=1)
        presc(session, name="Squat")
        client.force_login(s.coach)
        resp = client.post(
            reverse(
                "meso:api_session_log_date",
                kwargs={"plan_id": template.pk, "pk": session.pk},
            ),
            data=json.dumps({"date": iso(days_ago(3))}),
            content_type="application/json",
        )
        assert resp.status_code in (400, 409, 422)
        assert isinstance(resp.json()["message"], str)
        assert not SessionLog.objects.exists()

    def test_a_session_of_another_plan_is_a_404(self, client):
        s = seed()
        other_plan = PlanFactory(relationship=s.rel, title="Another")
        other_meso = MesocycleFactory(plan=other_plan, name="O", order=0)
        other_week = WeekFactory(mesocycle=other_meso, index=1)
        other = SimpleNamespace(plan=other_plan, week=other_week)
        client.force_login(s.coach)
        coach_set(client, s)
        resp = client.post(
            reverse(
                "meso:api_session_log_date",
                kwargs={"plan_id": other.plan.pk, "pk": s.session.pk},
            ),
            data=json.dumps({"date": iso(days_ago(3))}),
            content_type="application/json",
        )
        assert resp.status_code == 404
        assert isinstance(resp.json()["message"], str)

    def test_an_archived_plan_is_refused_with_a_409(self, client):
        s = seed()
        client.force_login(s.coach)
        coach_set(client, s)
        Plan.objects.filter(pk=s.plan.pk).update(status=Plan.Status.ARCHIVED)
        resp = post_date(client, date_url(s), iso(days_ago(3)))
        assert resp.status_code == 409
        assert resp.json()["message"] == "This program is archived."
        assert the_log(s.session, s.athlete).date == timezone.localdate()

    def test_a_plan_archived_while_the_request_waited_for_the_lock_is_refused(
        self, client
    ):
        """The pre-lock checks passed; the plan was archived before the lock was won."""
        s = seed()
        client.force_login(s.coach)
        coach_set(client, s)

        def archive_after_first_gate(plan):
            Plan.objects.filter(pk=plan.pk).update(status=Plan.Status.ARCHIVED)
            return True

        with mock.patch(
            "store_project.meso.views.billing_access.can_edit_plan",
            side_effect=archive_after_first_gate,
        ):
            resp = post_date(client, date_url(s), iso(days_ago(3)))
        assert resp.status_code == 409
        assert resp.json()["message"] == "This program is archived."
        assert the_log(s.session, s.athlete).date == timezone.localdate()

    def test_a_relationship_ended_while_the_request_waited_is_refused(self, client):
        s = seed()
        client.force_login(s.coach)
        coach_set(client, s)
        from store_project.meso.models import CoachAthlete

        def end_after_first_gate(plan):
            CoachAthlete.objects.filter(pk=plan.relationship_id).update(
                status=CoachAthlete.Status.ENDED
            )
            return True

        with mock.patch(
            "store_project.meso.views.billing_access.can_edit_plan",
            side_effect=end_after_first_gate,
        ):
            resp = post_date(client, date_url(s), iso(days_ago(3)))
        assert resp.status_code == 403
        assert isinstance(resp.json()["message"], str)
        assert the_log(s.session, s.athlete).date == timezone.localdate()

    def test_an_over_limit_plan_is_refused_like_other_coach_writes(self, client):
        s = seed()
        client.force_login(s.coach)
        coach_set(client, s)
        with mock.patch(
            "store_project.meso.views.billing_access.can_edit_plan", return_value=False
        ):
            resp = post_date(client, date_url(s), iso(days_ago(3)))
        assert resp.status_code == 402
        assert isinstance(resp.json()["message"], str)
        assert the_log(s.session, s.athlete).date == timezone.localdate()


# -- payload contract --------------------------------------------------------


def day_of(grid, s):
    return next(
        d for d in grid["days"] if d["session_slot_id"] == s.session.session_slot_id
    )


class TestDesignerPayloadContract:
    def test_session_log_dates_in_the_grid(self, client):
        s = seed()
        grid = serializers.serialize_mesocycle_grid(s.meso)
        assert day_of(grid, s)["session_log_dates"] == {}

        make_log(s.session, s.athlete, date=days_ago(14))
        grid = serializers.serialize_mesocycle_grid(s.meso)
        assert day_of(grid, s)["session_log_dates"] == {
            str(s.week.pk): iso(days_ago(14))
        }

    def test_a_dateless_log_is_present_with_null(self):
        s = seed()
        make_log(s.session, s.athlete, date=None)
        grid = serializers.serialize_mesocycle_grid(s.meso)
        assert day_of(grid, s)["session_log_dates"] == {str(s.week.pk): None}

    def test_empty_on_a_template(self):
        s = seed()
        template = PlanFactory(
            relationship=None, owner=s.coach, is_template=True, title="Tpl"
        )
        meso = MesocycleFactory(plan=template, name="T", order=0)
        week = WeekFactory(mesocycle=meso, index=1)
        session = day(week, day_number=1)
        presc(session, name="Squat")
        grid = serializers.serialize_mesocycle_grid(meso)
        assert all(d["session_log_dates"] == {} for d in grid["days"])

    def test_no_n_plus_one_over_many_weeks(self, django_assert_max_num_queries):
        s = seed()
        base = None
        for index in range(3, 9):
            week = WeekFactory(mesocycle=s.meso, index=index)
            sess = day(week, session_slot=s.session.session_slot)
            presc(exercise_slot=s.squat.exercise_slot, week=week)
            make_log(sess, s.athlete, date=days_ago(index))
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as ctx:
            grid = serializers.serialize_mesocycle_grid(s.meso)
        base = len(ctx)
        # one more logged week must not add a query
        week = WeekFactory(mesocycle=s.meso, index=20)
        sess = day(week, session_slot=s.session.session_slot)
        presc(exercise_slot=s.squat.exercise_slot, week=week)
        make_log(sess, s.athlete, date=days_ago(1))
        with CaptureQueriesContext(connection) as ctx2:
            serializers.serialize_mesocycle_grid(s.meso)
        assert len(ctx2) == base
        assert len(day_of(grid, s)["session_log_dates"]) == 6

    def test_the_sub_line_write_response_carries_session_log(self, client):
        s = seed()
        client.force_login(s.coach)
        # A cue on a day nothing is logged for: the control stays hidden.
        resp = coach_write(client, s, "pause at the bottom", kind="cue")
        assert resp.status_code == 200
        assert resp.json()["session_log"] == {
            "session_id": s.session.pk,
            "logged": False,
            "date": None,
        }
        # Logging a set creates the log: the control appears with its date.
        resp = coach_write(client, s, "225 x 5", line=2, kind="set")
        assert resp.json()["session_log"] == {
            "session_id": s.session.pk,
            "logged": True,
            "date": iso(timezone.localdate()),
        }

    def test_a_log_with_a_null_date_is_logged_true_with_date_null(self, client):
        """Telling "no log" from "a log with no date" is the designer's need."""
        s = seed()
        client.force_login(s.coach)
        make_log(s.session, s.athlete, date=None, status=SessionLog.Status.PENDING)
        resp = coach_write(client, s, "pause at the bottom", kind="cue")
        assert resp.status_code == 200
        assert resp.json()["session_log"] == {
            "session_id": s.session.pk,
            "logged": True,
            "date": None,
        }

    def test_the_replay_and_unchanged_responses_carry_logged_too(self, client):
        s = seed()
        client.force_login(s.coach)
        make_log(s.session, s.athlete, date=days_ago(3))
        first = coach_write(client, s, "225 x 5", kind="set", intent="new", token="t1")
        assert first.json()["session_log"]["logged"] is True
        replay = coach_write(client, s, "225 x 5", kind="set", intent="new", token="t1")
        assert replay.status_code == 200
        assert replay.json()["session_log"] == {
            "session_id": s.session.pk,
            "logged": True,
            "date": iso(days_ago(3)),
        }
        # The athlete's own line, re-posted unchanged by the coach's designer.
        client.force_login(s.athlete)
        write_cell(client, s.session, s.squat, 2, "100 x 5")
        client.force_login(s.coach)
        same = coach_write(client, s, "100 x 5", line=2)
        assert same.status_code == 200
        assert same.json()["session_log"]["logged"] is True

    def test_the_write_response_reflects_a_log_reaped_by_the_write(self, client):
        s = seed()
        client.force_login(s.coach)
        coach_set(client, s)
        # Blanking the coach's only set reaps the log it opened.
        resp = coach_write(client, s, "")
        assert resp.status_code == 200
        assert not SessionLog.objects.exists()
        assert resp.json()["session_log"]["date"] is None
        assert resp.json()["session_log"]["logged"] is False

    def test_no_session_log_key_for_a_template(self, client):
        s = seed()
        template = PlanFactory(
            relationship=None, owner=s.coach, is_template=True, title="Tpl"
        )
        meso = MesocycleFactory(plan=template, name="T", order=0)
        week = WeekFactory(mesocycle=meso, index=1)
        session = day(week, day_number=1)
        squat = presc(session, name="Squat")
        client.force_login(s.coach)
        resp = client.post(
            reverse(
                "meso:api_cell_line_write",
                kwargs={"plan_id": template.pk, "slot_id": squat.exercise_slot.pk},
            ),
            data=json.dumps({"week_id": week.pk, "line": 1, "text": "a cue"}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert "session_log" not in resp.json()


# -- athlete page ------------------------------------------------------------


class TestAthletePage:
    def test_the_page_has_the_workout_date_input_and_sync_carries_the_date(
        self, client
    ):
        s = seed()
        client.force_login(s.athlete)
        dated_write(client, s, "225 x 5", iso(days_ago(14)))
        page = client.get(reverse("meso:athlete_session", kwargs={"pk": s.session.pk}))
        html = page.content.decode()
        assert 'data-testid="workout-date"' in html
        assert iso(days_ago(14)) in html
        sync = client.get(
            reverse("meso:athlete_session_sync", kwargs={"pk": s.session.pk}),
            {"v": 0},
        )
        assert sync.json()["date"] == iso(days_ago(14))

    def test_the_date_is_null_in_the_payload_without_a_log(self, client):
        s = seed()
        client.force_login(s.athlete)
        bump_plan_sync(s.plan.pk)  # something changed, so the poll answers in full
        sync = client.get(
            reverse("meso:athlete_session_sync", kwargs={"pk": s.session.pk}),
            {"v": 0},
        )
        assert sync.json()["date"] is None


# -- cadence and the feed ----------------------------------------------------


class TestCadenceKeysBackdatedLogsOnTheirDate:
    def test_a_non_backdated_log_is_unchanged(self):
        s = seed()
        make_log(s.session, s.athlete, date=timezone.localdate())
        assert adherence.link_recency_days(s.rel) == 0
        assert adherence.link_session_count(s.rel) == 1

    def test_the_most_recent_by_effective_time_wins(self):
        s = seed()
        s2 = day(s.week, day_number=2)
        s3 = day(s.week, day_number=3)
        # Entered just now but dated 20 days ago; and a real log from 3 days ago.
        old = make_log(s.session, s.athlete, date=days_ago(20))
        recent = make_log(
            s2,
            s.athlete,
            date=days_ago(3),
            created=timezone.now() - timedelta(days=3),
        )
        assert adherence.link_last_trained(s.rel).pk == recent.pk
        assert adherence.link_recency_days(s.rel) == 3
        # A backdated log newer than the real one wins on its date. Two days
        # back, not one: a log dated yesterday is only backdated after 12:00 UTC
        # (the 12h tolerance), which made this test hour-dependent.
        newer = make_log(s3, s.athlete, date=days_ago(2))
        assert newer.is_backdated
        assert adherence.link_last_trained(s.rel).pk == newer.pk
        assert adherence.link_recency_days(s.rel) == 2
        assert old.is_backdated

    def test_session_count_windows_a_backdated_log_on_its_date(self):
        s = seed()
        s2 = day(s.week, day_number=2)
        make_log(s.session, s.athlete, date=days_ago(20))  # entered now, dated old
        make_log(s2, s.athlete, date=days_ago(5))
        assert adherence.link_session_count(s.rel, days=14) == 1
        assert adherence.link_session_count(s.rel, days=30) == 2

    def test_a_backfill_does_not_flood_the_top_of_the_feed(self):
        s = seed()
        sessions = [day(s.week, day_number=n) for n in range(2, 8)]
        real = make_log(s.session, s.athlete, date=timezone.localdate())
        SessionLog.objects.filter(pk=real.pk).update(
            created_at=timezone.now() - timedelta(hours=5)
        )
        for n, sess in enumerate(sessions):
            make_log(sess, s.athlete, date=days_ago(10 + n))  # entered just now
        feed = adherence.recent_logs(s.coach, limit=3)
        assert feed[0].pk == real.pk
        assert [log.date for log in feed[1:]] == [days_ago(10), days_ago(11)]

    def test_the_pre_limit_and_the_merge_agree_on_same_date_backdated_logs(self):
        """Two backdated logs, one date, pk order opposite to created_at order."""
        s = seed()
        s2 = day(s.week, day_number=2)
        early = timezone.now() - timedelta(hours=3)
        late = timezone.now() - timedelta(hours=1)
        # The higher pk is the OLDER write.
        newer_write = make_log(s.session, s.athlete, date=days_ago(10), created=late)
        older_write = make_log(s2, s.athlete, date=days_ago(10), created=early)
        assert older_write.pk > newer_write.pk
        by_one = adherence.recent_logs(s.coach, limit=1)
        by_two = adherence.recent_logs(s.coach, limit=2)
        assert by_one[0].pk == by_two[0].pk == newer_write.pk
        assert adherence.link_last_trained(s.rel).pk == newer_write.pk

    def test_the_feed_label_reads_from_the_workout_date(self):
        s = seed()
        make_log(s.session, s.athlete, date=days_ago(14))
        events = presenters.roster_activity(s.coach)
        assert events and "week" in events[0]["when"]
        assert events[0]["when"] != "just now"


# -- settle ------------------------------------------------------------------


def backdated_log_with_a_set(client, s, quiet_minutes_ago):
    client.force_login(s.athlete)
    resp = dated_write(client, s, "100 x 5", iso(days_ago(14)))
    assert resp.status_code == 200
    log = the_log(s.session, s.athlete)
    assert log.is_backdated
    SessionLog.objects.filter(pk=log.pk).update(
        last_activity_at=timezone.now() - timedelta(minutes=quiet_minutes_ago)
    )
    return log


class TestSettleBackdated:
    def test_a_backdated_log_quiet_for_61_minutes_settles(self, client):
        s = seed()
        log = backdated_log_with_a_set(client, s, 61)
        assert settle.settle_quiet_logs() == 1
        log.refresh_from_db()
        assert log.status == SessionLog.Status.DONE

    def test_a_backdated_log_touched_10_minutes_ago_does_not(self, client):
        s = seed()
        log = backdated_log_with_a_set(client, s, 10)
        assert settle.settle_quiet_logs() == 0
        log.refresh_from_db()
        assert log.status == SessionLog.Status.PENDING

    def test_a_non_backdated_log_quiet_for_61_minutes_does_not(self, client):
        s = seed()
        client.force_login(s.athlete)
        write_cell(client, s.session, s.squat, 1, "100 x 5")
        log = the_log(s.session, s.athlete)
        assert not log.is_backdated
        SessionLog.objects.filter(pk=log.pk).update(
            last_activity_at=timezone.now() - timedelta(minutes=61)
        )
        assert settle.settle_quiet_logs() == 0
        log.refresh_from_db()
        assert log.status == SessionLog.Status.PENDING

    @override_settings(MESO_SETTLE_BACKDATED_QUIET_MINUTES=5)
    def test_the_quiet_period_is_configurable(self, client):
        s = seed()
        log = backdated_log_with_a_set(client, s, 10)
        assert settle.settle_quiet_logs() == 1
        log.refresh_from_db()
        assert log.status == SessionLog.Status.DONE

    def test_settle_log_rechecks_under_the_lock_with_the_same_rule(self, client):
        s = seed()
        log = backdated_log_with_a_set(client, s, 10)
        now = timezone.now()
        cutoff = now - settle.quiet_period()
        backdated_cutoff = now - settle.backdated_quiet_period()
        # A stale candidate (touched since the list was built) declines...
        assert (
            settle.settle_log(log.pk, cutoff=cutoff, backdated_cutoff=backdated_cutoff)
            is False
        )
        # ...and once quiet past the short period it settles, though far short of 24h.
        SessionLog.objects.filter(pk=log.pk).update(
            last_activity_at=now - timedelta(minutes=90)
        )
        assert (
            settle.settle_log(log.pk, cutoff=cutoff, backdated_cutoff=backdated_cutoff)
            is True
        )

    def test_a_settled_backdated_log_keeps_its_date(self, client):
        s = seed()
        log = backdated_log_with_a_set(client, s, 61)
        settle.settle_quiet_logs()
        log.refresh_from_db()
        assert log.date == days_ago(14)


# -- records / 1RM -----------------------------------------------------------


class TestOneRmIsOrderIndependent:
    def test_the_estimate_is_a_max_over_done_sets_not_a_latest_wins(self, client):
        """No ``created_at`` ordering decides it, so a backdated log can't displace it."""
        from store_project.meso import one_rm

        s = seed()
        client.force_login(s.athlete)
        write_cell(client, s.session, s.squat, 1, "200 x 5")
        log_post(client, s.session, {})
        before = one_rm.derive_one_rm_values(s.athlete, unit=s.plan.unit)
        assert len(before) == 1
        # A backfilled lighter set, ENTERED after, dated long ago, finished.
        s2 = day(s.week, day_number=2)
        cell = presc(s2, name="Box Squat", sets="3", reps="6", load="70", rpe="7")
        client.force_login(s.athlete)
        cell_post(
            client,
            s2,
            {
                "exercise_id": cell.pk,
                "line": 1,
                "text": "100 x 5",
                "date": iso(days_ago(60)),
            },
        )
        log_post(client, s2, {})
        after = one_rm.derive_one_rm_values(s.athlete, unit=s.plan.unit)
        assert after == before
