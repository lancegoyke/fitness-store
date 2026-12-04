"""Phase 1 of the MCP connector (issue #754): the transport-free tool layer.

``store_project.meso.connector.tools`` exposes plain functions —
``create_template`` / ``list_templates`` / ``get_template`` — that take a coach
``User`` and JSON-like data (parsed model output, so untrusted). These tests pin
the contract: every validation problem is collected with a readable location,
a write is one atomic transaction that mirrors the import command's bookkeeping,
a dry run writes nothing, and a template read back with ``get_template`` can be
fed straight back into ``create_template``.
"""

import copy
from datetime import timedelta
from unittest import mock

import pytest
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from store_project.meso import views
from store_project.meso.connector import tools
from store_project.meso.connector.tools import ConnectorError
from store_project.meso.connector.tools import create_template
from store_project.meso.connector.tools import get_template
from store_project.meso.connector.tools import list_templates
from store_project.meso.management.commands.seed_meso_demo import build_block
from store_project.meso.models import ExerciseSlot
from store_project.meso.models import Mesocycle
from store_project.meso.models import Plan
from store_project.meso.models import PlanAction
from store_project.meso.models import Prescription
from store_project.meso.models import SandboxSession
from store_project.meso.models import SessionSlot
from store_project.meso.models import Week
from store_project.users.factories import UserFactory

pytestmark = pytest.mark.django_db


def program_blocks():
    """A real 4-week program (the issue's fixture), as the model would send it."""
    return [
        {
            "name": "Strength II",
            "week_count": 4,
            "days": [
                {
                    "day_number": 1,
                    "name": "Day 1",
                    "exercises": [
                        {
                            "name": "A) Explosive push up",
                            "tempo": "EXP",
                            "rest": "1m",
                            "weeks": ["3 x 3", "3 x 3", "3 x 3", "3 x 3"],
                        },
                        {
                            "name": "B) Barbell incline press",
                            "tempo": "201",
                            "rest": "3m",
                            "note": "Aim for max weight",
                            "weeks": [
                                {"text": "4 x 2", "lines": ["RPE 8"]},
                                {"text": "8 x 2", "lines": ["RPE 9"]},
                                {"text": "3 x 1", "lines": ["RPE 6"]},
                                {"text": "10 x 2", "lines": ["RPE 10"]},
                            ],
                        },
                        {
                            "name": "D1) Komodo crawl",
                            "weeks": [
                                "3 x 10 each",
                                "3 x 10 each",
                                "3 x 6 each",
                                "3 x 6 each",
                            ],
                        },
                        {
                            "name": "D2) Bear to oblique sit",
                            "weeks": [
                                "3 x 10 each",
                                "3 x 10 each",
                                "3 x 6 each",
                                "3 x 6 each",
                            ],
                        },
                    ],
                },
                {
                    "day_number": 2,
                    "name": "Day 2",
                    "exercises": [
                        {
                            "name": "Cardiac output development",
                            "note": "Keep heart rate 120-150 bpm",
                            "weeks": ["20-60 min"] * 4,
                        }
                    ],
                },
                {
                    "day_number": 7,
                    "name": "Day 7",
                    "exercises": [{"name": "Off or walk"}],
                },
            ],
        }
    ]


def minimal_blocks(**exercise):
    ex = {"name": "Squat", "weeks": ["5 x 5", "5 x 5"]}
    ex.update(exercise)
    return [{"week_count": 2, "days": [{"day_number": 1, "exercises": [ex]}]}]


@pytest.fixture
def coach():
    return UserFactory()


def meso_row_counts():
    return {
        model._meta.label: model.objects.count()
        for model in apps.get_app_config("meso").get_models()
    }


def errors_of(coach, **kwargs):
    kwargs.setdefault("title", "T")
    kwargs.setdefault("blocks", minimal_blocks())
    with pytest.raises(ConnectorError) as excinfo:
        create_template(coach, **kwargs)
    assert excinfo.value.code == "invalid_input"
    return excinfo.value.errors


def joined(errors):
    return "\n".join(errors)


def sandbox_user():
    user = UserFactory()
    SandboxSession.objects.create(
        user=user, expires_at=timezone.now() + timedelta(hours=1)
    )
    return user


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


