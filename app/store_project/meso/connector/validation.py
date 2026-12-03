"""Validation + normalization for connector input (issue #754).

The input is parsed JSON from a language model, so nothing about its shape can
be trusted: every check tests the type before using a value, collects *every*
problem as a human-readable string with a location, and never raises on bad
input. Problems go into an ``ErrorSink`` (bounded: it keeps the first
``MAX_ERRORS`` and counts the rest); ``normalize_blocks`` returns the
normalized blocks, meaningful only when the sink is empty. A list longer than
its cap gets one over-cap error and is never iterated.

Caps reuse the designer endpoints' own constants (cell text, tempo/rest/note
lengths, sub-line depth). The 255 name/title limit is the model columns'
``max_length``. The structural caps the designer never needed (blocks, weeks,
days, rows, total cells) are named constants defined here.
"""

import re

from store_project.meso import views
from store_project.meso.models import Unit

# -- reused from the designer endpoints (views.py) --------------------------
MAX_CELL_TEXT = views.PATCHABLE_FIELDS["text"]  # 2000
MAX_TEMPO = views.SLOT_PATCHABLE_FIELDS["tempo"]  # 64
MAX_REST = views.SLOT_PATCHABLE_FIELDS["rest"]  # 64
MAX_NOTE = views.SLOT_PATCHABLE_FIELDS["note"]  # 2000
MAX_SUB_LINES = views.MAX_CELL_LINE  # 20 sub-lines under each line-0 cell

# -- model column limits (Plan.title/goal, Mesocycle.name, ... max_length) --
MAX_NAME = 255

# -- invented: the designer enforces none of these -------------------------
MAX_BLOCKS = 12  # mesocycles per template
MAX_WEEKS_PER_BLOCK = 52  # one year of weekly columns
MAX_DAYS_PER_BLOCK = 14  # how many days a block may contain
MAX_DAY_NUMBER = 99  # largest day_number value (session_add is unbounded)
MAX_EXERCISES_PER_DAY = 30  # rows per day
MAX_TOTAL_CELLS = 3000  # rows x weeks across the whole template

MAX_ERRORS = 50  # errors kept in the list returned to the caller
MAX_UNKNOWN_KEYS_REPORTED = 5  # per object

UNIT_VALUES = tuple(Unit.values)

BLOCK_KEYS = ("name", "week_count", "days")
DAY_KEYS = ("day_number", "name", "exercises")
EXERCISE_KEYS = ("name", "tempo", "rest", "note", "weeks")
CELL_KEYS = ("text", "skipped", "lines")


MAX_INTEGRAL_FLOAT = 2**53  # beyond this a float no longer holds every integer


def as_int(value):
    """``value`` as an int when it is one, or a float with no fractional part.

    JSON from a model may say ``4.0`` for 4. Huge floats (and NaN/Infinity,
    which Python's JSON parser accepts) are refused. Booleans are not numbers.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        if abs(value) <= MAX_INTEGRAL_FLOAT:
            return int(value)
    return None


def _is_int(value):
    return as_int(value) is not None


def _kind(value):
    """A short, model-readable name for ``value``'s JSON type."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, int):
        return "an integer"
    if isinstance(value, float):
        return "a number with a decimal point"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, (list, tuple)):
        return "a list"
    if isinstance(value, dict):
        return "an object"
    return type(value).__name__


class ErrorSink:
    """A bounded error collector: keeps the first ``MAX_ERRORS``, counts all."""

    def __init__(self):
        self.items = []
        self.total = 0

    def append(self, message):
        self.total += 1
        if len(self.items) < MAX_ERRORS:
            self.items.append(message)

    def __bool__(self):
        return self.total > 0

    def __len__(self):
        return self.total

    def as_list(self):
        out = list(self.items)
        if self.total > len(out):
            out.append(f"... and {self.total - len(out)} more problems")
        return out


