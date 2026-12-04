// Specs for MesoTable (P1 multi-week table) — one <table> per training day,
// exercise rows down the side, WEEK COLUMNS across the top. Phase 2a
// (text-first cells): each cell is ONE freeform text input (committed on
// blur/Enter, carrying forward ExerciseRow's dirtySinceFocus semantics) plus
// sub-line inputs and a trailing ghost input that mints the next sub-line;
// Tempo/Notes/Rest are per-ROW columns off the slot. The %1RM editor, the
// load_type toggle, and the one-week swap UI are retired.
import { act, render, screen, fireEvent, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { MesoTable } from "./MesoTable";
import { tableCellDomKey, tableCellAriaLabel } from "../hooks/useTableNav";
import type { GridCell, GridDay, GridRow, GridWeek, MesoGrid } from "../lib/api";

function week(overrides: Partial<GridWeek> = {}): GridWeek {
  return {
    id: 1,
    index: 0,
    label: "Wk 1",
    phase: "Accum",
    deload: false,
    delivered_at: null,
    ...overrides,
  };
}

function cell(overrides: Partial<GridCell> = {}): GridCell {
  return {
    prescription_id: 100,
    text: "3 x 5, RPE 8, 100",
    skipped: false,
    lines: [],
    ...overrides,
  };
}

function row(overrides: Partial<GridRow> = {}): GridRow {
  return {
    exercise_slot_id: 9,
    name: "Squat",
    exercise_id: "55",
    order: 0,
    tags: [],
    tempo: "",
    rest: "",
    note: "",
    cells: { "1": cell() },
    ...overrides,
  };
}

function day(overrides: Partial<GridDay> = {}): GridDay {
  return {
    session_slot_id: 1,
    session_id: 11,
    session_ids: { "1": 11 },
    day_number: 1,
    name: "Lower",
    bias: "Quad bias",
    order: 0,
    rows: [row()],
    ...overrides,
  };
}

function grid(overrides: Partial<MesoGrid> = {}): MesoGrid {
  return {
    mesocycle: { id: 1, plan_id: 7, name: "Block 1", week_count: 1 },
    weeks: [week()],
    days: [day()],
    history: { can_undo: false, can_redo: false, undo_label: "", redo_label: "" },
    ...overrides,
  };
}

function baseProps(overrides: Partial<Parameters<typeof MesoTable>[0]> = {}) {
  return {
    grid: grid(),
    busy: false,
    onPatchCell: vi.fn(),
    onWriteCellLine: vi.fn(),
    onPatchRowColumns: vi.fn(),
    onRenameExercise: vi.fn(),
    onRenameDay: vi.fn(),
    onAddExercise: vi.fn(),
    onRemoveExercise: vi.fn(),
    onAddDay: vi.fn(),
    onRemoveDay: vi.fn(),
    onAddWeek: vi.fn(),
    onRemoveWeek: vi.fn(),
    onSkipCell: vi.fn(),
    onFillAcrossWeeks: vi.fn(),
    onAddExerciseThisWeek: vi.fn(),
    ...overrides,
  };
}

describe("layout", () => {
  it("renders one table per day", () => {
    render(
      <MesoTable
        {...baseProps({
          grid: grid({ days: [day({ session_slot_id: 1, name: "Lower" }), day({ session_slot_id: 2, name: "Upper" })] }),
        })}
      />,
    );
    expect(screen.getByTestId("meso-day-table-1")).toBeInTheDocument();
    expect(screen.getByTestId("meso-day-table-2")).toBeInTheDocument();
  });

  it("renders nothing when grid is null", () => {
    const { container } = render(<MesoTable {...baseProps({ grid: null })} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("renders an unnamed day as Day N", () => {
    render(<MesoTable {...baseProps({ grid: grid({ days: [day({ day_number: 3, name: "" })] }) })} />);
    expect(screen.getByRole("button", { name: "Rename day: Day 3" })).toHaveTextContent("Day 3");
  });

  it("edits a day name inline, commits blank, and cancels with Escape", async () => {
    const user = userEvent.setup();
    const onRenameDay = vi.fn();
    render(<MesoTable {...baseProps({ onRenameDay })} />);

    await user.click(screen.getByRole("button", { name: "Rename day: Lower" }));
    const input = screen.getByRole("textbox", { name: "Day name" });
    await user.clear(input);
    await user.type(input, "  Power  {Enter}");
    expect(onRenameDay).toHaveBeenCalledWith(1, "Power");

    await user.click(screen.getByRole("button", { name: "Rename day: Lower" }));
    await user.clear(screen.getByRole("textbox", { name: "Day name" }));
    await user.tab();
    expect(onRenameDay).toHaveBeenLastCalledWith(1, "");

    await user.click(screen.getByRole("button", { name: "Rename day: Lower" }));
    await user.type(screen.getByRole("textbox", { name: "Day name" }), " discard{Escape}");
    expect(onRenameDay).toHaveBeenCalledTimes(2);
  });
});

describe("keyboard after Escape (#656)", () => {
  // Two squat rows × two weeks, so Tab / arrows have somewhere to go.
  const twoByTwo = () =>
    grid({
      weeks: [week({ id: 1 }), week({ id: 2, index: 1, label: "Wk 2" })],
      days: [
        day({
          rows: [
            row({ exercise_slot_id: 9, cells: { "1": cell({ prescription_id: 100 }), "2": cell({ prescription_id: 101 }) } }),
            row({
              exercise_slot_id: 10,
              name: "Bench",
              cells: { "1": cell({ prescription_id: 102 }), "2": cell({ prescription_id: 103 }) },
            }),
          ],
        }),
      ],
    });

  async function cancelCell(user: ReturnType<typeof userEvent.setup>, id: number) {
    await user.click(screen.getByTestId(`cell-text-${id}`));
    await user.keyboard("zz{Escape}");
    expect(screen.getByTestId(`cell-text-${id}`).closest("td")).toHaveFocus();
  }

  it("Tab moves to the NEXT cell, not back into the cancelled editor", async () => {
    const user = userEvent.setup();
    render(<MesoTable {...baseProps({ grid: twoByTwo() })} />);
    await cancelCell(user, 100);
    await user.tab();
    expect(screen.getByTestId("cell-text-101")).toHaveFocus();
  });

  it("Shift+Tab moves to the previous column's cell", async () => {
    const user = userEvent.setup();
    render(<MesoTable {...baseProps({ grid: twoByTwo() })} />);
    await cancelCell(user, 101);
    await user.tab({ shift: true });
    expect(screen.getByTestId("cell-text-100")).toHaveFocus();
  });

  it("arrows move as they would from the editor", async () => {
    const user = userEvent.setup();
    render(<MesoTable {...baseProps({ grid: twoByTwo() })} />);
    await cancelCell(user, 100);
    await user.keyboard("{ArrowRight}");
    expect(screen.getByTestId("cell-text-101")).toHaveFocus();
    await cancelCell(user, 101);
    await user.keyboard("{ArrowLeft}");
    expect(screen.getByTestId("cell-text-100")).toHaveFocus();
    await cancelCell(user, 100);
    await user.keyboard("{ArrowDown}"); // the row's next stop: its ghost "+ line"
    expect(screen.getByTestId("cell-line-new-100")).toHaveFocus();
    await user.keyboard("{ArrowDown}");
    expect(screen.getByTestId("cell-text-102")).toHaveFocus();
    await cancelCell(user, 102);
    await user.keyboard("{ArrowUp}");
    expect(screen.getByTestId("cell-line-new-100")).toHaveFocus();
  });

  it("Enter still re-opens the cancelled cell's editor", async () => {
    const user = userEvent.setup();
    render(<MesoTable {...baseProps({ grid: twoByTwo() })} />);
    await cancelCell(user, 100);
    await user.keyboard("{Enter}");
    expect(screen.getByTestId("cell-text-100")).toHaveFocus();
  });
});

describe("keyboard on a skipped cell td (#664)", () => {
  // Two squat rows × two weeks; `skip` marks (row slot, week id) cells skipped.
  const skippedGrid = (skip: Array<[number, number]>) => {
    const c = (slot: number, wk: number, id: number) =>
      cell({ prescription_id: id, skipped: skip.some(([s, w]) => s === slot && w === wk) });
    return grid({
      weeks: [week({ id: 1 }), week({ id: 2, index: 1, label: "Wk 2" })],
      days: [
        day({
          rows: [
            row({ exercise_slot_id: 9, cells: { "1": c(9, 1, 100), "2": c(9, 2, 101) } }),
            row({ exercise_slot_id: 10, name: "Bench", cells: { "1": c(10, 1, 102), "2": c(10, 2, 103) } }),
          ],
        }),
      ],
    });
  };
  const tdOf = (slot: number, wk: number) => screen.getByTestId(`cell-${slot}-${wk}`);

  it("Tab from a skipped td lands on the next editable cell, not the Unskip button", async () => {
    const user = userEvent.setup();
    render(<MesoTable {...baseProps({ grid: skippedGrid([[9, 1]]) })} />);
    act(() => tdOf(9, 1).focus());
    await user.tab();
    expect(screen.getByTestId("cell-text-101")).toHaveFocus();
    expect(screen.getByTestId("cell-unskip-100")).not.toHaveFocus();
  });

  it("Shift+Tab from a skipped td lands on the previous editable cell", async () => {
    const user = userEvent.setup();
    render(<MesoTable {...baseProps({ grid: skippedGrid([[9, 2]]) })} />);
    act(() => tdOf(9, 2).focus());
    await user.tab({ shift: true });
    expect(screen.getByTestId("cell-text-100")).toHaveFocus();
  });

  it("ArrowRight / ArrowLeft / ArrowDown move off a skipped td", async () => {
    const user = userEvent.setup();
    render(<MesoTable {...baseProps({ grid: skippedGrid([[9, 1]]) })} />);
    act(() => tdOf(9, 1).focus());
    await user.keyboard("{ArrowRight}");
    expect(screen.getByTestId("cell-text-101")).toHaveFocus();
    act(() => tdOf(9, 1).focus());
    await user.keyboard("{ArrowDown}");
    expect(screen.getByTestId("cell-text-102")).toHaveFocus();
  });

  it("ArrowLeft from a skipped td moves to the previous editable cell", async () => {
    const user = userEvent.setup();
    render(<MesoTable {...baseProps({ grid: skippedGrid([[9, 2]]) })} />);
    act(() => tdOf(9, 2).focus());
    await user.keyboard("{ArrowLeft}");
    expect(screen.getByTestId("cell-text-100")).toHaveFocus();
  });

  it("real flow: edit -> Escape -> cell becomes skipped (undo) -> Tab", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<MesoTable {...baseProps({ grid: skippedGrid([]) })} />);
    await user.click(screen.getByTestId("cell-text-100"));
    await user.keyboard("zz{Escape}");
    expect(tdOf(9, 1)).toHaveFocus();
    rerender(<MesoTable {...baseProps({ grid: skippedGrid([[9, 1]]) })} />);
    expect(tdOf(9, 1)).toHaveFocus();
    await user.tab();
    expect(screen.getByTestId("cell-text-101")).toHaveFocus();
  });

  it("Tab from a skipped td never enters the Unskip button and keeps a tab stop", async () => {
    const user = userEvent.setup();
    render(<MesoTable {...baseProps({ grid: skippedGrid([[10, 2]]) })} />);
    act(() => tdOf(10, 2).focus());
    await user.tab();
    expect(screen.getByTestId("cell-unskip-103")).not.toHaveFocus();
    expect(document.querySelector('[data-grid-cell][tabindex="0"]')).not.toBeNull();
  });
});

describe("week columns", () => {
  it("renders each week's label and deload marker (no current-week highlight — programs are date-less)", () => {
    render(
      <MesoTable
        {...baseProps({
          grid: grid({
            weeks: [week({ id: 1, label: "Wk 1" }), week({ id: 2, label: "Wk 2", deload: true })],
          }),
        })}
      />,
    );
    const col1 = screen.getByTestId("week-col-1");
    expect(col1).toHaveTextContent("Wk 1");
    expect(col1).not.toHaveAttribute("aria-current");

    const col2 = screen.getByTestId("week-col-2");
    expect(col2).toHaveTextContent("Wk 2");
    expect(col2).toHaveTextContent("▽");
    expect(col2).not.toHaveAttribute("aria-current");
  });
});

describe("cells", () => {
  it("renders the cell's freeform text verbatim", () => {
    render(<MesoTable {...baseProps()} />);
    expect(screen.getByTestId("cell-text-100")).toHaveValue("3 x 5, RPE 8, 100");
  });

  it("commits {text} on blur when dirty", async () => {
    const user = userEvent.setup();
    const onPatchCell = vi.fn();
    render(<MesoTable {...baseProps({ onPatchCell })} />);
    const textInput = screen.getByTestId("cell-text-100");
    await user.clear(textInput);
    await user.type(textInput, "4 x 6, RPE 9");
    await user.tab();
    expect(onPatchCell).toHaveBeenCalledWith(100, { text: "4 x 6, RPE 9" });
  });

  it("commits on Enter the same as blur", async () => {
    const user = userEvent.setup();
    const onPatchCell = vi.fn();
    render(<MesoTable {...baseProps({ onPatchCell })} />);
    const textInput = screen.getByTestId("cell-text-100");
    await user.clear(textInput);
    await user.type(textInput, "AMRAP");
    await user.keyboard("{Enter}");
    expect(onPatchCell).toHaveBeenCalledWith(100, { text: "AMRAP" });
  });

  it("does not call onPatchCell on a no-op focus+blur (dirtySinceFocus gate)", async () => {
    const user = userEvent.setup();
    const onPatchCell = vi.fn();
    render(<MesoTable {...baseProps({ onPatchCell })} />);
    await user.click(screen.getByTestId("cell-text-100"));
    await user.tab();
    expect(onPatchCell).not.toHaveBeenCalled();
  });

  it("renders a skipped cell as a read-only em-dash with no inputs", () => {
    render(
      <MesoTable
        {...baseProps({
          grid: grid({ days: [day({ rows: [row({ cells: { "1": cell({ skipped: true }) } })] })] }),
        })}
      />,
    );
    expect(screen.getByTestId("cell-skipped-100")).toHaveTextContent("—");
    expect(screen.queryByTestId("cell-text-100")).not.toBeInTheDocument();
  });
});

// --- Phase 2a: freeform sub-lines (cell.lines) + the ghost input -----------
// One input per existing sub-line, edited via onWriteCellLine (upsert by
// (slot, week, line) — the line may not have a pk yet), plus a trailing
// ghost input that mints the NEXT line (max existing + 1, or 1) on its first
// non-blank commit. Blanking an existing line commits "" (clears in place).
describe("cell sub-lines", () => {
  const LINES = [
    { id: 5, line: 1, text: "RPE 8" },
    { id: 6, line: 2, text: "slow eccentric" },
  ];

  function linesGrid() {
    return grid({ days: [day({ rows: [row({ cells: { "1": cell({ lines: LINES }) } })] })] });
  }

  it("renders one input per existing sub-line, in order, plus the ghost", () => {
    render(<MesoTable {...baseProps({ grid: linesGrid() })} />);
    expect(screen.getByTestId("cell-line-100-1")).toHaveValue("RPE 8");
    expect(screen.getByTestId("cell-line-100-2")).toHaveValue("slow eccentric");
    expect(screen.getByTestId("cell-line-new-100")).toHaveValue("");
  });

  it("athlete-ENTERED lines are read-only (still a nav stop) with a 'logged by <First>' mark; cues are not marked", async () => {
    const user = userEvent.setup();
    const onWriteCellLine = vi.fn();
    const athleteLine = { id: 5, line: 1, text: "100 x 5", athlete_authored: true };
    const coachLine = { id: 6, line: 2, text: "Pause for two seconds", athlete_authored: false };
    const athleteGrid = grid({
      athlete: { name: "Dana Reyes", initials: "DR", contraindications: [] },
      days: [day({ rows: [row({ cells: { "1": cell({ lines: [athleteLine, coachLine] }) } })] })],
    });
    render(<MesoTable {...baseProps({ grid: athleteGrid, onWriteCellLine })} />);

    // #645: athlete lines collapse to one marker; expand to see them.
    expect(screen.queryByTestId("cell-line-100-1")).not.toBeInTheDocument();
    expect(screen.getByTestId("cell-line-100-2")).toBeInTheDocument();
    await user.click(screen.getByTestId("cell-athlete-marker-100"));
    const athleteMark = screen.getByTestId("cell-line-athlete-5");
    expect(athleteMark).toHaveTextContent("logged by Dana");
    expect(athleteMark).not.toHaveAttribute("tabindex");
    expect(athleteMark).not.toHaveAttribute("data-grid-cell");
    expect(screen.queryByTestId("cell-line-athlete-6")).not.toBeInTheDocument();

    const athleteInput = screen.getByTestId("cell-line-100-1");
    expect(athleteInput).toHaveAttribute("readonly");
    expect(athleteInput).toHaveAccessibleName("Line 1 — logged by Dana");
    expect(athleteInput).toHaveAttribute("data-grid-cell", tableCellDomKey(9, 1, "text", 1));
    expect(athleteInput.parentElement).toHaveClass("meso-line-row--athlete");
    await user.type(athleteInput, "999");
    await user.tab();
    expect(athleteInput).toHaveValue("100 x 5");
    expect(onWriteCellLine).not.toHaveBeenCalled();
  });

  describe("athlete roll-up marker (#645)", () => {
    const three = [
      { id: 11, line: 1, text: "225 x 5", athlete_authored: true },
      { id: 12, line: 2, text: "225 x 5", athlete_authored: true },
      { id: 13, line: 3, text: "225 x 4 @9", athlete_authored: true },
    ];
    const withCell = (c: GridCell) =>
      render(<MesoTable {...baseProps({ grid: grid({ days: [day({ rows: [row({ cells: { "1": c } })] })] }) })} />);

    it("collapses athlete lines into one marker, expands on click, collapses on Escape", async () => {
      const user = userEvent.setup();
      withCell(
        cell({
          lines: [{ id: 10, line: 1, text: "tempo 3-1-1", athlete_authored: false }, ...three.map((l) => ({ ...l, line: l.line + 1 }))],
          athlete_summary: { sets: 3, load: "225", unit: "lb", rpe: "9" },
        }),
      );
      expect(screen.getAllByTestId("cell-athlete-marker-100")).toHaveLength(1);
      const marker = screen.getByTestId("cell-athlete-marker-100");
      expect(marker).toHaveTextContent("✓ 3 sets · 225 lb @9");
      expect(marker).toHaveAttribute("aria-expanded", "false");
      expect(marker).toHaveAccessibleName("3 sets logged by your athlete — show lines");
      // the coach's own sub-line is untouched
      expect(screen.getByTestId("cell-line-100-1")).toHaveValue("tempo 3-1-1");
      for (const n of [2, 3, 4]) expect(screen.queryByTestId(`cell-line-100-${n}`)).not.toBeInTheDocument();

      await user.click(marker);
      expect(marker).toHaveAttribute("aria-expanded", "true");
      for (const n of [2, 3, 4]) expect(screen.getByTestId(`cell-line-100-${n}`)).toBeInTheDocument();
      expect(screen.getByTestId("cell-line-athlete-11")).toBeInTheDocument();

      await user.click(screen.getByTestId("cell-line-100-3"));
      await user.keyboard("{Escape}");
      expect(screen.queryByTestId("cell-line-100-3")).not.toBeInTheDocument();
      expect(marker).toHaveAttribute("aria-expanded", "false");
      // Focus lands on a real grid stop (not the marker) so keyboard nav keeps an anchor.
      expect(screen.getByTestId("cell-text-100")).toHaveFocus();
    });

    it("shows the highest RPE and a miss count (#688)", () => {
      withCell(
        cell({ lines: three, athlete_summary: { sets: 3, load: "225", unit: "lb", rpe: "9.5", missed: 1 } }),
      );
      const marker = screen.getByTestId("cell-athlete-marker-100");
      expect(marker).toHaveTextContent("✓ 3 sets · 225 lb @9.5 · 1 miss");
      expect(marker).toHaveAccessibleName("3 sets logged by your athlete, 1 missed — show lines");
      expect(marker).toHaveAttribute("title", "✓ 3 sets · 225 lb @9.5 · 1 miss");
    });

    it("shows a quiet 'logged as' hint from the server summary (#714)", () => {
      withCell(
        cell({
          lines: three,
          athlete_summary: { sets: 3, load: "225", unit: "lb", rpe: "9", logged_as: ["Back Squat", "Box Squat"], logged_as_mixed: false },
        }),
      );
      expect(screen.getByTestId("logged-as-hint-100")).toHaveTextContent("logged as Back Squat, Box Squat");
      // the marker itself is unchanged
      expect(screen.getByTestId("cell-athlete-marker-100")).toHaveTextContent("✓ 3 sets · 225 lb @9");
    });

    it("says 'partly logged as' when mixed (#714)", () => {
      withCell(
        cell({
          lines: three,
          athlete_summary: { sets: 3, load: "225", unit: "lb", rpe: "9", logged_as: ["Back Squat"], logged_as_mixed: true },
        }),
      );
      expect(screen.getByTestId("logged-as-hint-100")).toHaveTextContent("partly logged as Back Squat");
    });

    it("renders no hint without names or on an old payload (#714)", () => {
      withCell(cell({ lines: three, athlete_summary: { sets: 3, load: "225", unit: "lb", rpe: "9", logged_as: [] } }));
      expect(screen.queryByTestId("logged-as-hint-100")).not.toBeInTheDocument();
    });

    it("renders no hint on an old payload without the fields (#714)", () => {
      withCell(cell({ lines: three, athlete_summary: { sets: 3, load: "225", unit: "lb", rpe: "9" } }));
      expect(screen.queryByTestId("logged-as-hint-100")).not.toBeInTheDocument();
    });

    it("pluralises misses", () => {
      withCell(
        cell({ lines: three, athlete_summary: { sets: 3, load: "225", unit: "lb", rpe: "9", missed: 2 } }),
      );
      const marker = screen.getByTestId("cell-athlete-marker-100");
      expect(marker).toHaveTextContent("✓ 3 sets · 225 lb @9 · 2 misses");
      expect(marker).toHaveAccessibleName("3 sets logged by your athlete, 2 missed — show lines");
    });

    it("has no miss text when missed is 0 or absent", () => {
      const { unmount } = render(
        <MesoTable
          {...baseProps({
            grid: grid({
              days: [
                day({
                  rows: [
                    row({
                      cells: {
                        "1": cell({ lines: three, athlete_summary: { sets: 3, load: "225", unit: "lb", rpe: "9", missed: 0 } }),
                      },
                    }),
                  ],
                }),
              ],
            }),
          })}
        />,
      );
      expect(screen.getByTestId("cell-athlete-marker-100")).not.toHaveTextContent("miss");
      expect(screen.getByTestId("cell-athlete-marker-100")).toHaveAccessibleName(
        "3 sets logged by your athlete — show lines",
      );
      unmount();
      withCell(cell({ lines: three, athlete_summary: { sets: 3, load: "225", unit: "lb", rpe: "9" } }));
      expect(screen.getByTestId("cell-athlete-marker-100")).not.toHaveTextContent("miss");
    });

    it("shows no marker for a cleared (blank) athlete line", () => {
      withCell(
        cell({
          lines: [{ id: 11, line: 1, text: "", athlete_authored: true }],
          athlete_summary: null,
        }),
      );
      expect(screen.queryByTestId("cell-athlete-marker-100")).not.toBeInTheDocument();
    });

    it("expands from the keyboard and collapses when focus leaves the group", async () => {
      const user = userEvent.setup();
      withCell(cell({ lines: three, athlete_summary: { sets: 3, load: "225", unit: "lb", rpe: "" } }));
      const marker = screen.getByTestId("cell-athlete-marker-100");
      expect(marker).toHaveTextContent("✓ 3 sets · 225 lb");
      expect(marker).not.toHaveTextContent("@");
      marker.focus();
      await user.keyboard("{Enter}");
      expect(screen.getByTestId("cell-line-100-1")).toBeInTheDocument();
      // moving between the group's own inputs keeps it open
      await user.click(screen.getByTestId("cell-line-100-1"));
      await user.click(screen.getByTestId("cell-line-100-2"));
      expect(screen.getByTestId("cell-line-100-2")).toBeInTheDocument();
      // leaving to the cell's ghost collapses
      await user.click(screen.getByTestId("cell-line-new-100"));
      expect(screen.queryByTestId("cell-line-100-1")).not.toBeInTheDocument();
    });

    it("falls back to a bare set count without athlete_summary, and omits an empty load", () => {
      withCell(cell({ lines: three }));
      expect(screen.getByTestId("cell-athlete-marker-100")).toHaveTextContent(/^✓ 3 sets$/);
    });

    it("uses singular 'set' and omits the load part when load is blank", () => {
      withCell(cell({ lines: [three[0]!], athlete_summary: { sets: 1, load: "", unit: "", rpe: "8" } }));
      expect(screen.getByTestId("cell-athlete-marker-100")).toHaveTextContent(/^✓ 1 set @8$/);
    });

    it("keeps the ghost numbering after the athlete lines", () => {
      withCell(cell({ lines: three }));
      expect(screen.getByTestId("cell-line-new-100")).toBeInTheDocument();
    });
  });

  // designer-simplify: the ghost must stay a real, focusable keyboard grid
  // stop AT ALL TIMES — ArrowUp from the row below reaches it via
  // useTableNav's querySelector(...).focus(), and a shipped regression once
  // hid it until :focus-within, which made .focus() a no-op and stranded the
  // grid anchor (docs/meso/decisions.md ~1567-1585). It must render, and be
  // focusable, with nothing else in the table holding focus.
  it("the ghost cell-line-new-<id> is rendered and focusable without the cell having focus", () => {
    render(<MesoTable {...baseProps({ grid: linesGrid() })} />);
    const ghost = screen.getByTestId("cell-line-new-100");
    expect(document.activeElement).not.toBe(ghost); // nothing in the table holds focus yet
    ghost.focus();
    expect(ghost).toHaveFocus();
  });

  it("editing a sub-line commits via onWriteCellLine(slotId, weekId, line, text) on blur", async () => {
    const user = userEvent.setup();
    const onWriteCellLine = vi.fn();
    render(<MesoTable {...baseProps({ grid: linesGrid(), onWriteCellLine })} />);
    const input = screen.getByTestId("cell-line-100-1");
    await user.clear(input);
    await user.type(input, "RPE 9");
    await user.tab();
    expect(onWriteCellLine).toHaveBeenCalledWith(9, 1, 1, "RPE 9", { intent: "edit" });
  });

  it("Enter commits a sub-line the same as blur", async () => {
    const user = userEvent.setup();
    const onWriteCellLine = vi.fn();
    render(<MesoTable {...baseProps({ grid: linesGrid(), onWriteCellLine })} />);
    const input = screen.getByTestId("cell-line-100-2");
    await user.clear(input);
    await user.type(input, "pause at pins");
    await user.keyboard("{Enter}");
    expect(onWriteCellLine).toHaveBeenCalledWith(9, 1, 2, "pause at pins", { intent: "edit" });
  });

  it('blanking an existing sub-line commits "" (clears in place, the row stays)', async () => {
    const user = userEvent.setup();
    const onWriteCellLine = vi.fn();
    render(<MesoTable {...baseProps({ grid: linesGrid(), onWriteCellLine })} />);
    await user.clear(screen.getByTestId("cell-line-100-1"));
    await user.tab();
    expect(onWriteCellLine).toHaveBeenCalledWith(9, 1, 1, "", { intent: "edit" });
  });

  it("a clean sub-line blur is a no-op (dirty gate)", async () => {
    const user = userEvent.setup();
    const onWriteCellLine = vi.fn();
    render(<MesoTable {...baseProps({ grid: linesGrid(), onWriteCellLine })} />);
    await user.click(screen.getByTestId("cell-line-100-1"));
    await user.tab();
    expect(onWriteCellLine).not.toHaveBeenCalled();
  });

  it("Escape reverts a sub-line draft without committing", async () => {
    const user = userEvent.setup();
    const onWriteCellLine = vi.fn();
    render(<MesoTable {...baseProps({ grid: linesGrid(), onWriteCellLine })} />);
    const input = screen.getByTestId("cell-line-100-1");
    await user.clear(input);
    await user.type(input, "garbage{Escape}");
    expect(input).toHaveValue("RPE 8");
    await user.tab();
    expect(onWriteCellLine).not.toHaveBeenCalled();
  });

  it("the ghost input mints the NEXT line (max existing + 1) on a non-blank commit", async () => {
    const user = userEvent.setup();
    const onWriteCellLine = vi.fn();
    render(<MesoTable {...baseProps({ grid: linesGrid(), onWriteCellLine })} />);
    const ghost = screen.getByTestId("cell-line-new-100");
    await user.type(ghost, "Cable Crunch");
    await user.tab();
    expect(onWriteCellLine).toHaveBeenCalledWith(9, 1, 3, "Cable Crunch", { intent: "new" });
  });

  it("the ghost mints line 1 when the cell has no sub-lines yet", async () => {
    const user = userEvent.setup();
    const onWriteCellLine = vi.fn();
    render(<MesoTable {...baseProps({ onWriteCellLine })} />); // default fixture: lines []
    const ghost = screen.getByTestId("cell-line-new-100");
    await user.type(ghost, "RPE 8");
    await user.keyboard("{Enter}");
    expect(onWriteCellLine).toHaveBeenCalledWith(9, 1, 1, "RPE 8", { intent: "new" });
  });

  it("a blank (or blanked-back) ghost commit creates nothing", async () => {
    const user = userEvent.setup();
    const onWriteCellLine = vi.fn();
    render(<MesoTable {...baseProps({ onWriteCellLine })} />);
    const ghost = screen.getByTestId("cell-line-new-100");
    await user.type(ghost, "x");
    await user.clear(ghost);
    await user.tab();
    expect(onWriteCellLine).not.toHaveBeenCalled();
  });

  it("sub-line and ghost inputs carry line-keyed data-grid-cell (INSIDE nav since 2b)", () => {
    render(<MesoTable {...baseProps({ grid: linesGrid() })} />);
    expect(screen.getByTestId("cell-line-100-1")).toHaveAttribute("data-grid-cell", tableCellDomKey(9, 1, "text", 1));
    expect(screen.getByTestId("cell-line-100-2")).toHaveAttribute("data-grid-cell", tableCellDomKey(9, 1, "text", 2));
    expect(screen.getByTestId("cell-line-new-100")).toHaveAttribute("data-grid-cell", tableCellDomKey(9, 1, "text", 3));
  });

  it("ArrowDown from the prescription steps INTO the stack: line 1, line 2, ghost, in order (D3)", async () => {
    const user = userEvent.setup();
    render(<MesoTable {...baseProps({ grid: linesGrid() })} />);
    await user.click(screen.getByTestId("cell-text-100"));
    await user.keyboard("{ArrowDown}");
    expect(screen.getByTestId("cell-line-100-1")).toHaveFocus();
    await user.keyboard("{ArrowDown}");
    expect(screen.getByTestId("cell-line-100-2")).toHaveFocus();
    await user.keyboard("{ArrowDown}");
    expect(screen.getByTestId("cell-line-new-100")).toHaveFocus();
  });
});

// --- Phase 2b: cell stack copy/paste (the duplicate-forward primitive) ------
describe("cell stack copy/paste", () => {
  const LINES = [
    { id: 5, line: 1, text: "RPE 8" },
    { id: 6, line: 2, text: "slow eccentric" },
  ];

  function linesGrid() {
    return grid({ days: [day({ rows: [row({ cells: { "1": cell({ lines: LINES }) } })] })] });
  }

  function clipboard(text = "") {
    return { getData: vi.fn(() => text), setData: vi.fn() };
  }

  it("copy with a collapsed selection copies the WHOLE stack, newline-joined", () => {
    render(<MesoTable {...baseProps({ grid: linesGrid() })} />);
    const input = screen.getByTestId("cell-text-100") as HTMLInputElement;
    input.setSelectionRange(2, 2);
    const clipboardData = clipboard();
    fireEvent.copy(input, { clipboardData });
    expect(clipboardData.setData).toHaveBeenCalledWith("text/plain", "3 x 5, RPE 8, 100\nRPE 8\nslow eccentric");
  });

  it("copy skips blank (cleared-in-place) sub-lines", () => {
    const CLEARED = grid({
      days: [day({ rows: [row({ cells: { "1": cell({ lines: [{ id: 5, line: 1, text: "" }, { id: 6, line: 2, text: "cue" }] }) } })] })],
    });
    render(<MesoTable {...baseProps({ grid: CLEARED })} />);
    const input = screen.getByTestId("cell-text-100") as HTMLInputElement;
    input.setSelectionRange(0, 0);
    const clipboardData = clipboard();
    fireEvent.copy(input, { clipboardData });
    expect(clipboardData.setData).toHaveBeenCalledWith("text/plain", "3 x 5, RPE 8, 100\ncue");
  });

  it("copy with a REAL text selection stays native (no stack copy)", () => {
    render(<MesoTable {...baseProps({ grid: linesGrid() })} />);
    const input = screen.getByTestId("cell-text-100") as HTMLInputElement;
    input.setSelectionRange(0, 3);
    const clipboardData = clipboard();
    fireEvent.copy(input, { clipboardData });
    expect(clipboardData.setData).not.toHaveBeenCalled();
  });

  it("multi-line paste replaces the stack: line 0 via onPatchCell, sub-lines via onWriteCellLine, longer old lines blanked", () => {
    const onPatchCell = vi.fn();
    const onWriteCellLine = vi.fn();
    render(<MesoTable {...baseProps({ grid: linesGrid(), onPatchCell, onWriteCellLine })} />);
    const input = screen.getByTestId("cell-text-100") as HTMLInputElement;
    fireEvent.paste(input, { clipboardData: clipboard("4 x 6\nRPE 9") });
    expect(onPatchCell).toHaveBeenCalledWith(100, { text: "4 x 6" });
    expect(onWriteCellLine).toHaveBeenCalledWith(9, 1, 1, "RPE 9", { intent: "edit" });
    // Old line 2 ("slow eccentric") is beyond the pasted stack: blanked.
    expect(onWriteCellLine).toHaveBeenCalledWith(9, 1, 2, "", { intent: "edit" });
    expect(input).toHaveValue("4 x 6");
  });

  it("trailing blank pasted lines are dropped, not minted", () => {
    const onPatchCell = vi.fn();
    const onWriteCellLine = vi.fn();
    render(<MesoTable {...baseProps({ onPatchCell, onWriteCellLine })} />); // default fixture: lines []
    const input = screen.getByTestId("cell-text-100") as HTMLInputElement;
    fireEvent.paste(input, { clipboardData: clipboard("4 x 6\n\n") });
    expect(onPatchCell).toHaveBeenCalledWith(100, { text: "4 x 6" });
    expect(onWriteCellLine).not.toHaveBeenCalled();
  });

  it("Escape after a multi-line paste reverts to the pasted head, never past the commit", () => {
    render(<MesoTable {...baseProps({ grid: linesGrid() })} />);
    const input = screen.getByTestId("cell-text-100") as HTMLInputElement;
    input.focus(); // seeds the Escape baseline with the pre-paste text
    fireEvent.paste(input, { clipboardData: clipboard("4 x 6\nRPE 9") });
    expect(input).toHaveValue("4 x 6");
    fireEvent.keyDown(input, { key: "Escape" });
    expect(input).toHaveValue("4 x 6"); // the committed paste IS the baseline now
  });

  it("single-line paste stays native caret insertion (no stack write)", () => {
    const onPatchCell = vi.fn();
    const onWriteCellLine = vi.fn();
    render(<MesoTable {...baseProps({ onPatchCell, onWriteCellLine })} />);
    const input = screen.getByTestId("cell-text-100") as HTMLInputElement;
    fireEvent.paste(input, { clipboardData: clipboard("4 x 6") });
    expect(onPatchCell).not.toHaveBeenCalled();
    expect(onWriteCellLine).not.toHaveBeenCalled();
  });
});

// --- Phase 2a (D2): per-exercise row columns (Tempo / Notes / Rest) --------
// Row attributes off the block-shared ExerciseSlot, matching the source
// spreadsheet layout Exercise | Tempo | weeks… | Notes | Rest — committed
// via onPatchRowColumns (fire-and-forget, like onPatchCell).
describe("row columns (tempo / notes / rest)", () => {
  function colsGrid() {
    return grid({ days: [day({ rows: [row({ tempo: "31X1", rest: "2 min", note: "brace hard" })] })] });
  }

  it("renders the Tempo / Notes / Rest column headers", () => {
    render(<MesoTable {...baseProps()} />);
    expect(screen.getByRole("columnheader", { name: "Tempo" })).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Notes" })).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Rest" })).toBeInTheDocument();
  });

  it("renders the row's tempo/note/rest values", () => {
    render(<MesoTable {...baseProps({ grid: colsGrid() })} />);
    expect(screen.getByTestId("row-tempo-9")).toHaveValue("31X1");
    expect(screen.getByTestId("row-note-9")).toHaveValue("brace hard");
    expect(screen.getByTestId("row-rest-9")).toHaveValue("2 min");
  });

  it("commits a dirtied tempo on blur via onPatchRowColumns(slotId, {tempo})", async () => {
    const user = userEvent.setup();
    const onPatchRowColumns = vi.fn();
    render(<MesoTable {...baseProps({ onPatchRowColumns })} />);
    await user.type(screen.getByTestId("row-tempo-9"), "20X0");
    await user.tab();
    expect(onPatchRowColumns).toHaveBeenCalledWith(9, { tempo: "20X0" });
  });

  it("commits a dirtied note on Enter via onPatchRowColumns(slotId, {note})", async () => {
    const user = userEvent.setup();
    const onPatchRowColumns = vi.fn();
    render(<MesoTable {...baseProps({ onPatchRowColumns })} />);
    await user.type(screen.getByTestId("row-note-9"), "long hip hinge");
    await user.keyboard("{Enter}");
    expect(onPatchRowColumns).toHaveBeenCalledWith(9, { note: "long hip hinge" });
  });

  it("commits a dirtied rest on blur via onPatchRowColumns(slotId, {rest})", async () => {
    const user = userEvent.setup();
    const onPatchRowColumns = vi.fn();
    render(<MesoTable {...baseProps({ onPatchRowColumns })} />);
    await user.type(screen.getByTestId("row-rest-9"), "3 min");
    await user.tab();
    expect(onPatchRowColumns).toHaveBeenCalledWith(9, { rest: "3 min" });
  });

  it("a clean focus+blur is a no-op (dirty gate)", async () => {
    const user = userEvent.setup();
    const onPatchRowColumns = vi.fn();
    render(<MesoTable {...baseProps({ grid: colsGrid(), onPatchRowColumns })} />);
    await user.click(screen.getByTestId("row-tempo-9"));
    await user.tab();
    expect(onPatchRowColumns).not.toHaveBeenCalled();
  });

  it("Escape reverts the draft without committing", async () => {
    const user = userEvent.setup();
    const onPatchRowColumns = vi.fn();
    render(<MesoTable {...baseProps({ grid: colsGrid(), onPatchRowColumns })} />);
    const input = screen.getByTestId("row-tempo-9");
    await user.clear(input);
    await user.type(input, "9999{Escape}");
    expect(input).toHaveValue("31X1");
    await user.tab();
    expect(onPatchRowColumns).not.toHaveBeenCalled();
  });

  it("row-column inputs carry row-sentinel data-grid-cell keys (INSIDE nav since 2b)", () => {
    render(<MesoTable {...baseProps()} />);
    expect(screen.getByTestId("row-tempo-9")).toHaveAttribute("data-grid-cell", tableCellDomKey(9, null, "tempo"));
    expect(screen.getByTestId("row-note-9")).toHaveAttribute("data-grid-cell", tableCellDomKey(9, null, "note"));
    expect(screen.getByTestId("row-rest-9")).toHaveAttribute("data-grid-cell", tableCellDomKey(9, null, "rest"));
  });
});