class TestCreateRealisticProgram:
    def test_return_value(self, coach):
        result = create_template(
            coach, title="Strength II", blocks=program_blocks(), goal="Get strong"
        )
        plan = Plan.objects.get(pk=result["template_id"])
        assert result["title"] == "Strength II"
        assert result["unit"] == "lb"
        assert result["designer_path"] == reverse(
            "meso:designer_plan", kwargs={"plan_id": plan.pk}
        )
        assert result["counts"] == {
            "blocks": 1,
            "weeks": 4,
            "days": 3,
            "exercises": 6,
            "cells_with_text": 20,
        }
        assert not result.get("dry_run")
        text = result["summary_text"]
        assert "Strength II" in text
        assert "B) Barbell incline press" in text
        assert "4 x 2" in text  # week-1 cell
        assert "Off or walk" in text

    def test_plan_bookkeeping_mirrors_ui(self, coach):
        result = create_template(
            coach, title="Strength II", blocks=program_blocks(), goal="Get strong"
        )
        plan = Plan.objects.get(pk=result["template_id"])
        assert plan.is_template is True
        assert plan.owner == coach
        assert plan.relationship is None
        assert plan.status == Plan.Status.ACTIVE
        assert plan.unit == "lb"
        assert plan.goal == "Get strong"
        meso = plan.mesocycles.get()
        assert (meso.name, meso.order, meso.week_count) == ("Strength II", 0, 4)
        assert list(meso.weeks.values_list("index", flat=True)) == [1, 2, 3, 4]
        assert list(
            meso.session_slots.order_by("order").values_list("day_number", flat=True)
        ) == [1, 2, 7]

    def test_rows_and_cells_read_back(self, coach):
        result = create_template(coach, title="P", blocks=program_blocks())
        meso = Mesocycle.objects.get(plan_id=result["template_id"])
        day1 = SessionSlot.objects.get(mesocycle=meso, day_number=1)
        rows = list(day1.exercise_slots.order_by("order"))
        assert [r.name for r in rows] == [
            "A) Explosive push up",
            "B) Barbell incline press",
            "D1) Komodo crawl",
            "D2) Bear to oblique sit",
        ]
        press = rows[1]
        assert (press.tempo, press.rest, press.note) == (
            "201",
            "3m",
            "Aim for max weight",
        )
        cells = {
            (c.week.index, c.line): c.text
            for c in Prescription.objects.filter(exercise_slot=press)
        }
        assert cells[(1, 0)] == "4 x 2"
        assert cells[(4, 0)] == "10 x 2"
        assert cells[(1, 1)] == "RPE 8"
        assert cells[(4, 1)] == "RPE 10"

    def test_defaults_for_optional_names(self, coach):
        blocks = [{"week_count": 1, "days": [{"day_number": 3, "exercises": []}]}]
        result = create_template(coach, title="P", blocks=blocks)
        meso = Mesocycle.objects.get(plan_id=result["template_id"])
        assert meso.name == "Block 1"
        assert meso.session_slots.get().name == "Day 3"

    def test_unit_kg(self, coach):
        result = create_template(coach, title="P", blocks=minimal_blocks(), unit="kg")
        assert result["unit"] == "kg"
        assert Plan.objects.get(pk=result["template_id"]).unit == "kg"

    def test_multiple_blocks_in_order(self, coach):
        blocks = minimal_blocks() + minimal_blocks()
        blocks[0]["name"] = "First"
        blocks[1]["name"] = "Second"
        result = create_template(coach, title="P", blocks=blocks)
        assert result["counts"]["blocks"] == 2
        names = list(
            Mesocycle.objects.filter(plan_id=result["template_id"])
            .order_by("order")
            .values_list("name", flat=True)
        )
        assert names == ["First", "Second"]

    def test_title_and_names_stripped_text_only_right_trimmed(self, coach):
        blocks = minimal_blocks(
            name="  Squat  ", tempo=" 30X0 ", weeks=["  5 x 5   ", "5 x 5\n"]
        )
        result = create_template(coach, title="  Spaced Title  ", blocks=blocks)
        plan = Plan.objects.get(pk=result["template_id"])
        assert plan.title == "Spaced Title"
        row = ExerciseSlot.objects.get(session_slot__mesocycle__plan=plan)
        assert row.name == "Squat"
        assert row.tempo == "30X0"
        texts = {
            c.week.index: c.text for c in Prescription.objects.filter(exercise_slot=row)
        }
        assert texts == {1: "  5 x 5", 2: "5 x 5"}

    def test_no_plan_actions_created(self, coach):
        create_template(coach, title="P", blocks=program_blocks())
        assert PlanAction.objects.count() == 0

    def test_opens_in_designer_and_shows_in_library(self, client, coach):
        result = create_template(coach, title="Strength II", blocks=program_blocks())
        client.force_login(coach)
        assert client.get(result["designer_path"]).status_code == 200
        library = client.get(reverse("meso:template_library"))
        assert library.status_code == 200
        assert "Strength II" in library.content.decode()


class TestRowShapes:
    def _cells(self, result):
        row = ExerciseSlot.objects.get(
            session_slot__mesocycle__plan_id=result["template_id"]
        )
        return {
            (c.week.index, c.line): c
            for c in Prescription.objects.filter(exercise_slot=row)
        }

    def test_bare_string_is_shorthand_for_text(self, coach):
        a = create_template(
            coach, title="A", blocks=minimal_blocks(weeks=["5 x 5", "6 x 4"])
        )
        b = create_template(
            coach,
            title="B",
            blocks=minimal_blocks(weeks=[{"text": "5 x 5"}, {"text": "6 x 4"}]),
        )
        cells_a = self._cells(a)
        cells_b = self._cells_for_plan(b)
        assert {k: v.text for k, v in cells_a.items()} == {
            k: v.text for k, v in cells_b.items()
        }
        assert cells_a[(2, 0)].text == "6 x 4"

    def _cells_for_plan(self, result):
        return self._cells(result)

    def test_row_without_weeks_has_blank_cells_in_every_week(self, coach):
        blocks = minimal_blocks()
        del blocks[0]["days"][0]["exercises"][0]["weeks"]
        result = create_template(coach, title="A", blocks=blocks)
        cells = self._cells(result)
        assert sorted(cells) == [(1, 0), (2, 0)]
        assert all(c.text == "" and not c.skipped for c in cells.values())
        assert result["counts"]["cells_with_text"] == 0

    def test_empty_weeks_list_same_as_omitted(self, coach):
        result = create_template(coach, title="A", blocks=minimal_blocks(weeks=[]))
        assert sorted(self._cells(result)) == [(1, 0), (2, 0)]

    def test_skipped_flag(self, coach):
        blocks = minimal_blocks(weeks=["5 x 5", {"text": "", "skipped": True}])
        result = create_template(coach, title="A", blocks=blocks)
        cells = self._cells(result)
        assert cells[(1, 0)].skipped is False
        assert cells[(2, 0)].skipped is True
        assert cells[(2, 0)].text == ""

    def test_sub_lines_land_on_lines_1_plus_in_order(self, coach):
        blocks = minimal_blocks(
            weeks=[{"text": "5 x 5", "lines": ["RPE 8", "Pause 2s", "Belt"]}, "5 x 5"]
        )
        result = create_template(coach, title="A", blocks=blocks)
        cells = self._cells(result)
        assert [cells[(1, n)].text for n in range(4)] == [
            "5 x 5",
            "RPE 8",
            "Pause 2s",
            "Belt",
        ]
        assert (2, 1) not in cells


# ---------------------------------------------------------------------------
# Dry run
# ---------------------------------------------------------------------------


class TestDryRun:
    def test_writes_nothing_and_returns_summary(self, coach):
        before = meso_row_counts()
        result = create_template(
            coach, title="Strength II", blocks=program_blocks(), dry_run=True
        )
        assert meso_row_counts() == before
        assert result["dry_run"] is True
        assert "template_id" not in result
        assert "designer_path" not in result
        assert result["title"] == "Strength II"
        assert result["counts"]["exercises"] == 6
        assert "B) Barbell incline press" in result["summary_text"]

    def test_dry_run_still_validates(self, coach):
        with pytest.raises(ConnectorError) as exc:
            create_template(coach, title="", blocks=program_blocks(), dry_run=True)
        assert exc.value.code == "invalid_input"

    def test_dry_run_still_checks_duplicate_title(self, coach):
        create_template(coach, title="Taken", blocks=program_blocks())
        before = meso_row_counts()
        with pytest.raises(ConnectorError) as exc:
            create_template(coach, title="taken", blocks=program_blocks(), dry_run=True)
        assert exc.value.code == "title_exists"
        assert meso_row_counts() == before

    def test_dry_run_still_refuses_sandbox(self):
        with pytest.raises(ConnectorError) as exc:
            create_template(
                sandbox_user(), title="P", blocks=minimal_blocks(), dry_run=True
            )
        assert exc.value.code == "not_allowed"


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


