"""One task in full, a section per thing it has; ``l`` pages its log."""

from __future__ import annotations

import shlex
from typing import ClassVar

from rich import box
from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Collapsible, Footer, Static

from scut.tui import clipboard, details
from scut.tui.states import STATE_STYLES
from scut.wrap import OUTCOME_FILE


def _fact_grid(facts: tuple[details.Fact, ...]) -> Table:
    """Labels on the left, dim; values on the right, red when something is wrong."""
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="dim", no_wrap=True)
    grid.add_column(overflow="fold")
    for f in facts:
        grid.add_row(f.label, Text(f.value, style="bold red" if f.bad else ""))
    return grid


def _factor_table(factors: tuple[details.FactorLevel, ...]) -> Table:
    tokens = any(f.tokens for f in factors)
    table = Table(
        box=box.SIMPLE_HEAD, show_edge=False, padding=(0, 1), header_style="dim", pad_edge=False
    )
    table.add_column("factor")
    table.add_column("level", style="bold")
    if tokens:
        table.add_column("tokens", overflow="fold")
    for f in factors:
        table.add_row(f.name, f.level, *([shlex.join(f.tokens)] if tokens else []))
    return table


def _command(argv: tuple[str, ...]) -> Text:
    """The argv as a shell line.  The wrapper is dim and the program starts a
    continuation line of its own, bold: that part is what differs between tasks,
    and the backslash keeps the whole pastable into a shell."""
    if "--" not in argv:  # the legacy schema: the command calls its own wrapper
        return Text(shlex.join(argv), style="bold")
    split = argv.index("--") + 1
    out = Text(shlex.join(argv[:split]) + " \\\n", style="dim")
    out.append("    " + shlex.join(argv[split:]), style="bold")
    return out


def _events_table(events: tuple[details.Event, ...]) -> Table:
    table = Table(
        box=box.SIMPLE_HEAD, show_edge=False, padding=(0, 1), header_style="dim", pad_edge=False
    )
    table.add_column("time", style="dim", no_wrap=True)
    table.add_column("type", style="bold", no_wrap=True)
    table.add_column("fields", overflow="fold")
    for e in events:
        fields = Text()
        for i, f in enumerate(e.fields):
            fields.append("  " if i else "")
            fields.append(f"{f.label}=", style="dim")
            fields.append(f.value)
        table.add_row(f"{e.at:%H:%M:%S.%f}"[:-3] if e.at else "", e.type, fields)
    return table


def _dependency_table(deps: tuple[details.Dependency, ...]) -> Table:
    """One row per checked file.  The sha256 is cut to 12 characters, as scut's
    messages cut it; a changed file gets a ``found`` column, in red."""
    changed = any(d.changed for d in deps)
    table = Table(
        box=box.SIMPLE_HEAD, show_edge=False, padding=(0, 1), header_style="dim", pad_edge=False
    )
    table.add_column("dependency", no_wrap=True)
    table.add_column("path", overflow="fold")
    table.add_column("sha256", no_wrap=True)
    if changed:
        table.add_column("found", no_wrap=True)
    for d in deps:
        style = "bold red" if d.changed else ""
        found = (d.found or "missing")[:12] if d.changed else ""
        table.add_row(
            Text(d.name, style=style),
            d.path,
            d.sha256[:12],
            *([Text(found, style=style)] if changed else []),
        )
    return table


def _dependencies(deps: tuple[details.Dependency, ...]) -> Collapsible:
    """Collapsed while every file is as expected: then it says the same in every
    run.  Open when one changed, since that is why the run ended."""
    changed = sum(d.changed for d in deps)
    state = f"{changed} changed" if changed else "unchanged"
    return Collapsible(
        Static(_dependency_table(deps)),
        title=f"dependencies · {len(deps)}, {state}",
        collapsed=not changed,
    )


class DetailsScreen(ModalScreen[None]):
    """One task in full, a section per thing it has; ``l`` pages its log."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape,q", "dismiss", "close"),
        Binding("l", "app.page_log", "log in $PAGER"),
        Binding("c", "copy_command", "copy command"),
    ]
    CSS_PATH = "task.tcss"

    def __init__(self, task: details.TaskDetails) -> None:
        super().__init__()
        self.shown = task

    def compose(self) -> ComposeResult:
        d = self.shown
        with VerticalScroll(id="details"):
            yield Static(self._header())
            yield self._section("command", _command(d.argv))
            # Events first: the program's own account of the run, in the shape
            # its author chose, is what one opens a task to read.
            if d.events_file:
                yield self._section(
                    f"events · {d.events_file.name} · last {len(d.events)}", _events_table(d.events)
                )
            if d.outcome is None:
                yield self._section(
                    OUTCOME_FILE, Text("not yet: the run has not ended", style="dim")
                )
            elif d.dependencies:
                with Vertical(classes="section") as section:
                    section.border_title = OUTCOME_FILE
                    yield Static(_fact_grid(d.outcome))
                    yield _dependencies(d.dependencies)
            else:
                yield self._section(OUTCOME_FILE, _fact_grid(d.outcome))
            for log in d.logs:
                yield self._section(
                    f"{log.name} · last {len(log.lines)} lines", Text("\n".join(log.lines))
                )
            if d.slurm_logs:
                note = Text(
                    "no stdout/stderr in the run dir (no --redir, or not started)\n", style="dim"
                )
                note.append("\n".join(map(str, d.slurm_logs)))
                yield self._section("submitit logs", note)
        yield Footer()

    def _header(self) -> RenderableType:
        d, v = self.shown, self.shown.view
        title = Text(d.id, style="bold")
        title.append("  ")
        title.append(f" {v.state} ", style=f"{STATE_STYLES.get(v.state, '')} reverse")
        if v.detail:
            title.append(f"  {v.detail}", style="dim")
        grid = _fact_grid(d.facts)
        if d.factors:
            grid.add_row("factors", _factor_table(d.factors))
        return Group(title, Text(), grid, Text())

    @staticmethod
    def _section(title: str, body: RenderableType) -> Static:
        widget = Static(body, classes="section")
        widget.border_title = title
        return widget

    def action_copy_command(self) -> None:
        # OSC 52, which the terminal may ignore and which cannot be detected
        # (docs/view.rst, "Copying"): so say what was sent, not that it arrived.
        self.app.copy_to_clipboard(shlex.join(self.shown.argv))
        hint = clipboard.tmux_hint()
        if hint:
            self.notify(
                hint, title="command sent, but tmux will not pass it on", severity="warning"
            )
        else:
            self.notify("command sent to the terminal's clipboard (OSC 52)")