describe("row rename", () => {
  it("calls onRenameExercise with the exercise_slot_id and new name on blur", async () => {
    const user = userEvent.setup();
    const onRenameExercise = vi.fn();
    render(<MesoTable {...baseProps({ onRenameExercise })} />);
    const nameInput = screen.getByTestId("row-name-9");
    await user.type(nameInput, "!");
    await user.tab();
    expect(onRenameExercise).toHaveBeenCalledWith(9, "Squat!");
  });
});

// --- #608: exercise-name suggestions (combobox on the row-name input) -------
describe("row name suggestions", () => {
  const suggestions = {
    catalog: [
      { id: "cat-1", name: "Back Squat" },
      { id: "cat-2", name: "Squat Jump" },
    ],
    mine: [{ name: "Box Squat", exercise_id: null }],
  };
  function setup(over: Parameters<typeof baseProps>[0] = {}) {
    const props = baseProps({ exerciseSuggestions: suggestions, grid: grid({ days: [day({ rows: [row({ name: "Press", exercise_id: null })] })] }), ...over });
    render(<MesoTable {...props} />);
    return { props, input: screen.getByTestId("row-name-9") as HTMLInputElement };
  }

  it("is a closed combobox until a keystroke edits the value (not on focus)", async () => {
    const user = userEvent.setup();
    const { input } = setup();
    expect(input).toHaveAttribute("role", "combobox");
    expect(input).toHaveAttribute("aria-autocomplete", "list");
    await user.click(input);
    expect(input).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  });

  it("shows options with hints and ARIA wiring as the coach types", async () => {
    const user = userEvent.setup();
    const { input } = setup();
    await user.clear(input);
    await user.type(input, "sq");
    const list = screen.getByRole("listbox");
    expect(input).toHaveAttribute("aria-expanded", "true");
    expect(input).toHaveAttribute("aria-controls", list.id);
    expect(input).not.toHaveAttribute("aria-activedescendant");
    const opts = screen.getAllByRole("option");
    expect(opts.map((o) => o.textContent)).toEqual(["Box Squatyours", "Squat Jumpcatalog", "Back Squatcatalog"]);
    expect(opts.every((o) => o.getAttribute("aria-selected") === "false")).toBe(true);
  });

  it("ArrowDown/ArrowUp move the highlight and do not move grid focus", async () => {
    const user = userEvent.setup();
    const { input } = setup({
      grid: grid({ days: [day({ rows: [row({ name: "Press", exercise_id: null }), row({ exercise_slot_id: 10, name: "Row", cells: { "1": cell({ prescription_id: 101 }) } })] })] }),
    });
    await user.clear(input);
    await user.type(input, "sq");
    await user.keyboard("{ArrowDown}");
    const opts = screen.getAllByRole("option");
    expect(opts[0]).toHaveAttribute("aria-selected", "true");
    expect(input).toHaveAttribute("aria-activedescendant", opts[0]!.id);
    await user.keyboard("{ArrowDown}");
    expect(screen.getAllByRole("option")[1]).toHaveAttribute("aria-selected", "true");
    await user.keyboard("{ArrowUp}");
    expect(screen.getAllByRole("option")[0]).toHaveAttribute("aria-selected", "true");
    expect(input).toHaveFocus();
  });

  it("Shift+ArrowDown is left to the browser (text selection), not the highlight", async () => {
    const user = userEvent.setup();
    const { input } = setup();
    await user.clear(input);
    await user.type(input, "sq");
    await user.keyboard("{Shift>}{ArrowDown}{/Shift}");
    expect(screen.getAllByRole("option").every((o) => o.getAttribute("aria-selected") === "false")).toBe(true);
  });

  it("with the list closed, ArrowDown still moves the grid", async () => {
    const user = userEvent.setup();
    const { input } = setup({
      grid: grid({ days: [day({ rows: [row({ name: "Press", exercise_id: null }), row({ exercise_slot_id: 10, name: "Row", cells: { "1": cell({ prescription_id: 101 }) } })] })] }),
    });
    await user.click(input);
    await user.keyboard("{ArrowDown}");
    expect(input).not.toHaveFocus();
  });

  it("Enter with a highlight picks a catalog item: one call with name + id, stays in the input", async () => {
    const user = userEvent.setup();
    const { props, input } = setup();
    await user.clear(input);
    await user.type(input, "back");
    await user.keyboard("{ArrowDown}{Enter}");
    expect(props.onRenameExercise).toHaveBeenCalledTimes(1);
    expect(props.onRenameExercise).toHaveBeenCalledWith(9, "Back Squat", "cat-1");
    expect(input).toHaveValue("Back Squat");
    expect(input).toHaveFocus();
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    // The blur that follows must not re-commit as a plain (unlinking) rename.
    await user.tab();
    expect(props.onRenameExercise).toHaveBeenCalledTimes(1);
  });

  it("picking one of the coach's own names sends its link explicitly, null included", async () => {
    const user = userEvent.setup();
    const { props, input } = setup();
    await user.clear(input);
    await user.type(input, "box");
    await user.keyboard("{ArrowDown}{Enter}");
    expect(props.onRenameExercise).toHaveBeenCalledWith(9, "Box Squat", null);
  });

  it("Tab with a highlight accepts then moves on", async () => {
    const user = userEvent.setup();
    const { props, input } = setup();
    await user.clear(input);
    await user.type(input, "back");
    await user.keyboard("{ArrowDown}{Tab}");
    expect(props.onRenameExercise).toHaveBeenCalledTimes(1);
    expect(props.onRenameExercise).toHaveBeenCalledWith(9, "Back Squat", "cat-1");
    expect(input).not.toHaveFocus();
  });

  it("Enter with nothing highlighted commits the typed text (2 args) and still navigates", async () => {
    const user = userEvent.setup();
    const { props, input } = setup({
      grid: grid({ days: [day({ rows: [row({ name: "Press", exercise_id: null }), row({ exercise_slot_id: 10, name: "Row", cells: { "1": cell({ prescription_id: 101 }) } })] })] }),
    });
    await user.clear(input);
    await user.type(input, "sq");
    expect(screen.getByRole("listbox")).toBeInTheDocument();
    await user.keyboard("{Enter}");
    expect(props.onRenameExercise).toHaveBeenCalledTimes(1);
    expect((props.onRenameExercise as ReturnType<typeof vi.fn>).mock.calls[0]).toEqual([9, "sq"]);
    expect(input).not.toHaveFocus();
  });

  it("typed rename blur commits with no link arg", async () => {
    const user = userEvent.setup();
    const { props, input } = setup();
    await user.clear(input);
    await user.type(input, "Pause Squat");
    await user.tab();
    expect((props.onRenameExercise as ReturnType<typeof vi.fn>).mock.calls[0]).toEqual([9, "Pause Squat"]);
  });

  it("Escape closes the list only (draft kept); a second Escape reverts", async () => {
    const user = userEvent.setup();
    const { props, input } = setup();
    await user.clear(input);
    await user.type(input, "sq");
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    expect(input).toHaveValue("sq");
    expect(input).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(input).toHaveValue("Press");
    expect(props.onRenameExercise).not.toHaveBeenCalled();
  });

  it("clicking an option picks it without a blur-commit first", async () => {
    const user = userEvent.setup();
    const { props, input } = setup();
    await user.clear(input);
    await user.type(input, "sq");
    await user.click(screen.getByRole("option", { name: /Back Squat/ }));
    expect(props.onRenameExercise).toHaveBeenCalledTimes(1);
    expect(props.onRenameExercise).toHaveBeenCalledWith(9, "Back Squat", "cat-1");
  });

  it("blur closes the list", async () => {
    const user = userEvent.setup();
    const { input } = setup();
    await user.clear(input);
    await user.type(input, "sq");
    await user.tab();
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  });

  it("suggests names already in the grid (typed this session) under 'yours'", async () => {
    const user = userEvent.setup();
    setup({
      exerciseSuggestions: undefined,
      grid: grid({ days: [day({ rows: [row({ name: "Zercher Squat", exercise_id: null }), row({ exercise_slot_id: 10, name: "", cells: { "1": cell({ prescription_id: 101 }) } })] })] }),
    });
    const input = screen.getByTestId("row-name-10");
    await user.type(input, "zer");
    expect(screen.getByRole("option")).toHaveTextContent("Zercher Squatyours");
  });

  it("works from the placeholder row (empty value)", async () => {
    const user = userEvent.setup();
    const { input } = setup({ grid: grid({ days: [day({ rows: [row({ name: "New exercise", exercise_id: null })] })] }) });
    expect(input).toHaveValue("");
    await user.type(input, "back");
    expect(screen.getByRole("listbox")).toBeInTheDocument();
  });
});