class TestValidation:
    def test_location_format_matches_brief(self, coach):
        blocks = [
            {
                "week_count": 4,
                "days": [
                    {"day_number": 1, "exercises": []},
                    {"day_number": 2, "exercises": []},
                    {
                        "day_number": 3,
                        "exercises": [
                            {"name": "Bench", "weeks": ["5"] * 4},
                            {"name": "Pull up", "weeks": ["5"] * 5},
                        ],
                    },
                ],
            }
        ]
        errors = errors_of(coach, blocks=blocks)
        assert len(errors) == 1
        assert errors[0].startswith(
            'Block 1, Day 3, exercise 2 ("Pull up"): has 5 week cells but the '
            "block has 4 weeks"
        )

    def test_error_carries_message_and_errors_list(self, coach):
        with pytest.raises(ConnectorError) as exc:
            create_template(coach, title=" ", blocks=minimal_blocks())
        err = exc.value
        assert err.code == "invalid_input"
        assert isinstance(err.message, str)
        assert err.message
        assert isinstance(err.errors, list)
        assert err.errors
        assert isinstance(err.details, dict)
        assert err.message in str(err)

    def test_several_errors_reported_together(self, coach):
        blocks = [
            {
                "week_count": 2,
                "days": [
                    {
                        "day_number": 1,
                        "exercises": [
                            {"name": "", "weeks": ["a", "b"]},
                            {"name": "Squat", "weeks": ["a"]},
                            {"name": "Row", "tempo": "x" * 65},
                        ],
                    },
                    {"day_number": 1, "exercises": []},
                ],
            },
            {"week_count": 0, "days": []},
        ]
        with pytest.raises(ConnectorError) as exc:
            create_template(coach, title="", blocks=blocks, unit="stone")
        errors = exc.value.errors
        assert len(errors) >= 7
        text = joined(errors)
        for needle in (
            "title",
            "unit",
            "Block 1, Day 1, exercise 1",
            'exercise 2 ("Squat")',
            'exercise 3 ("Row")',
            "day_number",
            "Block 2",
        ):
            assert needle in text, needle

    @pytest.mark.parametrize("title", ["", "   ", None, 5, [], "x" * 256])
    def test_bad_title(self, coach, title):
        assert "title" in joined(errors_of(coach, title=title))

    def test_title_at_max_length_ok(self, coach):
        create_template(coach, title="x" * 255, blocks=minimal_blocks())

    @pytest.mark.parametrize("unit", ["stone", "", None, 3, "LB"])
    def test_bad_unit_names_allowed_values(self, coach, unit):
        text = joined(errors_of(coach, unit=unit))
        assert "unit" in text
        assert "kg" in text
        assert "lb" in text

    @pytest.mark.parametrize("goal", [5, ["x"], "x" * 256])
    def test_bad_goal(self, coach, goal):
        assert "goal" in joined(errors_of(coach, goal=goal))

    @pytest.mark.parametrize("blocks", [None, "blocks", 5, {}, [], [None], ["x"], [[]]])
    def test_bad_blocks(self, coach, blocks):
        assert "blocks" in joined(errors_of(coach, blocks=blocks)).lower()

    def test_too_many_blocks(self, coach):
        blocks = minimal_blocks() * (tools.MAX_BLOCKS + 1)
        assert "blocks" in joined(errors_of(coach, blocks=blocks)).lower()

    @pytest.mark.parametrize(
        "week_count",
        [None, "4", 4.5, True, 0, -1, tools.MAX_WEEKS_PER_BLOCK + 1],
    )
    def test_bad_week_count(self, coach, week_count):
        blocks = minimal_blocks(weeks=[])
        blocks[0]["week_count"] = week_count
        assert "week_count" in joined(errors_of(coach, blocks=blocks))

    def test_missing_week_count(self, coach):
        blocks = minimal_blocks()
        del blocks[0]["week_count"]
        assert "week_count" in joined(errors_of(coach, blocks=blocks))

    def test_max_week_count_ok(self, coach):
        blocks = minimal_blocks(weeks=[])
        blocks[0]["week_count"] = tools.MAX_WEEKS_PER_BLOCK
        result = create_template(coach, title="P", blocks=blocks)
        assert result["counts"]["weeks"] == tools.MAX_WEEKS_PER_BLOCK

    @pytest.mark.parametrize("days", [None, "x", {}, [], [None], ["x"]])
    def test_bad_days(self, coach, days):
        blocks = minimal_blocks()
        blocks[0]["days"] = days
        text = joined(errors_of(coach, blocks=blocks))
        assert "Block 1" in text
        assert "days" in text

    def test_too_many_days(self, coach):
        blocks = minimal_blocks()
        blocks[0]["days"] = [
            {"day_number": 1, "exercises": []}
            for _ in range(tools.MAX_DAYS_PER_BLOCK + 1)
        ]
        assert "days" in joined(errors_of(coach, blocks=blocks))

    @pytest.mark.parametrize(
        "day_number", [None, "1", 1.5, True, 0, -2, tools.MAX_DAY_NUMBER + 1]
    )
    def test_bad_day_number(self, coach, day_number):
        blocks = minimal_blocks()
        blocks[0]["days"][0]["day_number"] = day_number
        text = joined(errors_of(coach, blocks=blocks))
        assert "Block 1, day entry 1" in text
        assert "day_number" in text

    def test_day_number_range_edges_ok(self, coach):
        blocks = minimal_blocks()
        blocks[0]["days"] = [
            {"day_number": 1, "exercises": []},
            {"day_number": tools.MAX_DAY_NUMBER, "exercises": []},
        ]
        create_template(coach, title="P", blocks=blocks)

    def test_duplicate_day_number_within_block(self, coach):
        blocks = minimal_blocks()
        blocks[0]["days"].append({"day_number": 1, "exercises": []})
        text = joined(errors_of(coach, blocks=blocks))
        assert "day_number 1" in text
        assert "more than once" in text

    def test_same_day_number_in_different_blocks_ok(self, coach):
        create_template(coach, title="P", blocks=minimal_blocks() * 2)

    @pytest.mark.parametrize("exercises", [None, "x", {}, [None], ["x"], [[]]])
    def test_bad_exercises(self, coach, exercises):
        blocks = minimal_blocks()
        blocks[0]["days"][0]["exercises"] = exercises
        assert "exercise" in joined(errors_of(coach, blocks=blocks))

    def test_too_many_exercises(self, coach):
        blocks = minimal_blocks()
        blocks[0]["days"][0]["exercises"] = [
            {"name": f"E{i}"} for i in range(tools.MAX_EXERCISES_PER_DAY + 1)
        ]
        assert "exercises" in joined(errors_of(coach, blocks=blocks))

    @pytest.mark.parametrize("name", [None, "", "  ", 5, "x" * 256])
    def test_bad_exercise_name(self, coach, name):
        assert "name" in joined(errors_of(coach, blocks=minimal_blocks(name=name)))

    @pytest.mark.parametrize(
        ("field", "limit"), [("tempo", 64), ("rest", 64), ("note", 2000)]
    )
    def test_row_field_caps_reuse_designer_limits(self, coach, field, limit):
        assert limit == views.SLOT_PATCHABLE_FIELDS[field]
        errors_of(coach, blocks=minimal_blocks(**{field: "x" * (limit + 1)}))
        create_template(coach, title="P", blocks=minimal_blocks(**{field: "x" * limit}))

    @pytest.mark.parametrize("field", ["tempo", "rest", "note"])
    def test_row_field_must_be_string(self, coach, field):
        assert field in joined(errors_of(coach, blocks=minimal_blocks(**{field: 5})))

    @pytest.mark.parametrize(
        "weeks", ["5 x 5", 5, {}, [1, 2], [None, "a"], [["a"], "b"]]
    )
    def test_bad_weeks(self, coach, weeks):
        assert "week" in joined(errors_of(coach, blocks=minimal_blocks(weeks=weeks)))

    def test_week_cell_count_must_equal_week_count(self, coach):
        text = joined(errors_of(coach, blocks=minimal_blocks(weeks=["5"] * 3)))
        assert "has 3 week cells but the block has 2 weeks" in text

    def test_cell_text_cap(self, coach):
        limit = views.PATCHABLE_FIELDS["text"]
        errors_of(coach, blocks=minimal_blocks(weeks=["x" * (limit + 1), "a"]))
        create_template(
            coach, title="P", blocks=minimal_blocks(weeks=["x" * limit, "a"])
        )

    def test_cell_shapes(self, coach):
        text = joined(
            errors_of(
                coach,
                blocks=minimal_blocks(
                    weeks=[
                        {"text": 5},
                        {"text": "a", "skipped": "yes", "lines": "RPE 8"},
                    ]
                ),
            )
        )
        assert "week 1" in text.lower()
        assert "text" in text
        assert "skipped" in text
        assert "lines" in text

    def test_cell_without_text_key_is_error(self, coach):
        text = joined(errors_of(coach, blocks=minimal_blocks(weeks=[{}, "a"])))
        assert "text" in text

    def test_line_cap_reuses_designer_max(self, coach):
        n = views.MAX_CELL_LINE
        create_template(
            coach,
            title="P",
            blocks=minimal_blocks(weeks=[{"text": "a", "lines": ["x"] * n}, "b"]),
        )
        errors_of(
            coach,
            title="Q",
            blocks=minimal_blocks(weeks=[{"text": "a", "lines": ["x"] * (n + 1)}, "b"]),
        )

    def test_line_must_be_string_and_capped(self, coach):
        errors = errors_of(
            coach,
            blocks=minimal_blocks(weeks=[{"text": "a", "lines": [5, "x" * 2001]}, "b"]),
        )
        assert len(errors) == 2

    def test_total_cell_cap(self, coach):
        blocks = minimal_blocks(weeks=[])
        blocks[0]["week_count"] = tools.MAX_WEEKS_PER_BLOCK
        blocks[0]["days"] = [
            {
                "day_number": d,
                "exercises": [
                    {"name": f"E{i}"} for i in range(tools.MAX_EXERCISES_PER_DAY)
                ],
            }
            for d in range(1, tools.MAX_DAYS_PER_BLOCK + 1)
        ]
        assert (
            tools.MAX_WEEKS_PER_BLOCK
            * tools.MAX_DAYS_PER_BLOCK
            * tools.MAX_EXERCISES_PER_DAY
            > tools.MAX_TOTAL_CELLS
        )
        assert "cells" in joined(errors_of(coach, blocks=blocks))

    @pytest.mark.parametrize("level", ["block", "day", "exercise", "cell"])
    def test_unknown_keys_name_allowed_keys(self, coach, level):
        blocks = minimal_blocks()
        day = blocks[0]["days"][0]
        ex = day["exercises"][0]
        if level == "cell":
            ex["weeks"] = [{"text": "a", "bogus": "red"}, "b"]
        else:
            {"block": blocks[0], "day": day, "exercise": ex}[level]["bogus"] = 1
        text = joined(errors_of(coach, blocks=blocks))
        assert "bogus" in text
        assert "allowed keys" in text

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"blocks": None},
            {"blocks": [None]},
            {"blocks": [{"days": [None]}]},
            {
                "blocks": [
                    {"week_count": 2, "days": [{"day_number": 1, "exercises": [None]}]}
                ]
            },
            {
                "blocks": [
                    {
                        "week_count": 2,
                        "days": [
                            {
                                "day_number": 1,
                                "exercises": [{"name": ["x"], "weeks": [[[[]]]]}],
                            }
                        ],
                    }
                ]
            },
            {"blocks": [[[[[]]]]]},
            {"blocks": "garbage", "title": None, "unit": object(), "goal": {}},
            {"blocks": [{"week_count": 10**30, "days": [{"day_number": 10**30}]}]},
        ],
    )
    def test_garbage_never_raises_unexpected_exceptions(self, coach, kwargs):
        kwargs = {"title": "T", **kwargs}
        with pytest.raises(ConnectorError) as exc:
            create_template(coach, **kwargs)
        assert exc.value.code == "invalid_input"
        assert exc.value.errors

    def test_failed_validation_writes_nothing(self, coach):
        before = meso_row_counts()
        errors_of(coach, title="")
        assert meso_row_counts() == before

    def test_input_is_not_mutated(self, coach):
        blocks = program_blocks()
        snapshot = copy.deepcopy(blocks)
        create_template(coach, title="P", blocks=blocks)
        assert blocks == snapshot


