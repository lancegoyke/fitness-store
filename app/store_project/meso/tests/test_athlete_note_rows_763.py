"""#763 — a coach row with no prescription is a quiet note, not an empty logging card.

A rest day whose only row is "Off or walk" is stored as an ordinary exercise row
whose line-0 cell is blank. The athlete page marks it ``note_row`` (the client then
draws no "target" line and pads no empty inputs); anything the athlete has logged,
any coach prescription text or cue, and a skipped cell keep today's rendering.
"""

import pytest
from django.urls import reverse

from store_project.meso import presenters
from store_project.meso.tests._helpers import presc
from store_project.meso.tests._helpers import sub_line
from store_project.meso.tests.test_parse_at_commit import log_post
from store_project.meso.tests.test_parse_at_commit import seed
from store_project.meso.tests.test_parse_at_commit import write_cell

pytestmark = pytest.mark.django_db


def page(client, session):
    resp = client.get(reverse("meso:athlete_session", kwargs={"pk": session.pk}))
    assert resp.status_code == 200
    return resp


def seed_walk():
    """A day whose ONLY row is a blank "Off or walk" (the squat is skipped away)."""
    s = seed()
    s.squat.skipped = True
    s.squat.save(update_fields=["skipped"])
    s.rdl.skipped = True
    s.rdl.save(update_fields=["skipped"])
    s.walk = presc(s.session, name="Off or walk", order=2, text="")
    return s


def by_name(resp, name):
    return next(e for e in resp.context["log_data"]["exercises"] if e["name"] == name)


class TestNoteRowDetection:
    def test_blank_coach_row_is_a_note_row(self, client):
        s = seed_walk()
        client.force_login(s.athlete)

        resp = page(client, s.session)

        assert by_name(resp, "Off or walk")["note_row"] is True
        (card,) = resp.context["session"]["exercises"]
        assert card["note_row"] is True

    def test_row_with_prescription_text_is_not(self, client):
        s = seed()
        client.force_login(s.athlete)

        resp = page(client, s.session)

        assert by_name(resp, "Box Squat")["note_row"] is False

    def test_blank_row_with_only_a_coach_sub_line_is_not(self, client):
        s = seed_walk()
        sub_line(s.walk, "Easy 30 minutes")
        client.force_login(s.athlete)

        resp = page(client, s.session)

        assert by_name(resp, "Off or walk")["note_row"] is False

    def test_blank_coach_sub_line_does_not_count(self, client):
        s = seed_walk()
        sub_line(s.walk, "   ")
        client.force_login(s.athlete)

        resp = page(client, s.session)

        assert by_name(resp, "Off or walk")["note_row"] is True

    def test_blank_row_with_a_logged_line_stays_a_note_row(self, client):
        s = seed_walk()
        client.force_login(s.athlete)
        assert (
            write_cell(client, s.session, s.walk, 1, "walked 30 min").status_code == 200
        )

        resp = page(client, s.session)

        row = by_name(resp, "Off or walk")
        assert row["note_row"] is True
        assert [line["text"] for line in row["sub_lines"]] == ["walked 30 min"]

    def test_blank_row_with_a_logged_set_stays_a_note_row(self, client):
        s = seed_walk()
        client.force_login(s.athlete)
        assert write_cell(client, s.session, s.walk, 1, "100 x 5").status_code == 200

        assert by_name(page(client, s.session), "Off or walk")["note_row"] is True

    def test_cleared_line_makes_it_a_note_row_again(self, client):
        s = seed_walk()
        client.force_login(s.athlete)
        write_cell(client, s.session, s.walk, 1, "walked")
        write_cell(client, s.session, s.walk, 1, "")

        assert by_name(page(client, s.session), "Off or walk")["note_row"] is True

    def test_coach_set_line_on_a_blank_row_stays_a_note_row(self, client):
        s = seed_walk()
        line = sub_line(s.walk, "walked 30 min", athlete_authored=True)
        line.entered_by_coach = True
        line.save(update_fields=["entered_by_coach"])
        client.force_login(s.athlete)

        row = by_name(page(client, s.session), "Off or walk")
        assert row["note_row"] is True
        assert row["sub_lines"][0]["entered_by_coach"] is True

    def test_skipped_blank_cell_is_not_shown_at_all(self, client):
        s = seed_walk()
        s.walk.skipped = True
        s.walk.save(update_fields=["skipped"])
        client.force_login(s.athlete)

        resp = page(client, s.session)

        assert resp.context["log_data"]["exercises"] == []

    def test_note_row_keeps_its_note_tempo_and_rest(self, client):
        s = seed_walk()
        slot = s.walk.exercise_slot
        slot.note = "Keep it easy"
        slot.tempo = "n/a"
        slot.rest = "none"
        slot.save(update_fields=["note", "tempo", "rest"])
        client.force_login(s.athlete)

        resp = page(client, s.session)

        (card,) = resp.context["session"]["exercises"]
        assert (card["note_row"], card["note"], card["tempo"], card["rest"]) == (
            True,
            "Keep it easy",
            "n/a",
            "none",
        )
        # The hydration payload carries them too (the client draws the card).
        row = by_name(resp, "Off or walk")
        assert (row["tempo"], row["rest"]) == ("n/a", "none")


class TestNoteRowSurfaces:
    def test_sync_payload_carries_the_flag(self, client):
        s = seed_walk()
        client.force_login(s.athlete)
        url = reverse("meso:athlete_session_sync", kwargs={"pk": s.session.pk})

        type(s.plan).objects.filter(pk=s.plan.pk).update(sync_version=5)

        resp = client.get(url, {"v": 1})

        (row,) = resp.json()["exercises"]
        assert row["note_row"] is True

    def test_presenter_marks_it_too(self):
        s = seed_walk()

        ctx = presenters.athlete_session(s.session, s.athlete)

        assert [e["note_row"] for e in ctx["exercises"]] == [True]

    def test_template_gates_the_target_line_on_the_flag(self, client):
        s = seed_walk()
        client.force_login(s.athlete)

        html = page(client, s.session).content.decode()

        assert "noteCard(ex)" in html


class TestNoteOnlyDay:
    def test_a_note_only_day_opens_and_finishes(self, client):
        s = seed_walk()
        client.force_login(s.athlete)
        resp = page(client, s.session)
        assert resp.context["session"]["progress_label"] == "0 sets logged"
        assert 'data-testid="session-finish"' in resp.content.decode()

        done = log_post(client, s.session, {"status": "done"})

        assert done.status_code == 200
        assert done.json()["log"]["status"] == "done"
        assert page(client, s.session).context["log_data"]["status"] == "done"
