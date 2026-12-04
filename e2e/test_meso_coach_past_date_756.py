"""Coach journey: the designer's "Workout date" row (issue #756).

On a client's plan, typing a set line for the athlete opens a log dated today
and a "Workout date" row appears at the top of that day's table. The coach
moves it to a past date (committed on blur), a year before 2000 is refused by
the server, the athlete sees the date, and blanking the line reaps the log and
the row.

Desktop only: the designer is a desktop surface and the athlete screenshot is
taken at a fixed phone size, so this test does not use the viewport matrix.
"""

import datetime
from pathlib import Path

import pytest
from django.conf import settings
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect
from store_project.meso import presenters
from store_project.meso.models import SessionLog

pytestmark = pytest.mark.django_db

SHOTS = Path("/home/lance/meso-199-shots/756")


def _login(context, live_server, user):
    client = Client()
    client.force_login(user)
    context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": client.cookies[settings.SESSION_COOKIE_NAME].value,
                "url": live_server.url,
            }
        ]
    )


def _is_cell_post(response):
    return response.request.method == "POST" and "/cell/" in response.url


def _is_log_date_post(response):
    return response.request.method == "POST" and "/log-date/" in response.url


def test_coach_dates_a_workout_in_the_past(new_context, live_server, delivered_plan):
    plan = delivered_plan
    session_id = plan.session.pk
    today = timezone.localdate()
    past = today - datetime.timedelta(days=14)
    SHOTS.mkdir(parents=True, exist_ok=True)

    coach_context = new_context(
        viewport={"width": 1280, "height": 900},
    )
    _login(coach_context, live_server, plan.coach)
    coach = coach_context.new_page()
    coach.goto(reverse("meso:designer_plan", kwargs={"plan_id": plan.plan.pk}))
    expect(coach.get_by_test_id("meso-table-view")).to_be_visible()

    # 1. Nothing logged: no Workout date row.
    expect(coach.get_by_text("Workout date")).to_have_count(0)
    assert not SessionLog.objects.filter(session=plan.session).exists()

    # 2. A set line for the athlete in week 1. On a session the athlete has not
    # started, a new coach line is saved as a cue (a 3x5 must never become a
    # logged set by accident); the "log as set" chip is what makes it a set and
    # opens the log. The row appears without a reload, showing today.
    ghost = coach.get_by_test_id(f"cell-line-new-{plan.squat.pk}")
    ghost.click()
    ghost.fill("185 x 5")
    with coach.expect_response(_is_cell_post) as info:
        ghost.press("Enter")
    assert info.value.ok, (info.value.status, info.value.text())
    expect(coach.get_by_text("Workout date")).to_have_count(0)
    chip = coach.get_by_test_id(f"cell-line-kind-{plan.squat.pk}-1")
    with coach.expect_response(_is_cell_post) as info:
        chip.click()
    assert info.value.ok, (info.value.status, info.value.text())
    body = info.value.json()
    assert body.get("session_log", {}).get("session_id") == session_id, body
    date_input = coach.get_by_test_id(f"workout-date-{session_id}")
    expect(date_input).to_be_visible()
    expect(coach.get_by_text("Workout date", exact=True)).to_have_count(1)
    expect(date_input).to_have_value(today.isoformat())
    log = SessionLog.objects.get(session=plan.session, athlete=plan.athlete)
    assert log.date == today

    # 3. Move it two weeks back; blur commits.
    date_input.fill(past.isoformat())
    with coach.expect_response(_is_log_date_post) as info:
        date_input.blur()
    assert info.value.ok, (info.value.status, info.value.text())
    assert info.value.json()["session_log"]["date"] == past.isoformat()
    expect(date_input).to_have_value(past.isoformat())
    log.refresh_from_db()
    assert log.date == past
    coach.reload()
    date_input = coach.get_by_test_id(f"workout-date-{session_id}")
    expect(date_input).to_have_value(past.isoformat())
    coach.screenshot(path=str(SHOTS / "coach_designer_workout_date.png"))

    # 4. A year before 2000 is refused by the server; the date comes back.
    date_input.fill("0026-11-30")
    with coach.expect_response(_is_log_date_post) as info:
        date_input.blur()
    assert info.value.status == 400, info.value.status
    assert info.value.json()["message"] == "Check the year in the workout date."
    expect(coach.get_by_text("Check the year in the workout date.")).to_be_visible()
    expect(date_input).to_have_value(past.isoformat())
    log.refresh_from_db()
    assert log.date == past

    # 5. The athlete sees that date on the session page and in the Training log.
    athlete_context = new_context(
        viewport={"width": 390, "height": 844},
        is_mobile=True,
        has_touch=True,
        device_scale_factor=3,
    )
    _login(athlete_context, live_server, plan.athlete)
    athlete = athlete_context.new_page()
    athlete.goto(reverse("meso:athlete_session", kwargs={"pk": session_id}))
    field = athlete.get_by_test_id("workout-date")
    expect(field).to_be_visible()
    expect(field).to_have_value(past.isoformat())
    athlete.screenshot(path=str(SHOTS / "athlete_session_workout_date_phone.png"))
    athlete.goto(reverse("meso:athlete_log"))
    label = presenters._log_day_label(past, timezone.localdate())
    expect(athlete.get_by_test_id("training-log-entry").first).to_contain_text(label)

    # 6. Blank the coach's line: the log is reaped and the row goes.
    coach.reload()
    line = coach.get_by_test_id(f"cell-line-{plan.squat.pk}-1")
    expect(line).to_have_value("185 x 5")
    line.click()
    line.fill("")
    with coach.expect_response(_is_cell_post) as info:
        line.press("Enter")
    assert info.value.ok, (info.value.status, info.value.text())
    expect(coach.get_by_text("Workout date")).to_have_count(0)
    assert not SessionLog.objects.filter(
        session=plan.session, athlete=plan.athlete
    ).exists()