# ---------------------------------------------------------------------------
# Who may call / duplicate title / atomicity
# ---------------------------------------------------------------------------


class TestPermissions:
    def test_sandbox_refused_everywhere(self):
        user = sandbox_user()
        for call in (
            lambda: create_template(user, title="P", blocks=minimal_blocks()),
            lambda: list_templates(user),
            lambda: get_template(user, 1),
        ):
            with pytest.raises(ConnectorError) as exc:
                call()
            assert exc.value.code == "not_allowed"
        assert not Plan.objects.exists()

    @pytest.mark.parametrize("who", [None, AnonymousUser()])
    def test_anonymous_refused(self, who):
        with pytest.raises(ConnectorError) as exc:
            list_templates(who)
        assert exc.value.code == "not_allowed"

    def test_no_billing_requirement(self, coach):
        # A brand-new coach with no profile, subscription or athletes may create.
        result = create_template(coach, title="P", blocks=minimal_blocks())
        assert result["template_id"]


class TestDuplicateTitle:
    @pytest.mark.parametrize(
        "variant", ["Strength II", "strength ii", "  STRENGTH II  "]
    )
    def test_case_and_whitespace_variants(self, coach, variant):
        first = create_template(coach, title="Strength II", blocks=program_blocks())
        before = meso_row_counts()
        with pytest.raises(ConnectorError) as exc:
            create_template(coach, title=variant, blocks=minimal_blocks())
        assert exc.value.code == "title_exists"
        assert exc.value.details == {"template_id": first["template_id"]}
        assert exc.value.message
        assert meso_row_counts() == before

    def test_existing_template_untouched(self, coach):
        first = create_template(coach, title="Strength II", blocks=program_blocks())
        snapshot = get_template(coach, first["template_id"])
        with pytest.raises(ConnectorError):
            create_template(coach, title="strength ii", blocks=minimal_blocks())
        assert get_template(coach, first["template_id"]) == snapshot

    def test_other_coachs_title_does_not_collide(self, coach):
        create_template(UserFactory(), title="Shared", blocks=minimal_blocks())
        assert create_template(coach, title="Shared", blocks=minimal_blocks())

    def test_non_template_plan_with_same_title_does_not_collide(self, coach):
        Plan.objects.create(owner=coach, title="Same", is_template=False)
        assert create_template(coach, title="Same", blocks=minimal_blocks())