// --- Issue #455 phase A2.5: menu-based cross-day move (row-name column,
// 2nd line, alongside the A3 %1RM badge) --------------------------------
describe("remove exercise (arm -> confirm)", () => {
  it("arms then confirms, calling onRemoveExercise", async () => {
    const user = userEvent.setup();
    const onRemoveExercise = vi.fn();
    render(<MesoTable {...baseProps({ onRemoveExercise })} />);
    await user.click(screen.getByTestId("remove-exercise-9"));
    await user.click(screen.getByTestId("confirm-remove-exercise-9"));
    expect(onRemoveExercise).toHaveBeenCalledWith(9);
  });

  it("cancel disarms without calling onRemoveExercise", async () => {
    const user = userEvent.setup();
    const onRemoveExercise = vi.fn();
    render(<MesoTable {...baseProps({ onRemoveExercise })} />);
    await user.click(screen.getByTestId("remove-exercise-9"));
    await user.click(screen.getByTestId("cancel-remove-exercise-9"));
    expect(onRemoveExercise).not.toHaveBeenCalled();
    expect(screen.getByTestId("remove-exercise-9")).toBeInTheDocument();
  });
});

describe("remove day (arm -> confirm)", () => {
  it("arms then confirms, calling onRemoveDay with the day", async () => {
    const user = userEvent.setup();
    const onRemoveDay = vi.fn();
    render(<MesoTable {...baseProps({ onRemoveDay })} />);
    await user.click(screen.getByTestId("remove-day-1"));
    await user.click(screen.getByTestId("confirm-remove-day-1"));
    expect(onRemoveDay).toHaveBeenCalledWith(expect.objectContaining({ session_slot_id: 1 }));
  });
});