_BAD_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _storable(value, field, errors):
    """Reject C0 controls (but tab/newline/CR) and non-UTF-8-encodable strings."""
    bad = _BAD_CONTROL.search(value) is not None
    if not bad:
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            bad = True
    if bad:
        errors.append(
            f"{field} contains a character that cannot be stored "
            "(control character or invalid Unicode)."
        )
    return not bad


def _unknown_keys(obj, allowed, where, errors):
    """Report up to ``MAX_UNKNOWN_KEYS_REPORTED`` unknown keys of ``obj``.

    Stops scanning once enough are found, and counts the rest arithmetically
    (``len(obj)`` minus the allowed keys present), so the cost does not grow
    with the size of a hostile object.
    """
    reported = []
    for key in obj:
        if key not in allowed:
            reported.append(key)
            if len(reported) == MAX_UNKNOWN_KEYS_REPORTED:
                break
    for key in reported:
        errors.append(
            f"{where}: unknown key {_show(key)}; allowed keys are: "
            + ", ".join(allowed)
        )
    if len(reported) == MAX_UNKNOWN_KEYS_REPORTED:
        present = sum(1 for key in allowed if key in obj)
        more = len(obj) - present - len(reported)
        if more > 0:
            errors.append(f"{where}: and {more} more unknown keys")


def _short(text, limit=40):
    text = text if isinstance(text, str) else str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _show(value):
    """A bounded, safe rendering of an arbitrary value for an error message.

    Never ``repr``s something of unbounded size: strings are sliced first,
    containers and huge integers are reported by type only.
    """
    if isinstance(value, str):
        return repr(value[:40]) + ("…" if len(value) > 40 else "")
    if isinstance(value, int) and not isinstance(value, bool):
        return repr(value) if value.bit_length() <= 64 else "a very large integer"
    if value is None or isinstance(value, (bool, float)):
        return repr(value)
    return _kind(value)


def clean_title(value, field, errors, *, required):
    """A stripped string of 1..MAX_NAME chars (or "" when optional and absent)."""
    if not isinstance(value, str):
        errors.append(f"{field} must be a string, got {_kind(value)}.")
        return ""
    if not _storable(value, field, errors):
        return ""
    value = value.strip()
    if required and not value:
        errors.append(f"{field} must not be blank.")
    if len(value) > MAX_NAME:
        errors.append(f"{field} is {len(value)} characters; the limit is {MAX_NAME}.")
    return value


def clean_unit(value, errors):
    if not isinstance(value, str) or value not in UNIT_VALUES:
        errors.append(
            f"unit must be one of {', '.join(repr(u) for u in UNIT_VALUES)}, "
            f"got {_show(value)}."
        )
        return UNIT_VALUES[0]
    return value


def _optional_text(obj, key, limit, where, errors, *, strip):
    """An optional string field. ``strip`` trims both ends, else only the right."""
    if key not in obj:
        return ""
    value = obj[key]
    if not isinstance(value, str):
        errors.append(f"{where}: {key} must be a string, got {_kind(value)}.")
        return ""
    if not _storable(value, f"{where}: {key}", errors):
        return ""
    value = value.strip() if strip else value.rstrip()
    if len(value) > limit:
        errors.append(
            f"{where}: {key} is {len(value)} characters; the limit is {limit}."
        )
    return value