class TestAtomicity:
    def test_failure_on_second_block_leaves_no_plan(self, coach):
        calls = []

        def flaky(mesocycle, spec):
            calls.append(mesocycle)
            if len(calls) == 2:
                raise RuntimeError("boom")
            return build_block(mesocycle, spec)

        before = meso_row_counts()
        with mock.patch.object(tools, "build_block", side_effect=flaky):
            with pytest.raises(RuntimeError):
                create_template(coach, title="P", blocks=minimal_blocks() * 2)
        assert len(calls) == 2
        assert not Plan.objects.exists()
        assert meso_row_counts() == before


# ---------------------------------------------------------------------------
# get_template / round trip
# ---------------------------------------------------------------------------


class TestGetTemplate:
    def test_shape(self, coach):
        created = create_template(
            coach, title="Strength II", blocks=program_blocks(), goal="Get strong"
        )
        got = get_template(coach, created["template_id"])
        assert got["template_id"] == created["template_id"]
        assert got["designer_path"] == created["designer_path"]
        assert got["title"] == "Strength II"
        assert got["unit"] == "lb"
        assert got["goal"] == "Get strong"
        block = got["blocks"][0]
        assert block["name"] == "Strength II"
        assert block["week_count"] == 4
        assert [d["day_number"] for d in block["days"]] == [1, 2, 7]
        press = block["days"][0]["exercises"][1]
        assert press["name"] == "B) Barbell incline press"
        assert (press["tempo"], press["rest"], press["note"]) == (
            "201",
            "3m",
            "Aim for max weight",
        )
        assert press["weeks"][0] == {"text": "4 x 2", "lines": ["RPE 8"]}
        assert press["weeks"][3] == {"text": "10 x 2", "lines": ["RPE 10"]}

    def test_round_trip_produces_identical_program(self, coach):
        a = create_template(coach, title="A", blocks=program_blocks())
        got_a = get_template(coach, a["template_id"])
        b = create_template(coach, title="B", blocks=got_a["blocks"])
        got_b = get_template(coach, b["template_id"])
        assert got_b["blocks"] == got_a["blocks"]
        assert b["counts"] == a["counts"]

    def test_round_trip_keeps_skipped_and_blank_rows(self, coach):
        blocks = minimal_blocks(
            weeks=[{"text": "a", "lines": ["RPE 7"]}, {"text": "", "skipped": True}]
        )
        blocks[0]["days"][0]["exercises"].append({"name": "Off"})
        a = create_template(coach, title="A", blocks=blocks)
        got = get_template(coach, a["template_id"])
        b = create_template(coach, title="B", blocks=got["blocks"])
        assert get_template(coach, b["template_id"])["blocks"] == got["blocks"]

    def test_omitted_values_read_back_explicit_and_recreate_identically(self, coach):
        blocks = [
            {
                "week_count": 3,
                "days": [
                    {
                        "day_number": 1,
                        "exercises": [
                            {"name": "Off or walk"},
                            {"name": "Squat", "weeks": ["5 x 5", "", "3 x 3"]},
                        ],
                    }
                ],
            }
        ]
        a = create_template(coach, title="A", blocks=blocks)
        got = get_template(coach, a["template_id"])
        off, squat = got["blocks"][0]["days"][0]["exercises"]
        assert off["weeks"] == [{"text": ""}] * 3
        assert (off["tempo"], off["rest"], off["note"]) == ("", "", "")
        assert squat["weeks"][1] == {"text": ""}
        b = create_template(coach, title="B", blocks=got["blocks"])
        again = get_template(coach, b["template_id"])
        assert again["blocks"] == got["blocks"]
        assert again["goal"] == got["goal"]

    def test_reads_only_live_structure(self, coach):
        created = create_template(coach, title="P", blocks=program_blocks())
        meso = Mesocycle.objects.get(plan_id=created["template_id"])
        meso.weeks.get(index=4).soft_delete()
        SessionSlot.objects.get(mesocycle=meso, day_number=7).soft_delete()
        ExerciseSlot.objects.get(name="D2) Bear to oblique sit").soft_delete()
        block = get_template(coach, created["template_id"])["blocks"][0]
        assert block["week_count"] == 3
        assert [d["day_number"] for d in block["days"]] == [1, 2]
        names = [e["name"] for e in block["days"][0]["exercises"]]
        assert "D2) Bear to oblique sit" not in names
        assert all(len(e["weeks"]) == 3 for d in block["days"] for e in d["exercises"])
        # ...and the live view re-creates cleanly.
        create_template(coach, title="Copy", blocks=[block])

    def test_not_found_is_identical_for_missing_non_template_and_foreign(self, coach):
        other = UserFactory()
        foreign = create_template(other, title="Theirs", blocks=minimal_blocks())
        live_plan = Plan.objects.create(owner=coach, title="Live", is_template=False)
        seen = []
        for tid in (999999, live_plan.pk, foreign["template_id"], "abc", None):
            with pytest.raises(ConnectorError) as exc:
                get_template(coach, tid)
            seen.append(
                repr(
                    (
                        exc.value.code,
                        exc.value.message,
                        exc.value.errors,
                        exc.value.details,
                    )
                )
            )
        assert "not_found" in seen[0]
        assert len(set(seen)) == 1