describe("weeks: remove (arm -> confirm)", () => {
  it("remove-week arms then confirms, calling onRemoveWeek", async () => {
    const user = userEvent.setup();
    const onRemoveWeek = vi.fn();
    render(
      <MesoTable
        {...baseProps({
          grid: grid({ weeks: [week({ id: 1 }), week({ id: 2, label: "Wk 2" })] }),
          onRemoveWeek,
        })}
      />,
    );
    await user.click(screen.getByTestId("remove-week-2"));
    await user.click(screen.getByTestId("confirm-remove-week-2"));
    expect(onRemoveWeek).toHaveBeenCalledWith(2);
  });

  // Programs are date-less and carry no "current week" pointer
  // (docs/meso/remove-current-week-plan.md) — there is no exempt week
  // anymore; every live week's pill offers remove (the backend's own
  // last-live-week guard, not this component, is what stops the final one).
  it("offers remove-week for every week, including the first", () => {
    render(<MesoTable {...baseProps({ grid: grid({ weeks: [week({ id: 1 })] }) })} />);
    expect(screen.getByTestId("remove-week-1")).toBeInTheDocument();
  });

  // designer-simplify: a week spans every day, so its lifecycle controls live
  // ONCE in the mesocycle-level WeekManagerStrip above the day tables — never
  // inside a day. The week LABEL column still appears per day (so the grid
  // stays column-aligned), but it carries no controls.
  it("renders the week remove control once (in the week strip), not in any day-table", () => {
    render(
      <MesoTable
        {...baseProps({
          grid: grid({
            weeks: [week({ id: 1 }), week({ id: 2, label: "Wk 2" })],
            days: [day({ session_slot_id: 1, name: "Lower" }), day({ session_slot_id: 2, name: "Upper" })],
          }),
        })}
      />,
    );
    // both day tables render, and each still shows the Wk 2 label column…
    expect(screen.getByTestId("meso-day-table-1")).toBeInTheDocument();
    expect(screen.getByTestId("meso-day-table-2")).toBeInTheDocument();
    expect(screen.getAllByTestId("week-col-2")).toHaveLength(2);
    // …but the control appears exactly once, in the strip's week pill.
    expect(screen.getAllByTestId("remove-week-2")).toHaveLength(1);
    const pill = screen.getByTestId("week-pill-2");
    expect(pill).toContainElement(screen.getByTestId("remove-week-2"));
  });
});

describe("add affordances", () => {
  it("calls onAddExercise with the day, onAddDay, and onAddWeek", async () => {
    const user = userEvent.setup();
    const onAddExercise = vi.fn();
    const onAddDay = vi.fn();
    const onAddWeek = vi.fn();
    render(<MesoTable {...baseProps({ onAddExercise, onAddDay, onAddWeek })} />);
    await user.click(screen.getByTestId("add-exercise-1"));
    expect(onAddExercise).toHaveBeenCalledWith(expect.objectContaining({ session_slot_id: 1 }));
    await user.click(screen.getByTestId("add-day"));
    expect(onAddDay).toHaveBeenCalledTimes(1);
    await user.click(screen.getByTestId("add-week"));
    expect(onAddWeek).toHaveBeenCalledTimes(1);
  });

  it("focuses the new row's exercise name after add resolves", async () => {
    const user = userEvent.setup();

    function AddHarness() {
      const [currentGrid, setCurrentGrid] = useState(grid());
      return (
        <MesoTable
          {...baseProps({
            grid: currentGrid,
            onAddExercise: async (targetDay) => {
              setCurrentGrid((current) => ({
                ...current,
                days: current.days.map((candidate) =>
                  candidate.session_slot_id === targetDay.session_slot_id
                    ? {
                        ...candidate,
                        rows: [
                          ...candidate.rows,
                          row({
                            exercise_slot_id: 20,
                            name: "New exercise",
                            cells: { "1": cell({ prescription_id: 200 }) },
                          }),
                        ],
                      }
                    : candidate,
                ),
              }));
            },
          })}
        />
      );
    }

    render(<AddHarness />);
    await user.click(screen.getByTestId("add-exercise-1"));
    await waitFor(() => expect(screen.getByTestId("row-name-20")).toHaveFocus());
  });

  it("does not move focus when add resolves without a new row", async () => {
    const user = userEvent.setup();
    const unchanged = grid();
    const view = render(<MesoTable {...baseProps({ grid: unchanged, onAddExercise: async () => {} })} />);
    const addButton = screen.getByTestId("add-exercise-1");

    await user.click(addButton);
    view.rerender(<MesoTable {...baseProps({ grid: { ...unchanged }, onAddExercise: async () => {} })} />);

    await waitFor(() => expect(addButton).toHaveFocus());
    expect(screen.getByTestId("row-name-9")).not.toHaveFocus();
  });
});

// --- designer-simplify: the per-cell Skip/Fill button cluster (CellActions)
// is GONE — it grew the <td> on :focus-within (confusing layout shift at
// exercises × weeks cardinality). A "skip" is now typed text on a sub-line
// (parse_prescription classifies skip/skipped/-/— — parsing.py); the table
// can no longer CREATE a skipped cell from the UI, only clear one via the
// skipped branch's "Unskip" button (kept as-is). Fill-across-weeks moved to
// a keybinding, Ctrl/Cmd+Enter, on GridCellEditor's wrapping div.
// `id` = prescription_id, `slotId` = session_slot_id, `weekId` = week id.

describe("skip / unskip", () => {
  it("renders no cell-skip-* or cell-fill-* controls on a non-skipped cell (CellActions removed)", () => {
    render(<MesoTable {...baseProps()} />);
    expect(screen.queryByTestId("cell-skip-100")).not.toBeInTheDocument();
    expect(screen.queryByTestId("cell-fill-100")).not.toBeInTheDocument();
    expect(screen.queryByTestId("cell-fill-confirm-100")).not.toBeInTheDocument();
    expect(screen.queryByTestId("cell-fill-cancel-100")).not.toBeInTheDocument();
  });

  it("clicking unskip on a skipped cell calls onSkipCell(id, false)", async () => {
    const user = userEvent.setup();
    const onSkipCell = vi.fn();
    render(
      <MesoTable
        {...baseProps({
          grid: grid({ days: [day({ rows: [row({ cells: { "1": cell({ skipped: true }) } })] })] }),
          onSkipCell,
        })}
      />,
    );
    expect(screen.getByTestId("cell-skipped-100")).toHaveTextContent("—");
    await user.click(screen.getByTestId("cell-unskip-100"));
    expect(onSkipCell).toHaveBeenCalledWith(100, false);
  });
});

describe("fill across weeks (Ctrl/Cmd+Enter keybinding)", () => {
  it("Ctrl+Enter inside the prescription input calls onFillAcrossWeeks(id)", () => {
    const onFillAcrossWeeks = vi.fn();
    render(<MesoTable {...baseProps({ onFillAcrossWeeks })} />);
    fireEvent.keyDown(screen.getByTestId("cell-text-100"), { key: "Enter", ctrlKey: true });
    expect(onFillAcrossWeeks).toHaveBeenCalledWith(100);
  });

  it("Cmd+Enter (metaKey) also calls onFillAcrossWeeks(id)", () => {
    const onFillAcrossWeeks = vi.fn();
    render(<MesoTable {...baseProps({ onFillAcrossWeeks })} />);
    fireEvent.keyDown(screen.getByTestId("cell-text-100"), { key: "Enter", metaKey: true });
    expect(onFillAcrossWeeks).toHaveBeenCalledWith(100);
  });

  it("does nothing when busy", () => {
    const onFillAcrossWeeks = vi.fn();
    render(<MesoTable {...baseProps({ busy: true, onFillAcrossWeeks })} />);
    fireEvent.keyDown(screen.getByTestId("cell-text-100"), { key: "Enter", ctrlKey: true });
    expect(onFillAcrossWeeks).not.toHaveBeenCalled();
  });

  it("a plain Enter (no modifier) does not fill — that is commit-and-move-down", () => {
    const onFillAcrossWeeks = vi.fn();
    render(<MesoTable {...baseProps({ onFillAcrossWeeks })} />);
    fireEvent.keyDown(screen.getByTestId("cell-text-100"), { key: "Enter" });
    expect(onFillAcrossWeeks).not.toHaveBeenCalled();
  });

  it("bubbles from a sub-line/ghost input up to the cell editor's handler", () => {
    const onFillAcrossWeeks = vi.fn();
    const LINES_GRID = grid({ days: [day({ rows: [row({ cells: { "1": cell({ lines: [{ id: 5, line: 1, text: "RPE 8" }] }) } })] })] });
    render(<MesoTable {...baseProps({ grid: LINES_GRID, onFillAcrossWeeks })} />);
    fireEvent.keyDown(screen.getByTestId("cell-line-new-100"), { key: "Enter", ctrlKey: true });
    expect(onFillAcrossWeeks).toHaveBeenCalledWith(100);
  });

  // The retired Fill BUTTON committed the draft implicitly (clicking it blurred
  // the input). A keybinding fires with focus still in the cell, so without an
  // explicit commit the server would copy the stale stored stack to the other
  // weeks and the refetch would clobber the in-progress edit.
  it("commits an uncommitted prescription draft BEFORE dispatching the fill", () => {
    const onPatchCell = vi.fn();
    const onFillAcrossWeeks = vi.fn();
    render(<MesoTable {...baseProps({ onPatchCell, onFillAcrossWeeks })} />);
    const input = screen.getByTestId("cell-text-100");
    input.focus();
    fireEvent.change(input, { target: { value: "5 x 5" } });
    expect(onPatchCell).not.toHaveBeenCalled(); // still an uncommitted draft

    fireEvent.keyDown(input, { key: "Enter", ctrlKey: true });

    expect(onPatchCell).toHaveBeenCalledWith(100, { text: "5 x 5" });
    expect(onFillAcrossWeeks).toHaveBeenCalledWith(100);
    expect(onPatchCell.mock.invocationCallOrder[0]!).toBeLessThan(onFillAcrossWeeks.mock.invocationCallOrder[0]!);
    expect(document.activeElement).toBe(input); // anchor restored
  });

  it("commits an uncommitted SUB-LINE draft before dispatching the fill", () => {
    const onWriteCellLine = vi.fn();
    const onFillAcrossWeeks = vi.fn();
    const LINES_GRID = grid({ days: [day({ rows: [row({ cells: { "1": cell({ lines: [{ id: 5, line: 1, text: "RPE 8" }] }) } })] })] });
    render(<MesoTable {...baseProps({ grid: LINES_GRID, onWriteCellLine, onFillAcrossWeeks })} />);
    const line = screen.getByTestId("cell-line-100-1");
    line.focus();
    fireEvent.change(line, { target: { value: "RPE 9" } });
    expect(onWriteCellLine).not.toHaveBeenCalled();

    fireEvent.keyDown(line, { key: "Enter", ctrlKey: true });

    expect(onWriteCellLine).toHaveBeenCalledWith(9, 1, 1, "RPE 9", { intent: "edit" });
    expect(onWriteCellLine.mock.invocationCallOrder[0]!).toBeLessThan(onFillAcrossWeeks.mock.invocationCallOrder[0]!);
  });

  it("modified Ctrl/Cmd+Enter (Shift or Alt) does NOT fill", () => {
    const onFillAcrossWeeks = vi.fn();
    render(<MesoTable {...baseProps({ onFillAcrossWeeks })} />);
    // Kept as one unambiguous chord, so a modified variant never mutates
    // data by accident — the reason Ctrl/Cmd+R was abandoned in the first
    // place (it shadowed the browser's reload and hard-refresh).
    fireEvent.keyDown(screen.getByTestId("cell-text-100"), { key: "Enter", ctrlKey: true, shiftKey: true });
    fireEvent.keyDown(screen.getByTestId("cell-text-100"), { key: "Enter", metaKey: true, shiftKey: true });
    fireEvent.keyDown(screen.getByTestId("cell-text-100"), { key: "Enter", ctrlKey: true, altKey: true });
    expect(onFillAcrossWeeks).not.toHaveBeenCalled();
  });

  // Fill has no per-cell control anymore, so the keybinding would be
  // undiscoverable without this. ONE hint per page (the week strip), not one
  // per cell — reintroducing per-cell chrome is the thing this work removed.
  it("advertises the keybinding once, in the week strip", () => {
    render(
      <MesoTable
        {...baseProps({ grid: grid({ weeks: [week({ id: 1, label: "Wk 1" }), week({ id: 2, label: "Wk 2" })] }) })}
      />,
    );
    const hints = screen.getAllByTestId("week-strip-fill-hint");
    expect(hints).toHaveLength(1);
    expect(hints[0]).toHaveTextContent("Ctrl/⌘+Enter fills a cell across all weeks");
  });
});

describe("add exercise this week", () => {
  it("toggling the week picker and clicking a week calls onAddExerciseThisWeek(day, weekId)", async () => {
    const user = userEvent.setup();
    const onAddExerciseThisWeek = vi.fn();
    const targetDay = day({ session_slot_id: 1 });
    render(
      <MesoTable
        {...baseProps({
          grid: grid({
            weeks: [week({ id: 1 }), week({ id: 2, label: "Wk 2" })],
            days: [targetDay],
          }),
          onAddExerciseThisWeek,
        })}
      />,
    );
    expect(screen.queryByTestId("add-this-week-1-2")).not.toBeInTheDocument();
    await user.click(screen.getByTestId("add-this-week-1"));
    await user.click(screen.getByTestId("add-this-week-1-2"));
    expect(onAddExerciseThisWeek).toHaveBeenCalledWith(expect.objectContaining({ session_slot_id: 1 }), 2);
  });
});

// --- Issue #455 phase A1: keyboard grid navigation ------------------------
// useTableNav (../hooks/useTableNav) is instantiated ONCE inside MesoTable —
// GridCellEditor/RowNameEditor are module-private, so there's no externally
// injectable gridNav prop and no INERT fallback to test; every spec here
// renders the real table and drives real keyboard events through RTL,
// mirroring WeekGrid.test.tsx's "Phase 3" block (the one-week precedent).
//
// Phase 2a: the per-week editable surface is ONE freeform "text" input.
// Phase 2b widened the axes to the full sheet: horizontally name → tempo →
// week 1 text → week 2 text → notes → rest (Tab-walkable), vertically each
// cell's sub-line stack (existing lines + the trailing ghost) before the
// next row; Enter = commit + move down, appending a row at a day's last
// stop via onAddExercise.
//
// Fixture: day 1 (session_slot_id 1) has row 9 "Box Squat" (cells 900/901)
// and row 10 "RDL" (cells 1000/1001); day 2 (session_slot_id 2) has row 11
// "Bench" (cells 1100/1101). Two weeks (id 1 "Wk 1", id 2 "Wk 2") so
// ArrowRight/Left week-crossing is exercisable directly.
const NAV_GRID: MesoGrid = grid({
  weeks: [week({ id: 1, label: "Wk 1" }), week({ id: 2, label: "Wk 2" })],
  days: [
    day({
      session_slot_id: 1,
      name: "Lower",
      rows: [
        row({
          exercise_slot_id: 9,
          name: "Box Squat",
          cells: { "1": cell({ prescription_id: 900 }), "2": cell({ prescription_id: 901 }) },
        }),
        row({
          exercise_slot_id: 10,
          name: "RDL",
          cells: { "1": cell({ prescription_id: 1000 }), "2": cell({ prescription_id: 1001 }) },
        }),
      ],
    }),
    day({
      session_slot_id: 2,
      name: "Upper",
      rows: [
        row({
          exercise_slot_id: 11,
          name: "Bench",
          cells: { "1": cell({ prescription_id: 1100 }), "2": cell({ prescription_id: 1101 }) },
        }),
      ],
    }),
  ],
});