def _normalize_cell(cell, where, errors):
    """One week cell -> ``{"text", "skipped", "lines"}`` (bare str = shorthand)."""
    blank = {"text": "", "skipped": False, "lines": []}
    if isinstance(cell, str):
        cell = {"text": cell}
    if not isinstance(cell, dict):
        errors.append(
            f"{where}: must be a string or an object like "
            f'{{"text": "4 x 2", "lines": ["RPE 8"]}}, got {_kind(cell)}.'
        )
        return blank
    _unknown_keys(cell, CELL_KEYS, where, errors)
    out = dict(blank)
    if "text" not in cell:
        errors.append(f'{where}: missing "text" (use "" for a blank cell).')
    else:
        out["text"] = _optional_text(
            cell, "text", MAX_CELL_TEXT, where, errors, strip=False
        )
    if "skipped" in cell:
        if isinstance(cell["skipped"], bool):
            out["skipped"] = cell["skipped"]
        else:
            errors.append(
                f"{where}: skipped must be true or false, got {_kind(cell['skipped'])}."
            )
    if "lines" in cell:
        lines = cell["lines"]
        if not isinstance(lines, list):
            errors.append(
                f"{where}: lines must be a list of strings, got {_kind(lines)}."
            )
        else:
            if len(lines) > MAX_SUB_LINES:
                errors.append(
                    f"{where}: has {len(lines)} lines; at most {MAX_SUB_LINES} "
                    "sub-lines are allowed under one cell."
                )
                lines = []
            for n, line in enumerate(lines, start=1):
                if not isinstance(line, str):
                    errors.append(
                        f"{where}: lines[{n}] must be a string, got {_kind(line)}."
                    )
                    continue
                if not _storable(line, f"{where}: lines[{n}]", errors):
                    continue
                line = line.rstrip()
                if len(line) > MAX_CELL_TEXT:
                    errors.append(
                        f"{where}: lines[{n}] is {len(line)} characters; the "
                        f"limit is {MAX_CELL_TEXT}."
                    )
                out["lines"].append(line)
    return out


def _normalize_exercise(ex, where, week_count, errors):
    if not isinstance(ex, dict):
        errors.append(f"{where}: must be an object, got {_kind(ex)}.")
        return None
    name = ""
    if "name" not in ex:
        errors.append(f'{where}: missing "name".')
    else:
        name = clean_title(ex["name"], f"{where}: name", errors, required=True)
    if name:
        where = f'{where} ("{_short(name)}")'
    _unknown_keys(ex, EXERCISE_KEYS, where, errors)
    out = {
        "name": name,
        "tempo": _optional_text(ex, "tempo", MAX_TEMPO, where, errors, strip=True),
        "rest": _optional_text(ex, "rest", MAX_REST, where, errors, strip=True),
        "note": _optional_text(ex, "note", MAX_NOTE, where, errors, strip=False),
    }
    weeks = ex.get("weeks")
    if "weeks" not in ex:
        cells = []
    elif not isinstance(weeks, list):
        errors.append(
            f"{where}: weeks must be a list with one entry per week, got {_kind(weeks)}."
        )
        cells = []
    elif len(weeks) > MAX_WEEKS_PER_BLOCK:
        errors.append(
            f"{where}: has {len(weeks)} week cells; a block has at most "
            f"{MAX_WEEKS_PER_BLOCK} weeks."
        )
        cells = []
        weeks = None
    else:
        cells = [
            _normalize_cell(cell, f"{where}, week {n}", errors)
            for n, cell in enumerate(weeks, start=1)
        ]
        if cells and week_count is not None and len(cells) != week_count:
            errors.append(
                f"{where}: has {len(cells)} week cells but the block has "
                f"{week_count} weeks (give exactly {week_count}, or omit "
                '"weeks" for a row with blank cells).'
            )
    if week_count is not None and not cells:
        cells = [{"text": "", "skipped": False, "lines": []} for _ in range(week_count)]
    out["weeks"] = cells
    return out