# ---------------------------------------------------------------------------
# list_templates
# ---------------------------------------------------------------------------


class TestListTemplates:
    def test_shape_and_newest_first(self, coach):
        a = create_template(coach, title="Older", blocks=program_blocks())
        b = create_template(coach, title="Newer", blocks=minimal_blocks() * 2)
        # Pin the order independent of clock resolution.
        Plan.objects.filter(pk=a["template_id"]).update(
            modified=timezone.now() - timedelta(days=1)
        )
        rows = list_templates(coach)
        assert [r["title"] for r in rows] == ["Newer", "Older"]
        newer = rows[0]
        assert newer["template_id"] == b["template_id"]
        assert newer["unit"] == "lb"
        assert newer["block_week_counts"] == [2, 2]
        assert newer["designer_path"] == b["designer_path"]
        assert (
            newer["modified"]
            == Plan.objects.get(pk=b["template_id"]).modified.isoformat()
        )
        assert rows[1]["block_week_counts"] == [4]

    def test_isolated_per_coach_and_templates_only(self, coach):
        other = UserFactory()
        create_template(other, title="Theirs", blocks=minimal_blocks())
        Plan.objects.create(owner=coach, title="Live plan", is_template=False)
        mine = create_template(coach, title="Mine", blocks=minimal_blocks())
        assert [r["template_id"] for r in list_templates(coach)] == [
            mine["template_id"]
        ]
        assert list_templates(UserFactory()) == []

    def test_week_counts_ignore_soft_deleted_weeks(self, coach):
        created = create_template(coach, title="P", blocks=minimal_blocks())
        Week.objects.get(
            mesocycle__plan_id=created["template_id"], index=2
        ).soft_delete()
        assert list_templates(coach)[0]["block_week_counts"] == [1]

    def test_query_count_does_not_grow_with_templates(self, coach):
        create_template(coach, title="T0", blocks=minimal_blocks() * 2)
        with CaptureQueriesContext(connection) as small:
            list_templates(coach)
        for i in range(1, 6):
            create_template(coach, title=f"T{i}", blocks=minimal_blocks() * 3)
        with CaptureQueriesContext(connection) as large:
            rows = list_templates(coach)
        assert len(rows) == 6
        assert len(large) == len(small)
        assert len(large) <= 4


# ---------------------------------------------------------------------------
# Review round 1
# ---------------------------------------------------------------------------

BAD_CHARS = {"nul": "a\x00b", "c0": "a\x07b", "surrogate": "a\ud800b"}
OK_CONTROLS = "a\tb\nc\rd"


def _with_field(field, value):
    """``(kwargs, expected location prefix)`` putting ``value`` into ``field``."""
    if field in ("title", "goal"):
        return {field: value}, field
    blocks = minimal_blocks()
    block = blocks[0]
    day = block["days"][0]
    ex = day["exercises"][0]
    if field == "block name":
        block["name"] = value
        return {"blocks": blocks}, "Block 1: name"
    if field == "day name":
        day["name"] = value
        return {"blocks": blocks}, "Block 1, Day 1: name"
    if field == "exercise name":
        ex["name"] = value
        return {"blocks": blocks}, "Block 1, Day 1, exercise 1: name"
    if field in ("tempo", "rest", "note"):
        ex[field] = value
        return {"blocks": blocks}, f'Block 1, Day 1, exercise 1 ("Squat"): {field}'
    if field == "cell text":
        ex["weeks"] = [value, "b"]
        return {"blocks": blocks}, 'Block 1, Day 1, exercise 1 ("Squat"), week 1: text'
    if field == "sub-line":
        ex["weeks"] = [{"text": "a", "lines": ["ok", value]}, "b"]
        return {"blocks": blocks}, (
            'Block 1, Day 1, exercise 1 ("Squat"), week 1: lines[2]'
        )
    raise AssertionError(field)


FIELDS = [
    "title",
    "goal",
    "block name",
    "day name",
    "exercise name",
    "tempo",
    "rest",
    "note",
    "cell text",
    "sub-line",
]


class TestUnstorableCharacters:
    @pytest.mark.parametrize("dry_run", [False, True])
    @pytest.mark.parametrize("kind", sorted(BAD_CHARS))
    @pytest.mark.parametrize("field", FIELDS)
    def test_rejected_with_located_error(self, coach, field, kind, dry_run):
        kwargs, location = _with_field(field, BAD_CHARS[kind])
        errors = errors_of(coach, dry_run=dry_run, **kwargs)
        assert len(errors) == 1
        assert errors[0].startswith(location)
        assert "contains a character that cannot be stored" in errors[0]
        assert "control character or invalid Unicode" in errors[0]
        errors[0].encode("utf-8")  # the error text itself is always encodable

    @pytest.mark.parametrize("field", FIELDS)
    def test_tab_newline_cr_allowed(self, coach, field):
        kwargs, _ = _with_field(field, OK_CONTROLS)
        kwargs.setdefault("title", "T")
        kwargs.setdefault("blocks", minimal_blocks())
        assert create_template(coach, dry_run=True, **kwargs)["counts"]

    def test_full_error_message_example(self, coach):
        blocks = [
            {
                "week_count": 1,
                "days": [
                    {"day_number": 1, "exercises": []},
                    {
                        "day_number": 2,
                        "exercises": [
                            {"name": "a"},
                            {"name": "b"},
                            {"name": "Pull up", "note": "x\x00"},
                        ],
                    },
                ],
            }
        ]
        assert errors_of(coach, blocks=blocks) == [
            'Block 1, Day 2, exercise 3 ("Pull up"): note contains a character '
            "that cannot be stored (control character or invalid Unicode)."
        ]