type StatefulGridHarnessProps = Partial<Pick<Parameters<typeof MesoTable>[0], "onPatchCell" | "onRenameExercise">>;

function StatefulGridHarness({ onPatchCell = vi.fn(), onRenameExercise = vi.fn() }: StatefulGridHarnessProps) {
  const [currentGrid, setCurrentGrid] = useState(NAV_GRID);

  return (
    <MesoTable
      {...baseProps({
        grid: currentGrid,
        onPatchCell: (cellId, patch) => {
          onPatchCell(cellId, patch);
          setCurrentGrid((previous) => ({
            ...previous,
            days: previous.days.map((currentDay) => ({
              ...currentDay,
              rows: currentDay.rows.map((currentRow) => ({
                ...currentRow,
                cells: Object.fromEntries(
                  Object.entries(currentRow.cells).map(([weekId, currentCell]) => [
                    weekId,
                    currentCell.prescription_id === cellId ? { ...currentCell, ...patch } : currentCell,
                  ]),
                ),
              })),
            })),
          }));
        },
        onRenameExercise: (exerciseSlotId, name) => {
          onRenameExercise(exerciseSlotId, name);
          setCurrentGrid((previous) => ({
            ...previous,
            days: previous.days.map((currentDay) => ({
              ...currentDay,
              rows: currentDay.rows.map((currentRow) =>
                currentRow.exercise_slot_id === exerciseSlotId ? { ...currentRow, name } : currentRow,
              ),
            })),
          }));
        },
      })}
    />
  );
}

describe("pointer focus transfer (issue #597)", () => {
  it("does not restore focus to the source while a pointer-driven focus change is in flight", () => {
    render(<StatefulGridHarness />);
    const source = screen.getByTestId("cell-text-900") as HTMLInputElement;
    const target = screen.getByTestId("cell-text-901") as HTMLInputElement;

    act(() => source.focus());
    fireEvent.change(source, { target: { value: "5 x 5" } });
    const sourceFocus = vi.spyOn(source, "focus");

    fireEvent.pointerDown(target);
    fireEvent.mouseDown(target);
    fireEvent.blur(source);

    expect(sourceFocus).not.toHaveBeenCalled();
    fireEvent.pointerUp(target);
  });

  // A tap's focus rides the COMPATIBILITY mousedown, which the browser fires
  // AFTER pointerup — so a guard armed only on pointerdown is already
  // disarmed by the time the transfer runs, and #597 stays live on every
  // touchscreen wide enough to get the real editor (the designer only falls
  // back to its phone message under 900px).
  it("does not restore focus to the source across a TAP, whose focus rides the compatibility mousedown", () => {
    render(<StatefulGridHarness />);
    const source = screen.getByTestId("cell-text-900") as HTMLInputElement;
    const target = screen.getByTestId("cell-text-901") as HTMLInputElement;

    act(() => source.focus());
    fireEvent.change(source, { target: { value: "5 x 5" } });
    const sourceFocus = vi.spyOn(source, "focus");

    fireEvent.pointerDown(target);
    fireEvent.pointerUp(target); // touch releases BEFORE the compat mousedown
    fireEvent.mouseDown(target);
    fireEvent.blur(source);

    expect(sourceFocus).not.toHaveBeenCalled();
    fireEvent.mouseUp(target);
  });

  it("commits the source edit and lets the clicked target receive the next edit", async () => {
    const user = userEvent.setup();
    const onPatchCell = vi.fn();
    const onRenameExercise = vi.fn();
    render(<StatefulGridHarness onPatchCell={onPatchCell} onRenameExercise={onRenameExercise} />);
    const source = screen.getByTestId("cell-text-900") as HTMLInputElement;
    const target = screen.getByTestId("row-name-9") as HTMLInputElement;

    await user.click(source);
    await user.clear(source);
    await user.type(source, "5 x 5");
    await user.click(target);

    expect(target).toHaveFocus();
    await user.clear(target);
    await user.type(target, "Front Squat");
    await user.tab();

    expect(source).toHaveValue("5 x 5");
    expect(target).toHaveValue("Front Squat");
    expect(onPatchCell).toHaveBeenCalledWith(900, { text: "5 x 5" });
    expect(onRenameExercise).toHaveBeenCalledWith(9, "Front Squat");
  });
});

describe("keyboard grid navigation", () => {
  describe("data-grid-cell + aria-label", () => {
    it("stamps data-grid-cell on every text input and the row-name input, keyed by (rowId, weekId, field)", () => {
      render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      expect(screen.getByTestId("row-name-9")).toHaveAttribute("data-grid-cell", tableCellDomKey(9, null, "name"));
      expect(screen.getByTestId("cell-text-900")).toHaveAttribute("data-grid-cell", tableCellDomKey(9, 1, "text"));
      expect(screen.getByTestId("cell-text-901")).toHaveAttribute("data-grid-cell", tableCellDomKey(9, 2, "text"));
      expect(screen.getByTestId("cell-text-1100")).toHaveAttribute("data-grid-cell", tableCellDomKey(11, 1, "text"));
    });

    it("gives every text input an aria-label reflecting row/week, and the name input its own", () => {
      render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      expect(screen.getByTestId("cell-text-900")).toHaveAttribute("aria-label", tableCellAriaLabel("Box Squat", "Wk 1", "text"));
      expect(screen.getByTestId("cell-text-901")).toHaveAttribute("aria-label", tableCellAriaLabel("Box Squat", "Wk 2", "text"));
      expect(screen.getByTestId("row-name-9")).toHaveAttribute("aria-label", tableCellAriaLabel("Box Squat", null, "name"));
    });
  });

  describe("roving tabindex", () => {
    it("exactly one cell (the table's first: row-name) is tabbable on initial render", () => {
      render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      expect(screen.getByTestId("row-name-9")).toHaveAttribute("tabindex", "0");
      expect(screen.getByTestId("cell-text-900")).toHaveAttribute("tabindex", "-1");
      expect(screen.getByTestId("row-name-10")).toHaveAttribute("tabindex", "-1");
      expect(screen.getByTestId("row-name-11")).toHaveAttribute("tabindex", "-1");
    });

    it("focusing another cell moves the roving tabIndex to it", async () => {
      const user = userEvent.setup();
      render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      await user.click(screen.getByTestId("cell-text-1000"));
      expect(screen.getByTestId("cell-text-1000")).toHaveAttribute("tabindex", "0");
      expect(screen.getByTestId("row-name-9")).toHaveAttribute("tabindex", "-1");
    });

    it("roving tabIndex spans multiple day-tables as ONE grid", async () => {
      const user = userEvent.setup();
      render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      await user.click(screen.getByTestId("cell-text-1000")); // day 1's last row
      await user.keyboard("{ArrowDown}{ArrowDown}"); // through the ghost, into day 2
      expect(screen.getByTestId("cell-text-1100")).toHaveFocus(); // day 2's row
      expect(screen.getByTestId("cell-text-1100")).toHaveAttribute("tabindex", "0");
    });
  });

  describe("ArrowDown / ArrowUp navigate the stack, then rows, across day-table boundaries", () => {
    it("ArrowDown from a prescription steps into its ghost, then the next row's cell", async () => {
      const user = userEvent.setup();
      render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      await user.click(screen.getByTestId("cell-text-900"));
      await user.keyboard("{ArrowDown}");
      expect(screen.getByTestId("cell-line-new-900")).toHaveFocus(); // the ghost is a real stop (D3)
      await user.keyboard("{ArrowDown}");
      expect(screen.getByTestId("cell-text-1000")).toHaveFocus();
    });

    it("ArrowDown crosses a day-table boundary (last stop of day 1 -> first row of day 2)", async () => {
      const user = userEvent.setup();
      render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      await user.click(screen.getByTestId("cell-text-1001"));
      await user.keyboard("{ArrowDown}{ArrowDown}");
      expect(screen.getByTestId("cell-text-1101")).toHaveFocus();
    });

    it("ArrowUp mirrors ArrowDown, crossing day boundaries upward onto the previous row's last stop", async () => {
      const user = userEvent.setup();
      render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      await user.click(screen.getByTestId("cell-text-1100"));
      await user.keyboard("{ArrowUp}");
      expect(screen.getByTestId("cell-line-new-1000")).toHaveFocus(); // row 10's ghost
      await user.keyboard("{ArrowUp}");
      expect(screen.getByTestId("cell-text-1000")).toHaveFocus();
    });
  });

  describe("ArrowRight / ArrowLeft move cells only at caret extremes, crossing weeks and the name column", () => {
    it("ArrowRight at the end of the text moves to the next week's cell", () => {
      render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      const textInput = screen.getByTestId("cell-text-900") as HTMLInputElement;
      textInput.focus();
      textInput.setSelectionRange(textInput.value.length, textInput.value.length);
      fireEvent.keyDown(textInput, { key: "ArrowRight" });
      expect(screen.getByTestId("cell-text-901")).toHaveFocus();
    });

    it("ArrowLeft at the start of the text moves back to the previous week's cell", () => {
      render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      const textInput = screen.getByTestId("cell-text-901") as HTMLInputElement;
      textInput.focus();
      textInput.setSelectionRange(0, 0);
      fireEvent.keyDown(textInput, { key: "ArrowLeft" });
      expect(screen.getByTestId("cell-text-900")).toHaveFocus();
    });

    it("ArrowRight at the end of the name column moves into the TEMPO column (the sheet's order)", () => {
      render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      const nameInput = screen.getByTestId("row-name-9") as HTMLInputElement;
      nameInput.focus();
      nameInput.setSelectionRange(nameInput.value.length, nameInput.value.length);
      fireEvent.keyDown(nameInput, { key: "ArrowRight" });
      expect(screen.getByTestId("row-tempo-9")).toHaveFocus();
    });

    it("ArrowRight at the end of the tempo column moves into week 1's text cell", () => {
      render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      const tempoInput = screen.getByTestId("row-tempo-9") as HTMLInputElement;
      tempoInput.focus();
      tempoInput.setSelectionRange(tempoInput.value.length, tempoInput.value.length);
      fireEvent.keyDown(tempoInput, { key: "ArrowRight" });
      expect(screen.getByTestId("cell-text-900")).toHaveFocus();
    });

    it("ArrowRight at the end of the LAST week's cell moves into the notes column", () => {
      render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      const textInput = screen.getByTestId("cell-text-901") as HTMLInputElement;
      textInput.focus();
      textInput.setSelectionRange(textInput.value.length, textInput.value.length);
      fireEvent.keyDown(textInput, { key: "ArrowRight" });
      expect(screen.getByTestId("row-note-9")).toHaveFocus();
    });

    it("ArrowLeft at the start of week 1's text cell moves back to the tempo column", () => {
      render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      const textInput = screen.getByTestId("cell-text-900") as HTMLInputElement;
      textInput.focus();
      textInput.setSelectionRange(0, 0);
      fireEvent.keyDown(textInput, { key: "ArrowLeft" });
      expect(screen.getByTestId("row-tempo-9")).toHaveFocus();
    });
  });

  describe("Tab walks the row unconditionally, wrapping between rows (Phase 2b)", () => {
    it("Tab moves name -> tempo even with the caret mid-text", async () => {
      const user = userEvent.setup();
      render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      const nameInput = screen.getByTestId("row-name-9") as HTMLInputElement;
      await user.click(nameInput);
      nameInput.setSelectionRange(1, 1);
      await user.tab();
      expect(screen.getByTestId("row-tempo-9")).toHaveFocus();
    });

    it("Tab at the rest column wraps to the next row's name", async () => {
      const user = userEvent.setup();
      render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      await user.click(screen.getByTestId("row-rest-9"));
      await user.tab();
      expect(screen.getByTestId("row-name-10")).toHaveFocus();
    });

    it("Shift+Tab at the name column wraps back to the previous row's rest", async () => {
      const user = userEvent.setup();
      render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      await user.click(screen.getByTestId("row-name-10"));
      await user.tab({ shift: true });
      expect(screen.getByTestId("row-rest-9")).toHaveFocus();
    });
  });

  describe("Enter-adds-row (integrated)", () => {
    it("Enter at a day's last stop calls onAddExercise with that day (row has content)", async () => {
      const user = userEvent.setup();
      const onAddExercise = vi.fn();
      render(<MesoTable {...baseProps({ grid: NAV_GRID, onAddExercise })} />);
      // Row 10's name is day 1's last vertical stop of the name column.
      await user.click(screen.getByTestId("row-name-10"));
      await user.keyboard("{Enter}");
      expect(onAddExercise).toHaveBeenCalledTimes(1);
      expect(onAddExercise.mock.calls[0]![0].session_slot_id).toBe(1);
    });

    it("Enter mid-day moves down instead of appending", async () => {
      const user = userEvent.setup();
      const onAddExercise = vi.fn();
      render(<MesoTable {...baseProps({ grid: NAV_GRID, onAddExercise })} />);
      await user.click(screen.getByTestId("row-name-9"));
      await user.keyboard("{Enter}");
      expect(onAddExercise).not.toHaveBeenCalled();
      expect(screen.getByTestId("row-name-10")).toHaveFocus();
    });

    it("Enter at the last stop of a fully blank row does NOT append (the guard), and busy blocks the verb", async () => {
      const user = userEvent.setup();
      const onAddExercise = vi.fn();
      const BLANK_GRID = grid({
        weeks: NAV_GRID.weeks,
        days: [
          day({
            session_slot_id: 1,
            rows: [
              row({
                exercise_slot_id: 9,
                name: "",
                cells: { "1": cell({ prescription_id: 900, text: "" }), "2": cell({ prescription_id: 901, text: "" }) },
              }),
            ],
          }),
        ],
      });
      render(<MesoTable {...baseProps({ grid: BLANK_GRID, onAddExercise })} />);
      await user.click(screen.getByTestId("row-name-9"));
      await user.keyboard("{Enter}");
      expect(onAddExercise).not.toHaveBeenCalled();
    });
  });

  describe("Enter commits / Escape reverts (integrated)", () => {
    it("Enter commits only when the cell is dirty, and moves down to the next stop (the ghost)", async () => {
      const user = userEvent.setup();
      const onPatchCell = vi.fn();
      render(<MesoTable {...baseProps({ grid: NAV_GRID, onPatchCell })} />);
      const textInput = screen.getByTestId("cell-text-900");
      await user.click(textInput);
      await user.keyboard("{Enter}"); // clean cell: no commit (existing dirty gate) — still moves
      expect(onPatchCell).not.toHaveBeenCalled();
      expect(screen.getByTestId("cell-line-new-900")).toHaveFocus();
      await user.clear(textInput); // refocuses the prescription input
      await user.type(textInput, "4 x 6");
      await user.keyboard("{Enter}");
      expect(onPatchCell).toHaveBeenCalledWith(900, { text: "4 x 6" });
      expect(onPatchCell).toHaveBeenCalledTimes(1);
      expect(screen.getByTestId("cell-line-new-900")).toHaveFocus(); // spreadsheet Enter: down one stop
    });

    it("Escape reverts only the focused cell's draft, leaving a different dirty cell untouched", () => {
      // fireEvent.change without a prior real .focus() dirties week 2's cell
      // without giving it real DOM focus, so focusing week 1's next doesn't
      // trigger a real blur-commit of week 2 and contaminate the assertion.
      const onPatchCell = vi.fn();
      render(<MesoTable {...baseProps({ grid: NAV_GRID, onPatchCell })} />);
      const w1Input = screen.getByTestId("cell-text-900") as HTMLInputElement;
      const w2Input = screen.getByTestId("cell-text-901") as HTMLInputElement;

      fireEvent.change(w2Input, { target: { value: "5 x 5" } });

      w1Input.focus();
      fireEvent.change(w1Input, { target: { value: "9 x 9" } });
      fireEvent.keyDown(w1Input, { key: "Escape" });

      expect(w1Input).toHaveValue("3 x 5, RPE 8, 100"); // reverted to the original cell value
      expect(w2Input).toHaveValue("5 x 5"); // untouched dirty draft survives

      fireEvent.blur(w2Input); // commits whatever's still dirty on that cell
      expect(onPatchCell).toHaveBeenCalledWith(901, { text: "5 x 5" });
      expect(onPatchCell).not.toHaveBeenCalledWith(900, expect.anything());
    });

    it("Escape reverts, parks focus on the cell (#653), and suppresses its next blur-commit", () => {
      const onPatchCell = vi.fn();
      render(<MesoTable {...baseProps({ grid: NAV_GRID, onPatchCell })} />);
      const textInput = screen.getByTestId("cell-text-900") as HTMLInputElement;
      textInput.focus();
      fireEvent.change(textInput, { target: { value: "9 x 9" } });
      fireEvent.keyDown(textInput, { key: "Escape" });
      expect(textInput).toHaveValue("3 x 5, RPE 8, 100");
      expect(textInput.closest("td")).toHaveFocus();
      fireEvent.blur(textInput);
      expect(onPatchCell).not.toHaveBeenCalled();
    });
  });

  describe("data-grid-restore integration", () => {
    it("refocuses the replacement cell after a fresh grid identity from a data-grid-restore control (+ Add week)", () => {
      const { rerender } = render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      const textInput = screen.getByTestId("cell-text-900") as HTMLInputElement;
      textInput.focus();

      // Simulates the coach clicking a data-grid-restore control (+ Add week;
      // Undo/Redo now live in the top bar but carry the same marker) — real DOM
      // focus moves to the button before the grid re-renders, and the marker
      // lets useTableNav refocus the grid's replacement cell.
      const restoreControl = screen.getByTestId("add-week") as HTMLButtonElement;
      restoreControl.focus();

      const NEXT_GRID = grid({ weeks: NAV_GRID.weeks, days: NAV_GRID.days });
      rerender(<MesoTable {...baseProps({ grid: NEXT_GRID })} />);

      expect(screen.getByTestId("cell-text-900")).toHaveFocus();
    });

    it("focusing an unmarked control (the row drag handle) across a grid identity change does NOT steal focus", () => {
      const { rerender } = render(<MesoTable {...baseProps({ grid: NAV_GRID })} />);
      const textInput = screen.getByTestId("cell-text-900") as HTMLInputElement;
      textInput.focus();

      const dragHandle = screen.getByTestId("row-drag-9") as HTMLButtonElement;
      dragHandle.focus(); // the drag handle is intentionally NOT data-grid-restore

      const NEXT_GRID = grid({ weeks: NAV_GRID.weeks, days: NAV_GRID.days });
      rerender(<MesoTable {...baseProps({ grid: NEXT_GRID })} />);

      expect(dragHandle).toHaveFocus();
    });
  });
});

