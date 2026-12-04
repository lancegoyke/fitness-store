"""Athlete journey: a coach row with no prescription is a quiet note (#763).

A rest day whose only row is "Off or walk" (blank prescription, no sub-lines)
shows the athlete its name and no "target" line and no empty logging inputs.
The one "+ add a line" control still lets them write "walked 30 min"; after a
reload the card is still a note card holding just that line.
"""

import pytest
from django.urls import reverse
from playwright.sync_api import expect
from store_project.meso.models import Prescription
from store_project.meso.tests._helpers import day
from store_project.meso.tests._helpers import presc

pytestmark = pytest.mark.django_db

WALKED = "walked 30 min"


@pytest.fixture
def rest_day(delivered_plan):
    """A second day of the delivered week whose only row is a blank "Off or walk"."""
    session = day(delivered_plan.week, day_number=2, name="Rest")
    walk = presc(session, name="Off or walk", order=0, text="")
    return session, walk


def _card(page):
    return page.get_by_test_id("exercise-card").filter(has_text="Off or walk")


def test_note_row_is_quiet_and_can_still_be_logged(
    page, viewport, press, login, shot, delivered_plan, rest_day
):
    session, walk = rest_day
    login(delivered_plan.athlete)
    url = reverse("meso:athlete_session", kwargs={"pk": session.pk})
    page.goto(url)
    expect(page.get_by_role("heading", name="Rest")).to_be_visible()

    card = _card(page)
    expect(card).to_be_visible()
    expect(card.get_by_test_id("sub-line-input")).to_have_count(0)
    expect(card).not_to_contain_text("target")
    expect(card).not_to_contain_text("what you did")
    expect(page.get_by_test_id("set-progress")).to_have_text("0 sets logged")
    shot("after_note_row")

    press(card.get_by_role("button", name="+ add a line"))
    field = card.get_by_test_id("sub-line-input")
    expect(field).to_have_count(1)
    press(field)
    field.fill(WALKED)
    with page.expect_response(
        lambda response: response.request.method == "POST" and "/cell/" in response.url
    ) as response_info:
        # Blur by tapping the session note, the way a phone user moves on.
        press(page.get_by_test_id("session-note-input"))
    assert response_info.value.ok

    line = Prescription.objects.get(
        exercise_slot=walk.exercise_slot, week=walk.week, athlete_authored=True
    )
    assert line.text == WALKED

    page.reload()
    card = _card(page)
    # Still a note card: the logged line, no target and no padded empty inputs.
    expect(card.get_by_test_id("sub-line-input")).to_have_count(1)
    expect(card.get_by_test_id("sub-line-input")).to_have_value(WALKED)
    expect(card).not_to_contain_text("target")
    expect(card.get_by_role("button", name="+ add a line")).to_be_visible()
    shot("after_note_row_logged")