class TestBoundedWork:
    def test_huge_blocks_list_is_not_iterated(self, coach):
        import time

        start = time.monotonic()
        errors = errors_of(coach, blocks=[None] * 100_000)
        assert time.monotonic() - start < 1
        assert len(errors) == 1
        assert "100000" in errors[0]

    def test_over_cap_lists_are_not_iterated(self, coach):
        # Entries that would each produce an error if looked at: only the
        # single over-cap error appears.
        over = [None] * 200
        blocks = minimal_blocks()
        blocks[0]["days"] = over
        assert len(errors_of(coach, blocks=blocks)) == 1
        blocks = minimal_blocks()
        blocks[0]["days"][0]["exercises"] = over
        assert len(errors_of(coach, blocks=blocks)) == 1
        blocks = minimal_blocks(weeks=over)
        assert len(errors_of(coach, blocks=blocks)) == 1
        blocks = minimal_blocks(weeks=[{"text": "a", "lines": [5] * 200}, "b"])
        assert len(errors_of(coach, blocks=blocks)) == 1

    def test_unknown_keys_reported_at_most_five_then_count(self, coach):
        blocks = minimal_blocks()
        blocks[0].update({f"key{i:04d}": 1 for i in range(1000)})
        errors = errors_of(coach, blocks=blocks)
        assert len(errors) <= 7
        text = joined(errors)
        assert "key0000" in text
        assert "key0004" in text
        assert "key0005" not in text
        assert "995 more" in text

    def test_errors_list_capped_at_50_with_true_total_in_message(self, coach):
        blocks = minimal_blocks(weeks=[])
        blocks[0]["days"][0]["exercises"] = [
            {"name": "", "tempo": "x" * 65} for _ in range(30)
        ]
        with pytest.raises(ConnectorError) as exc:
            create_template(coach, title="", blocks=blocks, unit="stone")
        errors = exc.value.errors
        assert len(errors) == 51
        assert errors[-1] == "... and 12 more problems"
        assert "62" in exc.value.message


class TestDuplicateTitleComparison:
    @pytest.mark.parametrize(
        ("existing", "new"),
        [
            ("\tStrength ", "strength"),
            (" Strength ", "STRENGTH"),
            ("É", "é"),
            ("STRASSE", "straße"),
        ],
    )
    def test_python_casefold_strip_comparison(self, coach, existing, new):
        plan = Plan.objects.create(owner=coach, title=existing, is_template=True)
        with pytest.raises(ConnectorError) as exc:
            create_template(coach, title=new, blocks=minimal_blocks())
        assert exc.value.code == "title_exists"
        assert exc.value.details == {"template_id": plan.pk}

    def test_lowest_pk_reported_when_several_match(self, coach):
        first = Plan.objects.create(owner=coach, title="Dup", is_template=True)
        Plan.objects.create(owner=coach, title="dup ", is_template=True)
        with pytest.raises(ConnectorError) as exc:
            create_template(coach, title="DUP", blocks=minimal_blocks())
        assert exc.value.details == {"template_id": first.pk}


class TestDayNumberCaps:
    def test_constants_split(self):
        assert tools.MAX_DAYS_PER_BLOCK == 14
        assert tools.MAX_DAY_NUMBER == 99

    def test_day_numbers_above_14_allowed(self, coach):
        blocks = minimal_blocks()
        blocks[0]["days"] = [
            {"day_number": 15, "exercises": []},
            {"day_number": 99, "exercises": []},
        ]
        result = create_template(coach, title="P", blocks=blocks)
        got = get_template(coach, result["template_id"])
        assert [d["day_number"] for d in got["blocks"][0]["days"]] == [15, 99]

    def test_day_number_over_99_rejected_with_range_in_message(self, coach):
        blocks = minimal_blocks()
        blocks[0]["days"][0]["day_number"] = 100
        assert "1 to 99" in joined(errors_of(coach, blocks=blocks))

    def test_days_per_block_message(self, coach):
        blocks = minimal_blocks()
        blocks[0]["days"] = [{"day_number": n, "exercises": []} for n in range(1, 16)]
        errors = errors_of(coach, blocks=blocks)
        assert len(errors) == 1
        assert "15 days" in errors[0]
        assert "at most 14" in errors[0]


class TestGetTemplateTruthfulWeekCount:
    def _two_blocks(self, coach):
        return create_template(coach, title="P", blocks=minimal_blocks() * 2)

    def test_block_with_no_live_weeks_reports_zero(self, coach):
        created = self._two_blocks(coach)
        first = Mesocycle.objects.filter(plan_id=created["template_id"]).get(order=0)
        for week in first.weeks.all():
            week.soft_delete()
        got = get_template(coach, created["template_id"])
        assert [b["week_count"] for b in got["blocks"]] == [0, 2]
        assert all(
            ex["weeks"] == [] for d in got["blocks"][0]["days"] for ex in d["exercises"]
        )
        with pytest.raises(ConnectorError) as exc:
            create_template(coach, title="Copy", blocks=got["blocks"])
        assert exc.value.code == "invalid_input"
        assert any(
            e.startswith("Block 1") and "week_count" in e for e in exc.value.errors
        )
        assert not any(e.startswith("Block 2") for e in exc.value.errors)

    def test_block_with_all_days_deleted(self, coach):
        created = self._two_blocks(coach)
        first = Mesocycle.objects.filter(plan_id=created["template_id"]).get(order=0)
        for slot in first.session_slots.all():
            slot.soft_delete()
        got = get_template(coach, created["template_id"])
        assert got["blocks"][0]["days"] == []
        with pytest.raises(ConnectorError) as exc:
            create_template(coach, title="Copy", blocks=got["blocks"])
        assert exc.value.code == "invalid_input"
        assert any(
            e.startswith("Block 1") and "at least one day" in e
            for e in exc.value.errors
        )


# ---------------------------------------------------------------------------
# Review round 2
# ---------------------------------------------------------------------------


class _CountingDict(dict):
    yielded = 0

    def __iter__(self):
        for key in super().__iter__():
            type(self).yielded += 1
            yield key


class TestUnknownKeysEarlyExit:
    def test_does_not_iterate_whole_dict_and_counts_arithmetically(self):
        from store_project.meso.connector import validation

        obj = _CountingDict({"name": "x", "days": [], "week_count": 1})
        obj.update({f"junk{i}": 1 for i in range(200_000)})
        _CountingDict.yielded = 0
        errors = validation.ErrorSink()
        validation._unknown_keys(obj, validation.BLOCK_KEYS, "Block 1", errors)
        assert _CountingDict.yielded <= 20
        assert len(errors.items) == 6
        assert errors.items[-1] == "Block 1: and 199995 more unknown keys"
        assert "junk0" in errors.items[0]