// Issue #455 review nit: arrow moves must skid past holes/skipped cells
// (no `data-grid-cell` node) to the next RENDERED cell rather than
// committing the anchor to a coordinate nothing renders — see
// useTableNav.test.tsx's "hole-skidding" describe for the hook-level specs.
// This is the one integration check that drives it through the real
// MesoTable render (a skipped cell is display-only real-app coverage the
// hook's own unit tests, mounting bare DOM nodes, can't provide).
describe("keyboard grid navigation: skidding over a skipped cell (issue #455 review nit)", () => {
  it("ArrowRight from the prior week's cell skips an entire skipped-week cell and lands on the following week's text input", () => {
    const SKIP_GRID = grid({
      weeks: [
        week({ id: 1, label: "Wk 1" }),
        week({ id: 2, label: "Wk 2" }),
        week({ id: 3, label: "Wk 3" }),
      ],
      days: [
        day({
          session_slot_id: 1,
          name: "Lower",
          rows: [
            row({
              exercise_slot_id: 9,
              name: "Box Squat",
              cells: {
                "1": cell({ prescription_id: 900 }),
                "2": cell({ prescription_id: 901, skipped: true }),
                "3": cell({ prescription_id: 902 }),
              },
            }),
          ],
        }),
      ],
    });
    render(<MesoTable {...baseProps({ grid: SKIP_GRID })} />);

    // Sanity: week 2 really is the skipped em-dash display, not an input.
    expect(screen.getByTestId("cell-skipped-901")).toHaveTextContent("—");
    expect(screen.queryByTestId("cell-text-901")).not.toBeInTheDocument();

    const textInput = screen.getByTestId("cell-text-900") as HTMLInputElement;
    textInput.focus();
    textInput.setSelectionRange(textInput.value.length, textInput.value.length);
    fireEvent.keyDown(textInput, { key: "ArrowRight" });

    expect(screen.getByTestId("cell-text-902")).toHaveFocus();
    expect(screen.getByTestId("cell-text-902")).toHaveAttribute("tabindex", "0");
    expect(screen.getByTestId("cell-text-900")).toHaveAttribute("tabindex", "-1");
  });
});

// --- Issue #455 phase A2: drag reordering (row + day) -----------------------
// Real pointer/keyboard dnd-kit drags are browser-only-verifiable (see
// useTableReorder.ts's header + the WeekGrid/DayCard precedent, which never
// simulates an actual drag through RTL either) — these specs pin the seams
// MesoTable itself owns: the handles' rendering/a11y, and the three pure
// functions its DndContext wires its sensors to (mirrors WeekGrid.test.tsx's
// "keyboard drag candidate filtering" / "typedCollisionDetection" /
// "typedKeyboardCoordinates" suites). onDragEnd's own translation logic is
// covered by useTableReorder.test.ts.
describe("drag handles", () => {
  it("renders a row drag handle with testid/type/aria-label, first in the name cell", () => {
    render(<MesoTable {...baseProps()} />);
    const handle = screen.getByTestId("row-drag-9");
    expect(handle).toHaveAttribute("type", "button");
    expect(handle).toHaveAttribute("aria-label", "Reorder Squat");
  });

  it("falls back to a generic row handle label for a blank exercise name", () => {
    render(<MesoTable {...baseProps({ grid: grid({ days: [day({ rows: [row({ name: "" })] })] }) })} />);
    expect(screen.getByTestId("row-drag-9")).toHaveAttribute("aria-label", "Reorder exercise");
  });

  it("the row handle carries no data-grid-restore (Undo/etc. must not steal-refocus it)", () => {
    render(<MesoTable {...baseProps()} />);
    expect(screen.getByTestId("row-drag-9")).not.toHaveAttribute("data-grid-restore");
  });

  it("the row handle carries no data-grid-cell (outside useTableNav's grid entirely)", () => {
    render(<MesoTable {...baseProps()} />);
    expect(screen.getByTestId("row-drag-9")).not.toHaveAttribute("data-grid-cell");
  });

  it("disables the row handle while busy", () => {
    render(<MesoTable {...baseProps({ busy: true })} />);
    expect(screen.getByTestId("row-drag-9")).toBeDisabled();
  });

  it("renders a day drag handle with testid/type/aria-label, first in the day header", () => {
    render(<MesoTable {...baseProps()} />);
    const handle = screen.getByTestId("day-drag-1");
    expect(handle).toHaveAttribute("type", "button");
    expect(handle).toHaveAttribute("aria-label", "Reorder Lower");
  });

  it("falls back to 'Reorder Day <n>' for a blank day name", () => {
    render(<MesoTable {...baseProps({ grid: grid({ days: [day({ name: "", day_number: 2 })] }) })} />);
    expect(screen.getByTestId("day-drag-1")).toHaveAttribute("aria-label", "Reorder Day 2");
  });

  it("the day handle carries no data-grid-restore", () => {
    render(<MesoTable {...baseProps()} />);
    expect(screen.getByTestId("day-drag-1")).not.toHaveAttribute("data-grid-restore");
  });

  it("disables the day handle while busy", () => {
    render(<MesoTable {...baseProps({ busy: true })} />);
    expect(screen.getByTestId("day-drag-1")).toBeDisabled();
  });
});

describe("filterTableDragCandidates (row drags stay within their own day; day drags target only days)", () => {
  it("keeps only day containers for a day-active drag", async () => {
    const { filterTableDragCandidates } = await import("./MesoTable");
    const containers = [{ id: "day-1" }, { id: "row-1-9" }, { id: "row-2-11" }, { id: "day-2" }] as never[];
    expect(filterTableDragCandidates("day-1", containers).map((c: { id: string }) => c.id)).toEqual([
      "day-1",
      "day-2",
    ]);
  });

  it("keeps only SAME-DAY row containers for a row-active drag (cross-day is OUT of A2 scope)", async () => {
    const { filterTableDragCandidates } = await import("./MesoTable");
    const containers = [
      { id: "day-1" },
      { id: "row-1-9" },
      { id: "row-1-10" },
      { id: "row-2-11" },
      { id: "day-2" },
    ] as never[];
    expect(filterTableDragCandidates("row-1-9", containers).map((c: { id: string }) => c.id)).toEqual([
      "row-1-9",
      "row-1-10",
    ]);
  });
});

describe("tableCollisionDetection (day drags collide only with day containers)", () => {
  it("returns only day collisions for a day drag", async () => {
    const { tableCollisionDetection } = await import("./MesoTable");
    const rect = (top: number) => ({ top, bottom: top + 200, left: 0, right: 800, width: 800, height: 200 });
    const containers = [
      { id: "day-1", rect: { current: rect(0) }, data: { current: {} }, disabled: false },
      { id: "row-1-9", rect: { current: rect(40) }, data: { current: {} }, disabled: false },
      { id: "day-2", rect: { current: rect(220) }, data: { current: {} }, disabled: false },
    ];
    const collisions = tableCollisionDetection({
      active: { id: "day-2", rect: { current: { initial: rect(220), translated: rect(10) } }, data: { current: {} } },
      collisionRect: rect(10),
      droppableRects: new Map(containers.map((c) => [c.id, c.rect.current])),
      droppableContainers: containers,
      pointerCoordinates: null,
    } as never);
    expect(collisions.length).toBeGreaterThan(0);
    expect(collisions.every((c: { id: unknown }) => String(c.id).startsWith("day-"))).toBe(true);
    expect(String(collisions[0]!.id)).toBe("day-1");
  });

  it("returns NO collision when a row is dropped nowhere near its own day's candidates (no phantom same-day reorder)", async () => {
    // closestCenter would have snapped this far-away drop to the nearest
    // same-day row and committed an unintended reorder; intersection-based
    // collision leaves `over` null so the drop no-ops (Codex #455 A2 review).
    const { tableCollisionDetection } = await import("./MesoTable");
    const rect = (top: number, height = 40) => ({ top, bottom: top + height, left: 0, right: 800, width: 800, height });
    const containers = [
      { id: "row-1-9", rect: { current: rect(0) }, data: { current: {} }, disabled: false },
      { id: "row-1-10", rect: { current: rect(40) }, data: { current: {} }, disabled: false },
      { id: "row-2-11", rect: { current: rect(400) }, data: { current: {} }, disabled: false },
    ];
    const collisions = tableCollisionDetection({
      active: { id: "row-1-9", rect: { current: { initial: rect(0), translated: rect(400) } }, data: { current: {} } },
      collisionRect: rect(400), // dropped over day 2's territory — no same-day candidate there
      droppableRects: new Map(containers.map((c) => [c.id, c.rect.current])),
      droppableContainers: containers,
      pointerCoordinates: { x: 100, y: 420 },
    } as never);
    expect(collisions).toEqual([]);
  });

  it("returns the same-day row under the pointer for an in-day row drag", async () => {
    const { tableCollisionDetection } = await import("./MesoTable");
    const rect = (top: number, height = 40) => ({ top, bottom: top + height, left: 0, right: 800, width: 800, height });
    const containers = [
      { id: "row-1-9", rect: { current: rect(0) }, data: { current: {} }, disabled: false },
      { id: "row-1-10", rect: { current: rect(40) }, data: { current: {} }, disabled: false },
    ];
    const collisions = tableCollisionDetection({
      active: { id: "row-1-10", rect: { current: { initial: rect(40), translated: rect(10) } }, data: { current: {} } },
      collisionRect: rect(10),
      droppableRects: new Map(containers.map((c) => [c.id, c.rect.current])),
      droppableContainers: containers,
      pointerCoordinates: { x: 100, y: 20 },
    } as never);
    expect(collisions.length).toBeGreaterThan(0);
    expect(String(collisions[0]!.id)).toBe("row-1-9");
  });
});

describe("tableKeyboardCoordinates delegates to the real droppable map", () => {
  // dnd-kit's DroppableContainersMap is a real Map subclass; a spread/assign
  // clone borrows its prototype without Map internal slots, so .get() throws
  // "called on incompatible receiver" and keyboard reordering dies silently
  // (see WeekGrid.tsx's typedKeyboardCoordinates, ported verbatim-adapted).
  it("returns coordinates for a day drag without throwing on Map methods", async () => {
    const { tableKeyboardCoordinates } = await import("./MesoTable");
    class FakeContainers extends Map<string, unknown> {
      getEnabled() {
        return [...this.values()];
      }
    }
    const mk = (id: string, top: number) => {
      const node = document.createElement("div");
      document.body.appendChild(node);
      return {
        id,
        disabled: false,
        node: { current: node },
        data: { current: { sortable: { containerId: "table", index: 0, items: [] } } },
        rect: { current: { top, bottom: top + 100, left: 0, right: 800, width: 800, height: 100 } },
      };
    };
    const containers = new FakeContainers();
    for (const c of [mk("day-1", 0), mk("row-1-9", 30), mk("day-2", 200)]) containers.set(c.id, c);
    const rects = new Map(
      [...containers.values()].map((c) => {
        const e = c as { id: string; rect: { current: unknown } };
        return [e.id, e.rect.current] as const;
      }),
    );
    const event = new KeyboardEvent("keydown", { code: "ArrowDown", key: "ArrowDown" });
    const coords = tableKeyboardCoordinates(event, {
      currentCoordinates: { x: 0, y: 0 },
      context: {
        active: { id: "day-1" },
        over: null,
        collisionRect: { top: 0, bottom: 100, left: 0, right: 800, width: 800, height: 100 },
        droppableRects: rects,
        droppableContainers: containers,
        scrollableAncestors: [],
      },
    } as never);
    expect(coords).toBeTruthy();
    // Proposed target must be day-2 (top 200), never row-1-9 (top 30).
    expect(coords!.y).toBeGreaterThanOrEqual(150);
  });
});

