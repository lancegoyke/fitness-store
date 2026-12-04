"""Athlete journey: record a workout on a past date (issue #756).

The athlete sets the "Workout date" to two weeks ago BEFORE anything is logged
(so the page just holds the value), types a set (the first cell write creates
the log with that date), and reloads: the date field and the typed line must
both still be there, and the Training log must list the workout under that
date, not today. A set entered for a past day is not news, so no "PR" mark
appears on the line even though it is the athlete's first ever.
"""

import datetime

import pytest
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect
from store_project.meso import presenters
from store_project.meso.models import SessionLog

pytestmark = pytest.mark.django_db


def test_athlete_records_a_workout_two_weeks_ago(
    page, viewport, shot, press, login, delivered_plan
):
    login(delivered_plan.athlete)
    past = timezone.localdate() - datetime.timedelta(days=14)

    page.goto(reverse("meso:athlete_session", kwargs={"pk": delivered_plan.session.pk}))
    date_field = page.get_by_test_id("workout-date")
    expect(date_field).to_be_visible()
    # Nothing is logged yet: the field starts on the browser's own today.
    expect(date_field).not_to_have_value("")
    date_field.fill(past.isoformat())
    expect(date_field).to_have_value(past.isoformat())
    shot("01-date-set")

    card = page.get_by_test_id("exercise-card").filter(has_text="Box Squat")
    sub_lines = card.get_by_test_id("sub-line-input")
    first_line = sub_lines.first
    press(first_line)
    first_line.fill("100 x 5")
    with page.expect_response(
        lambda r: r.request.method == "POST" and "/cell/" in r.url
    ) as cell_response:
        if viewport["is_phone"]:
            sub_lines.nth(1).tap()
        else:
            first_line.press("Tab")
    assert cell_response.value.ok
    assert cell_response.value.json()["new_records"] == []
    expect(card.get_by_test_id("sub-line-pr").first).not_to_be_visible()
    shot("02-typed")

    log = SessionLog.objects.get(
        session=delivered_plan.session, athlete=delivered_plan.athlete
    )
    assert log.date == past
    assert log.is_backdated

    page.reload()
    expect(page.get_by_test_id("workout-date")).to_have_value(past.isoformat())
    card = page.get_by_test_id("exercise-card").filter(has_text="Box Squat")
    expect(card.get_by_test_id("sub-line-input").first).to_have_value("100 x 5")
    shot("03-reloaded")

    # The Training log files the workout under that date.
    page.goto(reverse("meso:athlete_log"))
    label = presenters._log_day_label(past, timezone.localdate())
    expect(page.get_by_test_id("training-log-entry").first).to_contain_text(label)
    shot("04-training-log")
