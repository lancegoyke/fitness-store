"""The connector's tool layer (issue #754, Phase 1): plain functions, no transport.

``create_template`` / ``list_templates`` / ``get_template`` take a coach
``User`` and JSON-like data and return JSON-like dicts. Failures are
``ConnectorError``s carrying a stable ``code``, a one-sentence ``message``, every
individual problem in ``errors`` and machine-readable ``details``.

Who may call: any authenticated, active, non-sandbox user — the UI's own rule
(``views.template_create`` / ``TemplateLibraryView`` are just ``login_required``;
the public demo sandbox is a throwaway account that must not persist real
programs). There is deliberately no billing/subscription requirement, as in the
UI.

Round-trip contract for ``get_template`` -> ``create_template``:

- A template created by ``create_template`` round-trips exactly:
  ``create_template(title=<new>, blocks=get_template(id)["blocks"])`` produces
  an identical program.
- For a template edited in the designer, ``get_template`` is a truthful read of
  the live structure. Passing it back either reproduces it or raises
  ``invalid_input`` with located errors when the designer state is outside what
  ``create_template`` accepts (a block with no live weeks or no live days, more
  than ``MAX_DAYS_PER_BLOCK`` days, a row whose name was cleared). It never
  invents structure silently.
- Known differences on re-creation (all normalisations, none silent invention):
  (a) surrounding whitespace is trimmed from titles, names, tempo and rest, and
  trailing whitespace from cell text, sub-lines and notes; (b) gaps in a cell's
  sub-line numbering are filled with blank lines; (c) a row's link to a catalog
  exercise (``ExerciseSlot.exercise``) is not carried: the connector reads and
  writes exercise names only, so a re-created row has the same name but no
  catalog link.
"""

from django.db import transaction
from django.db.models import Count
from django.db.models import Prefetch
from django.db.models import Q
from django.urls import reverse

from store_project.meso import sandbox
from store_project.meso.management.commands.seed_meso_demo import build_block
from store_project.meso.models import ExerciseSlot
from store_project.meso.models import Mesocycle
from store_project.meso.models import Plan
from store_project.meso.models import Prescription
from store_project.meso.models import SessionSlot
from store_project.meso.models import Week
from store_project.users.models import User

from .validation import MAX_BLOCKS  # noqa: F401  (re-exported for callers/tests)
from .validation import MAX_DAY_NUMBER  # noqa: F401
from .validation import MAX_DAYS_PER_BLOCK  # noqa: F401
from .validation import MAX_EXERCISES_PER_DAY  # noqa: F401
from .validation import MAX_TOTAL_CELLS  # noqa: F401
from .validation import MAX_WEEKS_PER_BLOCK  # noqa: F401
from .validation import ErrorSink
from .validation import as_int
from .validation import clean_title
from .validation import clean_unit
from .validation import normalize_blocks