describe("UAT2 designer fixes (#636 #652 #653)", () => {
  it("#636: a new exercise row starts empty with a placeholder, so typing is not appended", async () => {
    const user = userEvent.setup();
    const onRenameExercise = vi.fn();
    const fresh = grid({ days: [day({ rows: [row({ exercise_slot_id: 20, name: "New exercise" })] })] });
    render(<MesoTable {...baseProps({ grid: fresh, onRenameExercise })} />);
    const input = screen.getByTestId("row-name-20") as HTMLInputElement;
    expect(input.value).toBe("");
    expect(input).toHaveAttribute("placeholder", "New exercise");
    await user.click(input);
    await user.keyboard("Romanian Deadlift");
    expect(input.value).toBe("Romanian Deadlift");
    await user.tab();
    expect(onRenameExercise).toHaveBeenCalledWith(20, "Romanian Deadlift");
  });

  it("#636: clearing a name and leaving saves the server default, never a blank", async () => {
    const user = userEvent.setup();
    const onRenameExercise = vi.fn();
    render(<MesoTable {...baseProps({ onRenameExercise })} />);
    const input = screen.getByTestId("row-name-9");
    await user.clear(input);
    await user.tab();
    expect(onRenameExercise).toHaveBeenCalledWith(9, "New exercise");
  });

  function twoDays(secondRows: GridRow[]) {
    return grid({
      days: [
        day({ session_slot_id: 1, name: "Lower", rows: [row({ exercise_slot_id: 9 }), row({ exercise_slot_id: 10, cells: { "1": cell({ prescription_id: 101 }) } })] }),
        day({ session_slot_id: 2, name: "Upper", rows: secondRows }),
      ],
    });
  }

  it("#652: Tab from a day name lands on that day's first exercise name", async () => {
    const user = userEvent.setup();
    const g = twoDays([row({ exercise_slot_id: 30, name: "Bench", cells: { "1": cell({ prescription_id: 300 }) } })]);
    render(<MesoTable {...baseProps({ grid: g })} />);
    screen.getByRole("button", { name: "Rename day: Upper" }).focus();
    await user.keyboard("{Tab}");
    expect(screen.getByTestId("row-name-30")).toHaveFocus();
  });

  it("#652: Tab from the day name while editing also lands there; Shift+Tab stays natural", async () => {
    const user = userEvent.setup();
    const g = twoDays([row({ exercise_slot_id: 30, name: "Bench", cells: { "1": cell({ prescription_id: 300 }) } })]);
    render(<MesoTable {...baseProps({ grid: g })} />);
    await user.click(screen.getByRole("button", { name: "Rename day: Upper" }));
    await user.keyboard("{Tab}");
    expect(screen.getByTestId("row-name-30")).toHaveFocus();
    screen.getByRole("button", { name: "Rename day: Upper" }).focus();
    await user.keyboard("{Shift>}{Tab}{/Shift}");
    expect(screen.getByTestId("day-drag-2")).toHaveFocus();
  });

  it("#652: Tab from an empty day's name goes to its + Add exercise control", async () => {
    const user = userEvent.setup();
    render(<MesoTable {...baseProps({ grid: twoDays([]) })} />);
    screen.getByRole("button", { name: "Rename day: Upper" }).focus();
    await user.keyboard("{Tab}");
    expect(screen.getByTestId("add-exercise-2")).toHaveFocus();
  });

  it("#653: Escape cancels the edit, restores the value, and focuses the cell; second Escape blurs", async () => {
    const user = userEvent.setup();
    const onRenameExercise = vi.fn();
    render(<MesoTable {...baseProps({ onRenameExercise })} />);
    const input = screen.getByTestId("row-name-9") as HTMLInputElement;
    await user.click(input);
    await user.keyboard("garbage{Escape}");
    expect(input.value).toBe("Squat");
    expect(input).not.toHaveFocus();
    const td = input.closest("td") as HTMLElement;
    expect(td).toHaveFocus();
    expect(onRenameExercise).not.toHaveBeenCalled();
    await user.keyboard("{Escape}");
    expect(document.body).toHaveFocus();
    expect(onRenameExercise).not.toHaveBeenCalled();
  });

  it("#653: Escape in the + line input closes it back to the cell without writing", async () => {
    const user = userEvent.setup();
    const onWriteCellLine = vi.fn();
    render(<MesoTable {...baseProps({ onWriteCellLine })} />);
    const ghost = screen.getByTestId("cell-line-new-100") as HTMLInputElement;
    await user.click(ghost);
    await user.keyboard("junk{Escape}");
    expect(ghost.value).toBe("");
    expect(ghost).not.toHaveFocus();
    expect(ghost.closest("td")).toHaveFocus();
    expect(onWriteCellLine).not.toHaveBeenCalled();
  });
});

// --- #608 605.7: ONE shared horizontal scroll for every day -----------------
describe("shared horizontal scroll", () => {
  it("puts every day table inside a single .meso-table-scroll container", () => {
    const g = grid({
      days: [day({ session_slot_id: 1, day_number: 1 }), day({ session_slot_id: 2, day_number: 2 })],
    });
    const { container } = render(<MesoTable {...baseProps({ grid: g })} />);
    const scrollers = container.querySelectorAll(".meso-table-scroll");
    expect(scrollers).toHaveLength(1);
    expect(scrollers[0]!.querySelectorAll("table.meso-table")).toHaveLength(2);
    expect(scrollers[0]!.querySelectorAll(".meso-table-day")).toHaveLength(2);
  });

  // #701: a mirror scrollbar pinned under the scroller; hidden from assistive tech
  // (the real scroller keeps keyboard/focus behaviour) and hidden until the table
  // overflows (jsdom has no layout, so it never does here).
  it("renders one aria-hidden mirror strip right after the shared scroller", () => {
    const { container } = render(<MesoTable {...baseProps({ grid: grid({ days: [day({ session_slot_id: 1 })] }) })} />);
    const strips = container.querySelectorAll('[data-testid="meso-table-scrollbar"]');
    expect(strips).toHaveLength(1);
    const strip = strips[0] as HTMLElement;
    expect(strip.getAttribute("aria-hidden")).toBe("true");
    expect(strip.hidden).toBe(true);
    expect(strip.previousElementSibling?.previousElementSibling).toBe(container.querySelector(".meso-table-scroll"));
  });
});

// --- #709: the coach logs in the grid ---------------------------------------
describe("coach set lines, kind chips, refusals and retry (#709)", () => {
  const ATHLETE = { name: "Dana Reyes", initials: "DR", contraindications: [] };

  function gridWith(lines: GridCell["lines"], extra: Partial<MesoGrid> = {}, dayExtra: Partial<GridDay> = {}) {
    return grid({
      athlete: ATHLETE,
      days: [day({ ...dayExtra, rows: [row({ cells: { "1": cell({ lines }) } })] })],
      ...extra,
    });
  }

  const COACH_SET = { id: 7, line: 1, text: "225 x 5", athlete_authored: true, entered_by_coach: true, loggable: true };
  const CUE = { id: 8, line: 2, text: "225 x 3", athlete_authored: false, loggable: true };

  it("renders a coach set line inline and editable (not in the athlete roll-up), with a 'logged' chip", () => {
    render(<MesoTable {...baseProps({ grid: gridWith([COACH_SET]) })} />);
    const input = screen.getByTestId("cell-line-100-1");
    expect(input).not.toHaveAttribute("readonly");
    expect(screen.queryByTestId("cell-athlete-marker-100")).not.toBeInTheDocument();
    const chip = screen.getByTestId("cell-line-kind-100-1");
    expect(chip).toHaveTextContent("logged");
    expect(chip).toHaveAttribute("aria-pressed", "true");
    expect(chip).toHaveAttribute("title", "Counts as Dana's set — you logged it. Click to make it a cue.");
    expect(chip).toHaveAttribute("tabindex", "-1");
  });

  it("the 'logged' chip sends kind cue as an edit", async () => {
    const user = userEvent.setup();
    const onWriteCellLine = vi.fn();
    render(<MesoTable {...baseProps({ grid: gridWith([COACH_SET]), onWriteCellLine })} />);
    await user.click(screen.getByTestId("cell-line-kind-100-1"));
    expect(onWriteCellLine).toHaveBeenCalledTimes(1);
    expect(onWriteCellLine).toHaveBeenCalledWith(9, 1, 1, "225 x 5", { intent: "edit", kind: "cue" });
  });

  it("a chip click commits the line's dirty draft first (edit), then flips its kind", () => {
    const onWriteCellLine = vi.fn();
    render(<MesoTable {...baseProps({ grid: gridWith([COACH_SET]), onWriteCellLine })} />);
    const input = screen.getByTestId("cell-line-100-1");
    fireEvent.change(input, { target: { value: "230 x 5" } });
    fireEvent.click(screen.getByTestId("cell-line-kind-100-1"));
    expect(onWriteCellLine.mock.calls).toEqual([
      [9, 1, 1, "230 x 5", { intent: "edit" }],
      [9, 1, 1, "230 x 5", { intent: "edit", kind: "cue" }],
    ]);
  });

  it("the chip does not take focus on mousedown (no stray blur-commit)", () => {
    render(<MesoTable {...baseProps({ grid: gridWith([COACH_SET]) })} />);
    const chip = screen.getByTestId("cell-line-kind-100-1");
    expect(fireEvent.mouseDown(chip)).toBe(false); // preventDefault called
  });

  it("a loggable cue gets a 'log as set' chip that sends kind set", () => {
    const onWriteCellLine = vi.fn();
    render(<MesoTable {...baseProps({ grid: gridWith([CUE]), onWriteCellLine })} />);
    const chip = screen.getByTestId("cell-line-kind-100-2");
    expect(chip).toHaveTextContent("log as set");
    expect(chip).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(chip);
    expect(onWriteCellLine).toHaveBeenCalledWith(9, 1, 2, "225 x 3", { intent: "edit", kind: "set" });
  });

  it.each([
    ["not loggable", { ...CUE, loggable: false }, {}, {}],
    ["loggable flag absent", { ...CUE, loggable: undefined }, {}, {}],
    ["blank", { ...CUE, text: "" }, {}, {}],
    ["no athlete", CUE, { athlete: null }, {}],
    ["no live session this week", CUE, {}, { session_ids: {} }],
  ])("no 'log as set' chip when %s", (_name, line, gridExtra, dayExtra) => {
    render(<MesoTable {...baseProps({ grid: gridWith([line], gridExtra, dayExtra) })} />);
    expect(screen.queryByTestId("cell-line-kind-100-2")).not.toBeInTheDocument();
  });

  it("no 'log as set' chip on a template plan", () => {
    render(<MesoTable {...baseProps({ grid: gridWith([CUE]), isTemplate: true })} />);
    expect(screen.queryByTestId("cell-line-kind-100-2")).not.toBeInTheDocument();
  });

  it("existing blank lines commit as intent new, non-blank coach lines as edit", async () => {
    const user = userEvent.setup();
    const onWriteCellLine = vi.fn();
    render(
      <MesoTable
        {...baseProps({
          grid: gridWith([{ id: 1, line: 1, text: "" }, { id: 2, line: 2, text: "cue" }]),
          onWriteCellLine,
        })}
      />,
    );
    await user.type(screen.getByTestId("cell-line-100-1"), "typed");
    await user.tab();
    expect(onWriteCellLine).toHaveBeenLastCalledWith(9, 1, 1, "typed", { intent: "new" });
    await user.type(screen.getByTestId("cell-line-100-2"), "!");
    await user.tab();
    expect(onWriteCellLine).toHaveBeenLastCalledWith(9, 1, 2, "cue!", { intent: "edit" });
  });

  it("an expanded athlete-entered line is a read-only keyboard-nav stop", async () => {
    const user = userEvent.setup();
    render(
      <MesoTable
        {...baseProps({
          grid: gridWith([{ id: 5, line: 1, text: "100 x 5", athlete_authored: true }, { ...COACH_SET, id: 9, line: 2 }]),
        })}
      />,
    );
    await user.click(screen.getByTestId("cell-athlete-marker-100"));
    const ro = screen.getByTestId("cell-line-100-1");
    expect(ro).toHaveAttribute("readonly");
    expect(ro).toHaveAttribute("tabindex");
    expect(ro).toHaveAccessibleName("Line 1 — logged by Dana");
    // The coach set line stays inline (editable), outside the group.
    expect(screen.getByTestId("cell-line-100-2").closest('[data-testid="cell-athlete-group-100"]')).toBeNull();
  });

  describe("ghost + draft survival", () => {
    it("keeps what the coach is typing when an external update changes nextLine", () => {
      const props = baseProps({ grid: gridWith([{ id: 1, line: 1, text: "cue" }]) });
      const view = render(<MesoTable {...props} />);
      const ghost = screen.getByTestId("cell-line-new-100") as HTMLInputElement;
      fireEvent.change(ghost, { target: { value: "half-typed" } });
      expect(ghost).toHaveAttribute("data-grid-cell", tableCellDomKey(9, 1, "text", 2));

      view.rerender(
        <MesoTable
          {...props}
          grid={gridWith([
            { id: 1, line: 1, text: "cue" },
            { id: 2, line: 2, text: "100 x 5", athlete_authored: true },
            { id: 3, line: 3, text: "100 x 5", athlete_authored: true },
          ])}
        />,
      );
      const after = screen.getByTestId("cell-line-new-100") as HTMLInputElement;
      expect(after).toBe(ghost); // same DOM node: not remounted
      expect(after).toHaveValue("half-typed");
      expect(after).toHaveAttribute("data-grid-cell", tableCellDomKey(9, 1, "text", 4));
    });

    it("the ghost clears its draft after its own commit and commits as intent new", async () => {
      const user = userEvent.setup();
      const onWriteCellLine = vi.fn();
      render(<MesoTable {...baseProps({ onWriteCellLine })} />);
      const ghost = screen.getByTestId("cell-line-new-100");
      await user.type(ghost, "RPE 8");
      await user.tab();
      expect(onWriteCellLine).toHaveBeenCalledWith(9, 1, 1, "RPE 8", { intent: "new" });
      expect(ghost).toHaveValue("");
    });

    it("a dirty sub-line draft survives an external text change; its commit still goes out", () => {
      const onWriteCellLine = vi.fn();
      const props = baseProps({ grid: gridWith([{ id: 1, line: 1, text: "old" }]), onWriteCellLine });
      const view = render(<MesoTable {...props} />);
      const input = screen.getByTestId("cell-line-100-1");
      fireEvent.change(input, { target: { value: "my edit" } });
      view.rerender(<MesoTable {...props} grid={gridWith([{ id: 1, line: 1, text: "server says hi" }])} />);
      expect(screen.getByTestId("cell-line-100-1")).toHaveValue("my edit");
      fireEvent.blur(screen.getByTestId("cell-line-100-1"));
      expect(onWriteCellLine).toHaveBeenCalledWith(9, 1, 1, "my edit", { intent: "edit" });
    });

    it("a clean sub-line still follows an external text change", () => {
      const props = baseProps({ grid: gridWith([{ id: 1, line: 1, text: "old" }]) });
      const view = render(<MesoTable {...props} />);
      view.rerender(<MesoTable {...props} grid={gridWith([{ id: 1, line: 1, text: "new" }])} />);
      expect(screen.getByTestId("cell-line-100-1")).toHaveValue("new");
    });
  });

  describe("refusal, notices and retry marks", () => {
    const REFUSAL = { id: 1, text: "my refused text", message: "Dana just logged on this line — your text is below it.", canAdd: true };
    const ui = (state: object) => ({ "9:1": state });

    it("shows the message, the refused text (quoted, as text) and Add/Discard under the cell; the ghost stays a normal ghost", () => {
      render(
        <MesoTable
          {...baseProps({
            grid: gridWith([{ id: 1, line: 1, text: "100 x 5", athlete_authored: true }]),
            cellUi: ui({ refusals: [{ ...REFUSAL, text: "<b>hi</b>" }] }),
          })}
        />,
      );
      expect(screen.getByTestId("cell-line-new-100")).toHaveValue("");
      const alert = screen.getByTestId("cell-refusal-100");
      expect(alert).toHaveAttribute("role", "alert");
      expect(alert).toHaveTextContent("Dana just logged on this line — your text is below it.");
      expect(screen.getByTestId("cell-refusal-text-100-0").tagName).toBe("Q");
      expect(screen.getByTestId("cell-refusal-text-100-0")).toHaveTextContent("<b>hi</b>");
      expect(alert.querySelector("b")).toBeNull();
      expect(screen.getByTestId("cell-refusal-add-100-0")).toBeInTheDocument();
      expect(screen.getByTestId("cell-refusal-discard-100-0")).toBeInTheDocument();
    });

    it("a refusal landing while the ghost holds typing keeps BOTH texts", () => {
      const props = baseProps({ grid: gridWith([{ id: 1, line: 1, text: "100 x 5", athlete_authored: true }]) });
      const view = render(<MesoTable {...props} cellUi={{}} />);
      fireEvent.change(screen.getByTestId("cell-line-new-100"), { target: { value: "still typing" } });
      view.rerender(<MesoTable {...props} cellUi={ui({ refusals: [REFUSAL] })} />);
      expect(screen.getByTestId("cell-line-new-100")).toHaveValue("still typing");
      expect(screen.getByTestId("cell-refusal-text-100-0")).toHaveTextContent("my refused text");
    });

    it("'Add as a new line' re-sends the refused text as intent new on the next line", async () => {
      const user = userEvent.setup();
      const onWriteCellLine = vi.fn();
      const onDiscardRefusal = vi.fn();
      render(
        <MesoTable
          {...baseProps({
            onWriteCellLine,
            onDiscardRefusal,
            grid: gridWith([{ id: 1, line: 1, text: "100 x 5", athlete_authored: true }]),
            cellUi: ui({ refusals: [REFUSAL] }),
          })}
        />,
      );
      await user.click(screen.getByTestId("cell-refusal-add-100-0"));
      expect(onWriteCellLine).toHaveBeenCalledWith(9, 1, 2, "my refused text", { intent: "new" });
      expect(onDiscardRefusal).toHaveBeenCalledWith(9, 1, 1); // Add removes its own refusal
    });

    it("renders one row per refusal, each with its own Add and Discard", async () => {
      const user = userEvent.setup();
      const onDiscardRefusal = vi.fn();
      render(
        <MesoTable
          {...baseProps({
            onDiscardRefusal,
            cellUi: ui({ refusals: [REFUSAL, { ...REFUSAL, id: 2, text: "second text" }] }),
          })}
        />,
      );
      expect(screen.getByTestId("cell-refusal-text-100-0")).toHaveTextContent("my refused text");
      expect(screen.getByTestId("cell-refusal-text-100-1")).toHaveTextContent("second text");
      await user.click(screen.getByTestId("cell-refusal-discard-100-1"));
      expect(onDiscardRefusal).toHaveBeenCalledWith(9, 1, 2);
    });

    it("'Discard' calls onDiscardRefusal and sends nothing", async () => {
      const user = userEvent.setup();
      const onWriteCellLine = vi.fn();
      const onDiscardRefusal = vi.fn();
      render(<MesoTable {...baseProps({ onWriteCellLine, onDiscardRefusal, cellUi: ui({ refusals: [REFUSAL] }) })} />);
      await user.click(screen.getByTestId("cell-refusal-discard-100-0"));
      expect(onDiscardRefusal).toHaveBeenCalledWith(9, 1, 1);
      expect(onWriteCellLine).not.toHaveBeenCalled();
    });

    it("a no_free_line refusal offers only Discard", () => {
      render(<MesoTable {...baseProps({ cellUi: ui({ refusals: [{ ...REFUSAL, canAdd: false }] }) })} />);
      expect(screen.queryByTestId("cell-refusal-add-100-0")).not.toBeInTheDocument();
      expect(screen.getByTestId("cell-refusal-discard-100-0")).toBeInTheDocument();
    });

    it("renders a dismissable error notice and a transient moved notice", async () => {
      const user = userEvent.setup();
      const onDismissCellNotice = vi.fn();
      const view = render(
        <MesoTable {...baseProps({ onDismissCellNotice, cellUi: ui({ notice: { kind: "error", message: "No can do." } }) })} />,
      );
      const err = screen.getByTestId("cell-error-100");
      expect(err).toHaveAttribute("role", "alert");
      expect(err).toHaveTextContent("No can do.");
      await user.click(screen.getByRole("button", { name: "Dismiss" }));
      expect(onDismissCellNotice).toHaveBeenCalledWith(9, 1);

      view.rerender(
        <MesoTable {...baseProps({ cellUi: ui({ notice: { kind: "moved", message: "Moved below Dana's line" } }) })} />,
      );
      expect(screen.getByTestId("cell-notice-100")).toHaveTextContent("Moved below Dana's line");
    });

    it("an unsaved line shows 'Not saved — retry', which calls onRetryCellLine", async () => {
      const user = userEvent.setup();
      const onRetryCellLine = vi.fn();
      render(
        <MesoTable
          {...baseProps({ grid: gridWith([{ id: 1, line: 1, text: "typed" }]), onRetryCellLine, cellUi: ui({ unsaved: [1] }) })}
        />,
      );
      const retry = screen.getByTestId("cell-line-retry-100-1");
      expect(retry).toHaveTextContent("Not saved — retry");
      await user.click(retry);
      expect(onRetryCellLine).toHaveBeenCalledWith(9, 1, 1);
      expect(screen.queryByTestId("cell-line-retry-100-2")).not.toBeInTheDocument();
    });
  });

  describe("multi-line paste never writes to a performance line (athlete OR coach logged)", () => {
    function clipboard(text: string) {
      return { getData: vi.fn(() => text), setData: vi.fn() };
    }

    it("skips athlete-entered line numbers, picks new/edit intent from the view, blanks only plan (non-performance) lines beyond", () => {
      const onWriteCellLine = vi.fn();
      const onPatchCell = vi.fn();
      render(
        <MesoTable
          {...baseProps({
            onWriteCellLine,
            onPatchCell,
            grid: gridWith([
              { id: 1, line: 1, text: "100 x 5", athlete_authored: true },
              { id: 2, line: 2, text: "old cue" },
              { id: 3, line: 3, text: "" },
              { id: 4, line: 4, text: "athlete again", athlete_authored: true },
              { id: 5, line: 5, text: "stale cue" },
              { id: 6, line: 6, text: "stale coach set", athlete_authored: true, entered_by_coach: true },
            ]),
          })}
        />,
      );
      fireEvent.paste(screen.getByTestId("cell-text-100"), { clipboardData: clipboard("4 x 6\nA\nB\nC") });
      expect(onPatchCell).toHaveBeenCalledWith(100, { text: "4 x 6" });
      // A -> line 2 (edit), B -> line 3 (blank: new), line 4 skipped, C -> line 5 (edit).
      expect(onWriteCellLine.mock.calls).toEqual([
        [9, 1, 2, "A", { intent: "edit" }],
        [9, 1, 3, "B", { intent: "new" }],
        [9, 1, 5, "C", { intent: "edit" }],
      ]);
      const written = onWriteCellLine.mock.calls.map((c) => c[2]);
      // Neither the athlete's lines (1, 4) nor the coach-logged set (6) is touched.
      expect(written).not.toContain(1);
      expect(written).not.toContain(4);
      expect(written).not.toContain(6);
    });
  });
});

