"""What the form says under its rows, as Rich renderables: no Textual here, so
that `BuildForm` only lays them out."""

from __future__ import annotations

from rich.table import Table
from rich.text import Text

from .preview import TIMES, Check, Exact, Preview, waiting_for


def summary(p: Preview, width: int) -> Text:
    """The inputs, arms and tasks, each once, under labels as wide as the names::

    inputs    [rcpsp-max]  ${rcpsp_max}/${glob}  waiting for ${rcpsp_max}
              [rcpsp]      ${rcpsp}/${glob}      1 080 files
    arms      12: solver 4 x lifting 3
    tasks     waiting for ${rcpsp_max}
    """
    out = Text("\n")

    def label(name: str) -> None:
        out.append(name.ljust(width), style="bold")

    pattern_width = max((len(c.pattern) for c in p.inputs), default=0)
    input_width = max((len(c.input) for c in p.inputs), default=0) + 2
    for i, c in enumerate(p.inputs):
        label("inputs" if i == 0 else "")
        out.append(f"[{c.input}]".ljust(input_width + 1))
        out.append(c.pattern.ljust(pattern_width + 2), style="dim")
        style = "dim" if c.count is None else "red" if c.count == Exact(0) else "green"
        out.append(c.describe() + "\n", style=style)

    label("arms")
    if p.arms.count is not None:
        out.append(f"{p.arms.count}")
        out.append(f": {p.arms.detail}\n" if p.arms.detail else "\n", style="dim")
    elif p.arms.waiting:
        out.append(waiting_for(p.arms.waiting) + "\n", style="dim")
    else:
        out.append("known once it builds\n", style="dim")

    label("tasks")
    if p.tasks is None:
        waiting = p.waiting()
        out.append(waiting_for(waiting) if waiting else "not known", style="dim")
        return out
    files = f"{p.files:,} file{'s' if p.files != 1 else ''}"
    out.append(f"{p.tasks:,}".replace(",", " "), style="bold green" if p.complete else "bold")
    out.append(f" = {files}{TIMES}{p.arms.count} arms".replace(",", " "))
    if not p.complete and not p.error:
        out.append(", if it builds", style="dim")
        if p.unfilled:
            out.append(f" ({waiting_for(p.unfilled)})", style="dim")
    return out


#: The footer's rows of checks: `Check.section` -> its label.
SECTIONS = {"dependency": "deps", "program": "programs", "hook": "after"}
MARKS = {"warning": ("! ", "yellow"), "error": ("✗ ", "red")}


def check_lines(checks: list[Check]) -> Table:
    """A grid: each check's name, then what is fine on one line (cut with "…"
    when narrow), then one line per problem, wrapped under it in full::

    [pumpkin]  at its expect · clean · pumpkin-solver is executable · main @ 5fab…
               ✗ dirty (in src/a.rs): the build will refuse; commit or stash, or
               pass --allow-dirty
    """
    grid = Table.grid(padding=(0, 1))
    grid.add_column(no_wrap=True)
    grid.add_column(ratio=1)
    for c in checks:
        # What it waits for first: it is what to do, and the end may be cut.
        fine = [waiting_for(c.waiting)] if c.waiting else []
        fine += [n.text for n in c.notes if n.level == "ok"]
        style = "" if c.notes else "dim"
        # Text, not a str: Rich would read "[name]" in a cell as markup.
        grid.add_row(
            Text(f"[{c.name}]"), Text(" · ".join(fine), style, no_wrap=True, overflow="ellipsis")
        )
        for n in c.notes:
            if n.level in MARKS:
                mark, style = MARKS[n.level]
                grid.add_row("", Text(mark + n.text, style))
    return grid


def escape(text: str) -> str:
    """For `Text.from_markup`: the config line's own brackets are not markup."""
    return text.replace("[", r"\[")