class TestRoundTripContract:
    def _created(self, coach, **exercise):
        return create_template(coach, title="Src", blocks=minimal_blocks(**exercise))

    def test_designer_blank_name_row_rejected_with_location(self, coach):
        created = self._created(coach)
        ExerciseSlot.objects.filter(
            session_slot__mesocycle__plan_id=created["template_id"]
        ).update(name="")
        got = get_template(coach, created["template_id"])
        with pytest.raises(ConnectorError) as exc:
            create_template(coach, title="Copy", blocks=got["blocks"])
        assert exc.value.code == "invalid_input"
        assert any(
            e.startswith("Block 1, Day 1, exercise 1: name must not be blank")
            for e in exc.value.errors
        )

    def test_fifteen_live_days_rejected(self, coach):
        created = self._created(coach)
        meso = Mesocycle.objects.get(plan_id=created["template_id"])
        for n in range(2, 16):
            SessionSlot.objects.create(
                mesocycle=meso, day_number=n, name=f"Day {n}", order=n - 1
            )
        got = get_template(coach, created["template_id"])
        assert len(got["blocks"][0]["days"]) == 15
        with pytest.raises(ConnectorError) as exc:
            create_template(coach, title="Copy", blocks=got["blocks"])
        assert exc.value.code == "invalid_input"
        assert any("Block 1" in e and "15 days" in e for e in exc.value.errors)

    def test_trailing_whitespace_trimmed_on_recreation(self, coach):
        created = self._created(coach, note="Keep tight")
        plan_id = created["template_id"]
        Prescription.objects.filter(
            exercise_slot__session_slot__mesocycle__plan_id=plan_id, line=0
        ).update(text="5 x 5  ")
        ExerciseSlot.objects.filter(session_slot__mesocycle__plan_id=plan_id).update(
            note="Keep tight \n"
        )
        got = get_template(coach, plan_id)
        first = got["blocks"][0]["days"][0]["exercises"][0]
        assert first["weeks"][0]["text"] == "5 x 5  "
        again = create_template(coach, title="Copy", blocks=got["blocks"])
        copy_row = ExerciseSlot.objects.get(
            session_slot__mesocycle__plan_id=again["template_id"]
        )
        assert copy_row.note == "Keep tight"
        assert set(
            Prescription.objects.filter(exercise_slot=copy_row).values_list(
                "text", flat=True
            )
        ) == {"5 x 5"}

    def test_sparse_sub_lines_filled_with_blanks_on_recreation(self, coach):
        created = self._created(coach)
        row = ExerciseSlot.objects.get(
            session_slot__mesocycle__plan_id=created["template_id"]
        )
        week = row.session_slot.mesocycle.weeks.get(index=1)
        Prescription.objects.create(exercise_slot=row, week=week, line=3, text="Belt")
        got = get_template(coach, created["template_id"])
        first = got["blocks"][0]["days"][0]["exercises"][0]
        assert first["weeks"][0]["lines"] == ["", "", "Belt"]
        again = create_template(coach, title="Copy", blocks=got["blocks"])
        copy_row = ExerciseSlot.objects.get(
            session_slot__mesocycle__plan_id=again["template_id"]
        )
        texts = dict(
            Prescription.objects.filter(exercise_slot=copy_row, week__index=1)
            .order_by("line")
            .values_list("line", "text")
        )
        assert texts == {0: "5 x 5", 1: "", 2: "", 3: "Belt"}


# ---------------------------------------------------------------------------
# Final review round
# ---------------------------------------------------------------------------


class TestBoundedMessages:
    @pytest.mark.parametrize(
        "unit",
        [[None] * 1_000_000, "x" * 1_000_000, {"k": [1] * 1000}, 10**5000],
        ids=["list", "string", "dict", "bigint"],
    )
    def test_unit_message_is_short_and_fast(self, coach, unit):
        import time

        start = time.monotonic()
        errors = errors_of(coach, unit=unit)
        assert time.monotonic() - start < 1
        assert len(errors) == 1
        assert len(errors[0]) < 200

    def test_list_unit_reports_type_only(self, coach):
        assert errors_of(coach, unit=["kg"]) == [
            "unit must be one of 'kg', 'lb', got a list."
        ]

    def test_huge_unknown_key_and_numbers_are_bounded(self, coach):
        blocks = minimal_blocks()
        blocks[0]["x" * 1_000_000] = 1
        blocks[0]["week_count"] = 10**5000
        blocks[0]["days"][0]["day_number"] = 10**5000
        errors = errors_of(coach, blocks=blocks)
        assert all(len(e) < 300 for e in errors)


class TestCatalogAndWhitespaceDifferences:
    def test_designer_row_surrounding_whitespace_recreated_trimmed(self, coach):
        created = create_template(coach, title="Src", blocks=minimal_blocks())
        ExerciseSlot.objects.filter(
            session_slot__mesocycle__plan_id=created["template_id"]
        ).update(name=" Squat ", tempo=" 301 ", rest=" 90s ")
        got = get_template(coach, created["template_id"])
        row = got["blocks"][0]["days"][0]["exercises"][0]
        assert (row["name"], row["tempo"], row["rest"]) == (" Squat ", " 301 ", " 90s ")
        again = create_template(coach, title="Copy", blocks=got["blocks"])
        copy_row = ExerciseSlot.objects.get(
            session_slot__mesocycle__plan_id=again["template_id"]
        )
        assert (copy_row.name, copy_row.tempo, copy_row.rest) == ("Squat", "301", "90s")

    def test_catalog_link_exported_by_name_and_not_recreated(self, coach):
        from store_project.exercises.factories import ExerciseFactory

        created = create_template(coach, title="Src", blocks=minimal_blocks())
        catalog = ExerciseFactory(name="Back squat")
        ExerciseSlot.objects.filter(
            session_slot__mesocycle__plan_id=created["template_id"]
        ).update(exercise=catalog)
        got = get_template(coach, created["template_id"])
        row = got["blocks"][0]["days"][0]["exercises"][0]
        assert row["name"] == "Squat"
        assert "exercise" not in row
        assert "exercise_id" not in row
        again = create_template(coach, title="Copy", blocks=got["blocks"])
        copy_row = ExerciseSlot.objects.get(
            session_slot__mesocycle__plan_id=again["template_id"]
        )
        assert copy_row.name == "Squat"
        assert copy_row.exercise_id is None