// --- #709 PR 2: a remote merge never clobbers a dirty draft -------------------
describe("dirty drafts survive a remote change (#709 PR 2)", () => {
  const gridWith = (c: Partial<GridCell>, r: Partial<GridRow> = {}) =>
    grid({ days: [day({ rows: [row({ ...r, cells: { "1": cell(c) } })] })] });

  it("line 0: a dirty draft stays while the prop changes; a clean one follows", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<MesoTable {...baseProps({ grid: gridWith({ text: "3 x 5" }) })} />);
    const input = screen.getByTestId("cell-text-100");
    await user.click(input);
    await user.type(input, " mine");
    rerender(<MesoTable {...baseProps({ grid: gridWith({ text: "5 x 5 remote" }) })} />);
    expect(screen.getByTestId("cell-text-100")).toHaveValue("3 x 5 mine");
  });

  it("line 0: a clean draft takes the remote text", () => {
    const { rerender } = render(<MesoTable {...baseProps({ grid: gridWith({ text: "3 x 5" }) })} />);
    rerender(<MesoTable {...baseProps({ grid: gridWith({ text: "5 x 5 remote" }) })} />);
    expect(screen.getByTestId("cell-text-100")).toHaveValue("5 x 5 remote");
  });

  it("row column: a dirty tempo draft stays", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<MesoTable {...baseProps({ grid: gridWith({}, { tempo: "3010" }) })} />);
    const input = screen.getByTestId("row-tempo-9");
    await user.click(input);
    await user.type(input, "x");
    rerender(<MesoTable {...baseProps({ grid: gridWith({}, { tempo: "2020" }) })} />);
    expect(screen.getByTestId("row-tempo-9")).toHaveValue("3010x");
  });

  it("row name: a dirty name draft stays", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<MesoTable {...baseProps({ grid: gridWith({}, { name: "Squat" }) })} />);
    const input = screen.getByTestId("row-name-9");
    await user.click(input);
    await user.type(input, "s");
    rerender(<MesoTable {...baseProps({ grid: gridWith({}, { name: "Back squat" }) })} />);
    expect(screen.getByTestId("row-name-9")).toHaveValue("Squats");
  });

  it("a clean row column and name follow the remote value", () => {
    const { rerender } = render(<MesoTable {...baseProps({ grid: gridWith({}, { tempo: "3010", name: "Squat" }) })} />);
    rerender(<MesoTable {...baseProps({ grid: gridWith({}, { tempo: "2020", name: "Back squat" }) })} />);
    expect(screen.getByTestId("row-tempo-9")).toHaveValue("2020");
    expect(screen.getByTestId("row-name-9")).toHaveValue("Back squat");
  });

  it("a dirty sub-line draft stays while a new athlete line joins the roll-up", async () => {
    const user = userEvent.setup();
    const mine = { id: 1, line: 1, text: "tempo", athlete_authored: false };
    const { rerender } = render(<MesoTable {...baseProps({ grid: gridWith({ lines: [mine] }) })} />);
    const input = screen.getByTestId("cell-line-100-1");
    await user.click(input);
    await user.type(input, "!");
    rerender(
      <MesoTable
        {...baseProps({
          grid: gridWith({
            lines: [
              { ...mine, text: "tempo remote" },
              { id: 2, line: 2, text: "225 x 5", athlete_authored: true },
            ],
            athlete_summary: { sets: 1, load: "225", unit: "lb", rpe: "" },
          }),
        })}
      />,
    );
    expect(screen.getByTestId("cell-line-100-1")).toHaveValue("tempo!");
    expect(screen.getByTestId("cell-athlete-marker-100")).toHaveTextContent("✓ 1 set");
  });
});

// #756: the coach's per-day "Workout date" row — one date input per week whose
// session has a log, so a set line typed for an athlete can be moved to the day
// it was really done.
describe("workout date row (#756)", () => {
  const twoWeeks = (logDates?: Record<string, string | null>) => {
    const d = day({
      session_ids: { "1": 11, "2": 12 },
      rows: [row({ cells: { "1": cell(), "2": cell({ prescription_id: 101 }) } })],
    });
    if (logDates !== undefined) d.session_log_dates = logDates;
    return grid({ weeks: [week(), week({ id: 2, index: 1, label: "Wk 2" })], days: [d] });
  };

  afterEach(() => {
    vi.useRealTimers();
  });

  it("is hidden when session_log_dates is empty", () => {
    render(<MesoTable {...baseProps({ grid: twoWeeks({}) })} />);
    expect(screen.queryByTestId("workout-date-11")).not.toBeInTheDocument();
    expect(screen.queryByText("Workout date")).not.toBeInTheDocument();
  });

  it("is hidden when session_log_dates is missing (older payload)", () => {
    render(<MesoTable {...baseProps({ grid: twoWeeks(undefined) })} />);
    expect(screen.queryByTestId("workout-date-11")).not.toBeInTheDocument();
    expect(screen.queryByText("Workout date")).not.toBeInTheDocument();
  });

  it("shows an input only in weeks that have an entry, with the right value", () => {
    render(<MesoTable {...baseProps({ grid: twoWeeks({ "2": "2026-11-20" }) })} />);
    expect(screen.getByText("Workout date")).toBeInTheDocument();
    expect(screen.queryByTestId("workout-date-11")).not.toBeInTheDocument();
    const input = screen.getByTestId("workout-date-12") as HTMLInputElement;
    expect(input.type).toBe("date");
    expect(input.value).toBe("2026-11-20");
    expect(input).toHaveAttribute("aria-label", "Workout date, week 2");
  });

  it("renders an empty value for a null date", () => {
    render(<MesoTable {...baseProps({ grid: twoWeeks({ "1": null }) })} />);
    expect((screen.getByTestId("workout-date-11") as HTMLInputElement).value).toBe("");
  });

  it("caps max at the browser's LOCAL today", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 11, 4, 23, 45)); // local Dec 4, late evening
    render(<MesoTable {...baseProps({ grid: twoWeeks({ "1": "2026-11-20" }) })} />);
    expect(screen.getByTestId("workout-date-11")).toHaveAttribute("max", "2026-12-04");
  });

  it("typing intermediate dates makes no call until blur, then exactly one with the final value", () => {
    const onSetWorkoutDate = vi.fn();
    render(<MesoTable {...baseProps({ grid: twoWeeks({ "1": "2026-11-20" }), onSetWorkoutDate })} />);
    const input = screen.getByTestId("workout-date-11") as HTMLInputElement;
    input.focus();
    for (const v of ["0002-11-20", "0020-11-20", "0202-11-20", "2026-11-18"]) {
      fireEvent.change(input, { target: { value: v } });
    }
    expect(onSetWorkoutDate).not.toHaveBeenCalled();
    expect(input.value).toBe("2026-11-18");
    fireEvent.blur(input);
    expect(onSetWorkoutDate).toHaveBeenCalledTimes(1);
    expect(onSetWorkoutDate).toHaveBeenCalledWith(11, "2026-11-18");
  });

  it("Enter commits the draft once", () => {
    const onSetWorkoutDate = vi.fn();
    render(<MesoTable {...baseProps({ grid: twoWeeks({ "1": "2026-11-20" }), onSetWorkoutDate })} />);
    const input = screen.getByTestId("workout-date-11");
    fireEvent.change(input, { target: { value: "2026-11-18" } });
    fireEvent.keyDown(input, { key: "Enter" });
    fireEvent.blur(input);
    expect(onSetWorkoutDate).toHaveBeenCalledTimes(1);
    expect(onSetWorkoutDate).toHaveBeenCalledWith(11, "2026-11-18");
  });

  it("Escape restores the stored value and makes no call", () => {
    const onSetWorkoutDate = vi.fn();
    render(<MesoTable {...baseProps({ grid: twoWeeks({ "1": "2026-11-20" }), onSetWorkoutDate })} />);
    const input = screen.getByTestId("workout-date-11") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "2026-11-18" } });
    fireEvent.keyDown(input, { key: "Escape" });
    fireEvent.blur(input);
    expect(input.value).toBe("2026-11-20");
    expect(onSetWorkoutDate).not.toHaveBeenCalled();
  });

  it("blur with an unchanged date makes no call", () => {
    const onSetWorkoutDate = vi.fn();
    render(<MesoTable {...baseProps({ grid: twoWeeks({ "1": "2026-11-20" }), onSetWorkoutDate })} />);
    fireEvent.blur(screen.getByTestId("workout-date-11"));
    expect(onSetWorkoutDate).not.toHaveBeenCalled();
  });

  it("refuses a draft later than local today: restores, no call", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 11, 4, 12, 0));
    const onSetWorkoutDate = vi.fn();
    render(<MesoTable {...baseProps({ grid: twoWeeks({ "1": "2026-11-20" }), onSetWorkoutDate })} />);
    const input = screen.getByTestId("workout-date-11") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "2026-12-05" } });
    fireEvent.blur(input);
    expect(onSetWorkoutDate).not.toHaveBeenCalled();
    expect(input.value).toBe("2026-11-20");
  });

  it("clearing the input and blurring makes no call and restores the stored value", () => {
    const onSetWorkoutDate = vi.fn();
    render(<MesoTable {...baseProps({ grid: twoWeeks({ "1": "2026-11-20" }), onSetWorkoutDate })} />);
    const input = screen.getByTestId("workout-date-11") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "" } });
    fireEvent.blur(input);
    expect(onSetWorkoutDate).not.toHaveBeenCalled();
    expect(input.value).toBe("2026-11-20");
  });

  it("is disabled while busy", () => {
    render(<MesoTable {...baseProps({ busy: true, grid: twoWeeks({ "1": "2026-11-20" }) })} />);
    expect(screen.getByTestId("workout-date-11")).toBeDisabled();
  });
});

describe("workout date: future date message (#756)", () => {
  const one = () =>
    grid({
      days: [day({ session_log_dates: { "1": "2026-11-20" } })],
    });

  it("a typed future date makes no call, restores the stored value and reports the message", () => {
    const onSetWorkoutDate = vi.fn();
    const onWorkoutDateError = vi.fn();
    render(<MesoTable {...baseProps({ grid: one(), onSetWorkoutDate, onWorkoutDateError })} />);
    const input = screen.getByTestId("workout-date-11") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "2999-01-01" } });
    fireEvent.blur(input);
    expect(onSetWorkoutDate).not.toHaveBeenCalled();
    expect(input.value).toBe("2026-11-20");
    expect(onWorkoutDateError).toHaveBeenCalledWith("The workout date can't be in the future.");
  });

  it("a valid date does not report an error", () => {
    const onWorkoutDateError = vi.fn();
    render(<MesoTable {...baseProps({ grid: one(), onSetWorkoutDate: vi.fn(), onWorkoutDateError })} />);
    const input = screen.getByTestId("workout-date-11");
    fireEvent.change(input, { target: { value: "2026-11-18" } });
    fireEvent.blur(input);
    expect(onWorkoutDateError).not.toHaveBeenCalled();
  });
});