def _normalize_day(day, block_where, index, week_count, errors):
    if not isinstance(day, dict):
        errors.append(
            f"{block_where}, day entry {index}: each item in 'days' must be an object, "
            f"got {_kind(day)}."
        )
        return None, None
    raw_number = day.get("day_number")
    number = as_int(raw_number)
    valid_number = number is not None and 1 <= number <= MAX_DAY_NUMBER
    if not valid_number:
        number = raw_number
    where = (
        f"{block_where}, Day {number}"
        if valid_number
        else f"{block_where}, day entry {index}"
    )
    if not valid_number:
        errors.append(
            f"{where}: day_number must be an integer from 1 to {MAX_DAY_NUMBER}, "
            f"got {_show(number) if 'day_number' in day else 'nothing'}."
        )
    _unknown_keys(day, DAY_KEYS, where, errors)
    if "name" in day:
        name = clean_title(day["name"], f"{where}: name", errors, required=False)
    else:
        name = f"Day {number}" if valid_number else ""
    exercises = day.get("exercises", [])
    out_rows = []
    if not isinstance(exercises, list):
        errors.append(
            f"{where}: exercises must be a list (use [] for a day with no "
            f"exercises), got {_kind(exercises)}."
        )
    else:
        if len(exercises) > MAX_EXERCISES_PER_DAY:
            errors.append(
                f"{where}: has {len(exercises)} exercises; at most "
                f"{MAX_EXERCISES_PER_DAY} per day."
            )
            exercises = []
        for n, ex in enumerate(exercises, start=1):
            row = _normalize_exercise(ex, f"{where}, exercise {n}", week_count, errors)
            if row is not None:
                out_rows.append(row)
    return {
        "day_number": number if valid_number else None,
        "name": name,
        "exercises": out_rows,
    }, number if valid_number else None


def _normalize_block(block, index, errors):
    where = f"Block {index}"
    if not isinstance(block, dict):
        errors.append(
            f"{where}: each item in 'blocks' must be an object, got {_kind(block)}."
        )
        return None
    _unknown_keys(block, BLOCK_KEYS, where, errors)
    if "name" in block:
        name = clean_title(block["name"], f"{where}: name", errors, required=False)
    else:
        name = ""
    name = name or f"Block {index}"
    raw_week_count = block.get("week_count")
    week_count = as_int(raw_week_count)
    if not (week_count is not None and 1 <= week_count <= MAX_WEEKS_PER_BLOCK):
        week_count = raw_week_count
        errors.append(
            f"{where}: week_count must be an integer from 1 to "
            f"{MAX_WEEKS_PER_BLOCK}, got "
            f"{_show(week_count) if 'week_count' in block else 'nothing'}."
        )
        week_count = None
    days_in = block.get("days")
    days = []
    if not isinstance(days_in, list):
        errors.append(
            f"{where}: days must be a list of day objects, got "
            f"{_kind(days_in) if 'days' in block else 'nothing'}."
        )
    elif not days_in:
        errors.append(f"{where}: days must contain at least one day.")
    else:
        if len(days_in) > MAX_DAYS_PER_BLOCK:
            errors.append(
                f"{where}: has {len(days_in)} days; at most "
                f"{MAX_DAYS_PER_BLOCK} days per block."
            )
            days_in = []
        seen = set()
        for n, day in enumerate(days_in, start=1):
            norm, number = _normalize_day(day, where, n, week_count, errors)
            if norm is None:
                continue
            if number is not None:
                if number in seen:
                    errors.append(
                        f"{where}: day_number {number} appears more than once; "
                        "each day_number must be unique within a block."
                    )
                seen.add(number)
            days.append(norm)
    return {"name": name, "week_count": week_count, "days": days}


def normalize_blocks(blocks, errors):
    """Validate ``blocks``, recording problems in ``errors``; return the blocks."""
    if not isinstance(blocks, list):
        errors.append(f"blocks must be a list of block objects, got {_kind(blocks)}.")
        return []
    if not blocks:
        errors.append("blocks must contain at least one block.")
    if len(blocks) > MAX_BLOCKS:
        errors.append(
            f"blocks has {len(blocks)} blocks; at most {MAX_BLOCKS} are allowed."
        )
        return []
    out = []
    total_cells = 0
    for n, block in enumerate(blocks, start=1):
        norm = _normalize_block(block, n, errors)
        if norm is None:
            continue
        out.append(norm)
        if norm["week_count"]:
            total_cells += norm["week_count"] * sum(
                len(day["exercises"]) for day in norm["days"]
            )
    if total_cells > MAX_TOTAL_CELLS:
        errors.append(
            f"the program has {total_cells} cells (rows x weeks); at most "
            f"{MAX_TOTAL_CELLS} cells are allowed. Split it into several templates."
        )
    return out