class ConnectorError(Exception):
    """A tool call failed in a way the caller (a model) can act on."""

    def __init__(self, code, message, errors=None, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.errors = list(errors if errors is not None else [message])
        self.details = dict(details or {})

    def __str__(self):
        return f"{self.code}: {self.message}"


def _not_found():
    return ConnectorError("not_found", "Template not found.")


def _check_caller(coach):
    if (
        coach is None
        or not getattr(coach, "is_authenticated", False)
        or not getattr(coach, "is_active", False)
    ):
        raise ConnectorError(
            "not_allowed", "You must be signed in as a coach to use templates."
        )
    if sandbox.is_sandbox(coach):
        raise ConnectorError(
            "not_allowed",
            "Demo sandbox accounts cannot create or read templates through the "
            "connector. Sign up for a real Meso account first.",
        )


def _designer_path(plan_id):
    return reverse("meso:designer_plan", kwargs={"plan_id": plan_id})


def _templates_for(coach):
    return Plan.objects.filter(is_template=True, owner=coach)


def _title_key(title):
    return title.strip().casefold()


def _existing_with_title(coach, title):
    """``(pk, title)`` of the lowest-pk template of ``coach`` titled like ``title``.

    Compared in Python (``strip().casefold()`` on both sides), not SQL: database
    ``LOWER``/``TRIM`` disagree with Python for tabs, non-breaking spaces and
    non-ASCII under some PostgreSQL locales.
    """
    key = _title_key(title)
    for pk, existing in _templates_for(coach).order_by("pk").values_list("pk", "title"):
        if _title_key(existing) == key:
            return pk, existing
    return None


def _raise_title_exists(existing):
    raise ConnectorError(
        "title_exists",
        f'You already have a template titled "{existing[1]}"; choose a '
        "different title (existing templates are never replaced).",
        details={"template_id": existing[0]},
    )


# -- create ---------------------------------------------------------------


SUMMARY_MAX_LINES = 400
SUMMARY_MAX_CHARS = 30_000
SUMMARY_CELL_CHARS = 40
SUMMARY_NAME_CHARS = 80
SUMMARY_NOTE_CHARS = 80
SUMMARY_GOAL_CHARS = 200
SUMMARY_MAX_WEEKS_SHOWN = 8


def _clip(text, limit):
    return text[:limit] + "\u2026" if len(text) > limit else text


def _ws(text):
    """Every run of whitespace (newlines, tabs, ...) collapsed to one space."""
    return " ".join(text.split())


def _one_line(text, limit):
    """Newlines collapsed to " / " (blank lines dropped), then clipped."""
    parts = [_ws(part) for part in text.splitlines()]
    return _clip(" / ".join(part for part in parts if part), limit)


def _plural(n, word):
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _cell_text(cell):
    """A cell as one line: text and sub-lines joined by " / ", whitespace collapsed."""
    parts = " / ".join(p for p in (cell["text"], *cell["lines"]) if p.strip())
    return " ".join(parts.split())


def _cell_preview(cell):
    """The summary form of one week: its text, ``\u2013`` if blank, ``(skipped)``."""
    text = _clip(_cell_text(cell), SUMMARY_CELL_CHARS)
    if cell["skipped"]:
        return f"{text} (skipped)" if text else "(skipped)"
    return text or "\u2013"


def _weeks_preview(cells):
    """Every week of a row, ``" | "``-separated; "" when there is nothing to show."""
    if all(not _cell_text(c) and not c["skipped"] for c in cells):
        return ""
    # Identity is the stored cell (text, sub-lines in order, skipped flag), never
    # the flattened display string.
    keys = {(c["text"], tuple(c["lines"]), c["skipped"]) for c in cells}
    if len(keys) == 1 and len(cells) > 1:
        return f"{_cell_preview(cells[0])} (all {len(cells)} weeks)"
    shown = " | ".join(
        f"W{n} {_cell_preview(c)}"
        for n, c in enumerate(cells[:SUMMARY_MAX_WEEKS_SHOWN], start=1)
    )
    hidden = len(cells) - SUMMARY_MAX_WEEKS_SHOWN
    if hidden > 0:
        shown += f" | \u2026 +{hidden} more weeks"
    return shown


def _row_lines(row):
    extras = []
    if row["tempo"]:
        extras.append(f"tempo {_clip(_ws(row['tempo']), SUMMARY_CELL_CHARS)}")
    if row["rest"]:
        extras.append(f"rest {_clip(_ws(row['rest']), SUMMARY_CELL_CHARS)}")
    line = f"    - {_clip(_ws(row['name']), SUMMARY_NAME_CHARS)}"
    if extras:
        line += f" [{', '.join(extras)}]"
    preview = _weeks_preview(row["weeks"])
    if preview:
        line += f": {preview}"
    lines = [line]
    note = _one_line(row["note"], SUMMARY_NOTE_CHARS)
    if note:
        lines.append(f"      note: {note}")
    return lines


def _totals_line(blocks, counts):
    weeks = [block["week_count"] for block in blocks]
    if len(blocks) == 1:
        week_part = _plural(weeks[0], "week")
    elif len(set(weeks)) == 1:
        week_part = f"{_plural(weeks[0], 'week')} per block"
    else:
        week_part = f"weeks per block: {', '.join(str(w) for w in weeks)}"
    return ", ".join(
        [
            _plural(counts["blocks"], "block"),
            _plural(counts["days"], "day"),
            _plural(counts["exercises"], "exercise"),
            week_part,
            f"{_plural(counts['cells_with_text'], 'cell')} with text",
        ]
    )


def _summary(title, unit, blocks, goal=""):
    """A bounded outline for a coach to confirm: totals, then every row.

    At most ``SUMMARY_MAX_LINES`` lines and ``SUMMARY_MAX_CHARS`` characters; the
    title, goal and totals lines always appear, rows are cut from the end.
    """
    head = [f"{_ws(title)} ({unit})"]
    if goal:
        head.append(f"Goal: {_one_line(goal, SUMMARY_GOAL_CHARS)}")
    head.append(_totals_line(blocks, _counts(blocks)))
    # Each entry is (lines, is_row); block and day headers are entries too.
    entries = []
    for number, block in enumerate(blocks, start=1):
        name = _ws(block["name"])
        header = f"Block {number}: {name} ({block['week_count']} weeks)"
        entries.append(([header], False))
        for day in block["days"]:
            label = f"Day {day['day_number']}"
            day_name = _ws(day["name"])
            if day_name and day_name != label:
                label += f" - {day_name}"
            entries.append(([f"  {label}"], False))
            if not day["exercises"]:
                entries.append((["    (no exercises)"], False))
            entries.extend((_row_lines(row), True) for row in day["exercises"])

    def size(lines):
        return sum(len(line) + 1 for line in lines)

    everything = [*head, *(line for lines, _ in entries for line in lines)]
    if len(everything) <= SUMMARY_MAX_LINES and size(everything) <= SUMMARY_MAX_CHARS:
        return "\n".join(everything)

    ending_room = len("\u2026 and 99999 more rows") + 1
    lines = list(head)
    used = size(lines) + ending_room
    kept = 0
    for entry_lines, _is_row in entries:
        if (
            len(lines) + len(entry_lines) > SUMMARY_MAX_LINES - 1
            or used + size(entry_lines) > SUMMARY_MAX_CHARS
        ):
            break
        lines.extend(entry_lines)
        used += size(entry_lines)
        kept += 1
    while kept and not entries[kept - 1][1]:  # no dangling block/day header
        kept -= 1
        del lines[-len(entries[kept][0]) :]
    omitted = sum(1 for _lines, is_row in entries[kept:] if is_row)
    lines.append(f"\u2026 and {omitted} more rows")
    return "\n".join(lines)


def _counts(blocks):
    rows = [
        row for block in blocks for day in block["days"] for row in day["exercises"]
    ]
    return {
        "blocks": len(blocks),
        "weeks": sum(block["week_count"] for block in blocks),
        "days": sum(len(block["days"]) for block in blocks),
        "exercises": len(rows),
        "cells_with_text": sum(
            1
            for row in rows
            for cell in row["weeks"]
            if cell["text"].strip() or any(line.strip() for line in cell["lines"])
        ),
    }


def _block_spec(block):
    """The normalized block as the ``build_block`` spec dict."""
    week_count = block["week_count"]
    days = [
        {
            "day_number": day["day_number"],
            "name": day["name"],
            "order": order,
            "exercises": [
                {
                    "name": row["name"],
                    "tempo": row["tempo"],
                    "rest": row["rest"],
                    "note": row["note"],
                }
                for row in day["exercises"]
            ],
        }
        for order, day in enumerate(block["days"])
    ]
    weeks = [
        {
            "index": index,
            "cells": {
                day["day_number"]: [row["weeks"][index - 1] for row in day["exercises"]]
                for day in block["days"]
            },
        }
        for index in range(1, week_count + 1)
    ]
    return {"days": days, "weeks": weeks}


def create_template(coach, *, title, blocks, unit="lb", goal="", dry_run=False):
    """Create a template ``Plan`` for ``coach`` (or validate it, with ``dry_run``).

    Rows are created by name only, with no catalog-exercise link.
    """
    _check_caller(coach)

    errors = ErrorSink()
    clean = clean_title(title, "title", errors, required=True)
    unit = clean_unit(unit, errors)
    goal = clean_title(goal, "goal", errors, required=False)
    normalized = normalize_blocks(blocks, errors)
    if errors:
        n = len(errors)
        raise ConnectorError(
            "invalid_input",
            f"The template input has {n} problem{'s' if n != 1 else ''}; fix "
            "every item in 'errors' and call again.",
            errors.as_list(),
        )

    existing = _existing_with_title(coach, clean)
    if existing is not None:
        _raise_title_exists(existing)

    result = {
        "title": clean,
        "unit": unit,
        "counts": _counts(normalized),
        "summary_text": _summary(clean, unit, normalized, goal),
    }
    if dry_run:
        result["dry_run"] = True
        return result

    with transaction.atomic():
        # Lock the coach's User row so connector calls by the same coach
        # serialise with each other (a retried or concurrent call then sees the
        # first one's template in the duplicate-title check). That is ALL this
        # does: title uniqueness is NOT a system-wide invariant -- the UI's
        # ``template_create`` always inserts "New template" and renames are
        # unchecked -- so the check exists only to stop a retried connector call
        # from creating a duplicate. ``ATOMIC_REQUESTS`` is inert here, so this
        # explicit transaction is what holds the lock.
        list(User.objects.select_for_update(no_key=True).filter(pk=coach.pk))
        existing = _existing_with_title(coach, clean)
        if existing is not None:
            _raise_title_exists(existing)
        plan = Plan.objects.create(
            owner=coach,
            relationship=None,
            is_template=True,
            status=Plan.Status.ACTIVE,
            title=clean,
            goal=goal,
            unit=unit,
        )
        for order, block in enumerate(normalized):
            mesocycle = Mesocycle.objects.create(
                plan=plan,
                order=order,
                name=block["name"],
                week_count=block["week_count"],
            )
            build_block(mesocycle, _block_spec(block))

    result["template_id"] = plan.pk
    result["designer_path"] = _designer_path(plan.pk)
    return result


# -- read -----------------------------------------------------------------


def list_templates(coach, *, limit=None):
    """The coach's templates, newest-modified first, in two queries (+ the auth check).

    With ``limit`` the limit is applied in SQL and the result is
    ``(rows, total)``: the ``limit`` most recently modified, and how many exist.
    Without it, the plain list of every template (the original call shape).
    """
    _check_caller(coach)
    live_weeks = Count("weeks", filter=Q(weeks__deleted_at__isnull=True))
    plans = (
        _templates_for(coach)
        .prefetch_related(
            Prefetch(
                "mesocycles",
                queryset=Mesocycle.objects.annotate(
                    live_week_count=live_weeks
                ).order_by("order"),
            )
        )
        .order_by("-modified", "-pk")
    )
    total = None
    if limit is not None:
        total = plans.count()
        plans = plans[:limit]
    rows = [
        {
            "template_id": plan.pk,
            "title": plan.title,
            "unit": plan.unit,
            "block_week_counts": [m.live_week_count for m in plan.mesocycles.all()],
            "modified": plan.modified.isoformat(),
            "designer_path": _designer_path(plan.pk),
        }
        for plan in plans
    ]
    return rows if limit is None else (rows, total)


def _coerce_id(template_id):
    if isinstance(template_id, bool):
        return None
    if isinstance(template_id, int):
        return template_id
    if isinstance(template_id, float):
        return as_int(template_id)
    if (
        isinstance(template_id, str)
        and template_id.isascii()
        and template_id.isdecimal()
    ):
        return int(template_id) if len(template_id) < 18 else None
    return None


def get_template(coach, template_id):
    """One template in the shape ``create_template`` accepts, live rows only.

    Round-trip contract (see the module docstring): a template made by
    ``create_template`` round-trips exactly. A designer-edited template is read
    truthfully from its live structure; passing it back either reproduces it or
    raises ``invalid_input`` with located errors (e.g. a block with no live
    weeks or days, a row whose name was cleared). Structure is never invented.
    Re-creation also normalises whitespace, fills sub-line gaps with blanks and
    drops catalog-exercise links (exercise names only); see the module docstring.
    """
    _check_caller(coach)
    plan_id = _coerce_id(template_id)
    plan = _templates_for(coach).filter(pk=plan_id).first() if plan_id else None
    if plan is None:
        raise _not_found()

    mesocycles = list(plan.mesocycles.order_by("order"))
    weeks = list(
        Week.objects.filter(mesocycle__plan=plan, deleted_at__isnull=True).order_by(
            "index"
        )
    )
    weeks_by_meso = {}
    for week in weeks:
        weeks_by_meso.setdefault(week.mesocycle_id, []).append(week)
    slots = list(
        SessionSlot.objects.filter(
            mesocycle__plan=plan, deleted_at__isnull=True
        ).order_by("order", "day_number")
    )
    rows = list(
        ExerciseSlot.objects.filter(
            session_slot__mesocycle__plan=plan,
            deleted_at__isnull=True,
            session_slot__deleted_at__isnull=True,
        ).order_by("order")
    )
    cells = {}
    for p in Prescription.objects.filter(
        exercise_slot__in=[r.pk for r in rows], week__in=[w.pk for w in weeks]
    ).order_by("line"):
        cells.setdefault((p.exercise_slot_id, p.week_id), {})[p.line] = p

    rows_by_slot = {}
    for row in rows:
        rows_by_slot.setdefault(row.session_slot_id, []).append(row)
    slots_by_meso = {}
    for slot in slots:
        slots_by_meso.setdefault(slot.mesocycle_id, []).append(slot)

    def cell_json(row, week):
        by_line = cells.get((row.pk, week.pk), {})
        head = by_line.get(0)
        out = {"text": head.text if head else ""}
        if head is not None and head.skipped:
            out["skipped"] = True
        deepest = max(by_line, default=0)
        if deepest:
            out["lines"] = [
                by_line[n].text if n in by_line else "" for n in range(1, deepest + 1)
            ]
        return out

    blocks = []
    for meso in mesocycles:
        meso_weeks = weeks_by_meso.get(meso.pk, [])
        blocks.append(
            {
                "name": meso.name,
                "week_count": len(meso_weeks),
                "days": [
                    {
                        "day_number": slot.day_number,
                        "name": slot.name,
                        "exercises": [
                            {
                                "name": row.name,
                                "tempo": row.tempo,
                                "rest": row.rest,
                                "note": row.note,
                                "weeks": [cell_json(row, w) for w in meso_weeks],
                            }
                            for row in rows_by_slot.get(slot.pk, [])
                        ],
                    }
                    for slot in slots_by_meso.get(meso.pk, [])
                ],
            }
        )
    return {
        "template_id": plan.pk,
        "designer_path": _designer_path(plan.pk),
        "title": plan.title,
        "unit": plan.unit,
        "goal": plan.goal,
        "block_ids": [m.pk for m in mesocycles],
        "blocks": blocks,
    }
