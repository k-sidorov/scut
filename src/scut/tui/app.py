"""``scut view``: one campaign, full-screen, refreshed in the background.

The only module that imports Textual (see `scut.tui`).  It lays out what
`scut.snapshot` works out and `scut.tui.details` formats, and keeps no state
of its own: everything on screen comes from files and Slurm, so a dropped SSH
connection costs nothing but reopening it.

Two modes, one table:

* **Plan**, before anything has run: every task, with the resolved command
  line of the highlighted one underneath, so checking a representative of
  each arm takes a few key presses (``/`` then ``arm=...``).
* **Run**: the same table with state, node, elapsed time and Slurm's reason.

A large campaign on a busy cluster filesystem can take a minute or more to
read (one ``outcome.json`` per task), so the first read is shown as it goes:
the whole table at once, its tasks' states filled in from the top while a
progress line stands where the counts and arms will be (`Poller.refresh`).

It is read-only: it never writes ``tasks.json`` and never takes its lock.
Its actions (``s`` submit more, ``c`` collect) run the ordinary ``scut``
commands as subprocesses, after a confirmation, so every rule about submitting
and collecting stays in one place: those commands.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, ClassVar

from rich import box
from rich.cells import cell_len
from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.coordinate import Coordinate
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Collapsible,
    DataTable,
    Footer,
    Input,
    Label,
    RichLog,
    Static,
    TabbedContent,
    TabPane,
)

from scut import __version__, clock, host
from scut.model import Task
from scut.snapshot.model import Snapshot, TaskView
from scut.snapshot.poller import Poller
from scut.tasks import task_argv
from scut.wrap import OUTCOME_FILE

from . import details, text

#: How each effective state is drawn; NO_COLOR is honoured by Textual itself.
STATE_STYLES = {
    "pending": "dim",
    "interrupted": "yellow",
    "submitted": "",
    "queued": "yellow",
    "running": "cyan",
    "done": "green",
    "failed": "bold red",
    "killed": "magenta",
    "missing": "bold red reverse",
    "reading": "dim italic",
}

PLAN_COLUMNS = ("#", "task", "arm", "input")
RUN_COLUMNS = ("task", "state", "node", "elapsed", "reason / exit")

HELP = """\
scut view: one campaign, refreshed every {interval:.0f}s (r: now, but squeue is
asked at most every {floor}s whatever you press).

  ↑/↓ PgUp/PgDn   move           Enter   details of the task
  /               filter         Esc     clear the filter / close
  f / F           next/previous state (all, failed, missing, running, ...)
  t               next tab (Tasks, Nodes, Schedules)
  l               the task's log in $PAGER
  s               submit more (`scut submit`), after a confirmation
  c               collect products (`scut collect`), after a form
  q               quit

Filters: words match the task id; key=glob matches a field:
  arm=solve/seed=1   state=failed   set=hard   input=hard/i00*   node=gpu-*

Nothing here is saved: quit and reopen whenever.  On a cluster, run it inside
tmux, so a dropped SSH connection does not take it with it.
"""


def _styled_state(v: TaskView) -> Text:
    label = f"{v.state}:{v.detail}" if v.state == "missing" else v.state
    return Text(label, style=STATE_STYLES.get(v.state, ""))


class HelpScreen(ModalScreen[None]):
    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape,q,question_mark", "dismiss", "close")]

    def __init__(self, body: str) -> None:
        super().__init__()
        self.body = body

    def compose(self) -> ComposeResult:
        yield VerticalScroll(Static(self.body), id="dialog")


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
    DEFAULT_CSS = """
    DetailsScreen #details { width: 95%; height: 95%; border: thick $primary;
                             background: $surface; padding: 0 1; }
    DetailsScreen .section { height: auto; padding: 0 1;
                             border: round $primary 50%; border-title-color: $text-muted; }
    DetailsScreen Collapsible { border-top: none; padding: 0; margin-top: 1;
                                background: transparent; }
    DetailsScreen Collapsible Contents { padding: 0 0 0 2; }
    """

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
        # OSC 52: works over SSH and in tmux (with set-clipboard on), which is
        # where a task gets rerun by hand.
        self.app.copy_to_clipboard(shlex.join(self.shown.argv))
        self.notify("command copied to the clipboard")


class ConfirmScreen(ModalScreen[bool]):
    """Yes or no, with the exact command that would run."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape,n", "no", "no"),
        Binding("y", "yes", "yes"),
    ]

    def __init__(self, question: str, argv: list[str]) -> None:
        super().__init__()
        self.question = question
        self.argv = argv

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self.question)
            yield Static(Text("$ " + shlex.join(self.argv), style="bold"))
            with Horizontal(classes="buttons"):
                yield Button("Run (y)", id="yes", variant="primary")
                yield Button("Cancel (n)", id="no")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_yes(self) -> None:
        self.dismiss(True)

    def action_no(self) -> None:
        self.dismiss(False)


class CollectForm(ModalScreen[dict[str, str] | None]):
    """``scut collect``'s three options; the command itself checks them."""

    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "cancel", "cancel")]

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label("scut collect: where to put every produced task's product")
            yield Input(placeholder="--into DIR (required)", id="into")
            yield Input(placeholder="--product NAME (default: the only one)", id="product")
            yield Input(placeholder="--suffix, e.g. .fzn (default: none)", id="suffix")
            with Horizontal(classes="buttons"):
                yield Button("Next", id="ok", variant="primary")
                yield Button("Cancel", id="cancel")

    def _values(self) -> dict[str, str]:
        return {w.id or "": w.value.strip() for w in self.query(Input)}

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        self._finish()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "ok":
            self._finish()
        else:
            self.dismiss(None)

    def _finish(self) -> None:
        values = self._values()
        if not values["into"]:
            self.notify("--into is required", severity="error")
            self.query_one("#into", Input).focus()
            return
        self.dismiss(values)

    def action_cancel(self) -> None:
        self.dismiss(None)


class CommandScreen(ModalScreen[None]):
    """A scut command's output, streamed as it runs.

    With `log`, the command is detached (its own session, output to that
    file) and the file is followed instead: a local run must outlive the
    viewer, and a pipe to a viewer that has quit would break its logging.
    """

    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape,q", "dismiss", "close")]

    def __init__(self, argv: list[str], log: Path | None = None) -> None:
        super().__init__()
        self.argv = argv
        self.log_file = log

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(Text("$ " + shlex.join(self.argv), style="bold"))
            if self.log_file is not None:
                yield Static(f"output: {self.log_file} (it carries on if you close this)")
            yield RichLog(id="output", wrap=True, markup=False)
            yield Label("running…", id="state")

    def on_mount(self) -> None:
        self.run_command()

    def _say(self, line: str) -> None:
        self.app.call_from_thread(self.query_one("#output", RichLog).write, line)

    @work(thread=True)
    def run_command(self) -> None:
        try:
            code = self._piped() if self.log_file is None else self._detached(self.log_file)
        except OSError as e:
            self._say(f"could not start: {e}")
            return
        if code is not None:
            self.app.call_from_thread(
                self.query_one("#state", Label).update, f"exited {code} -- Esc to close"
            )

    def _piped(self) -> int:
        proc = subprocess.Popen(
            self.argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
        )
        assert proc.stdout is not None  # noqa: S101 -- narrowing
        for line in proc.stdout:
            self._say(line.rstrip("\n"))
        return proc.wait()

    def _detached(self, log: Path) -> int | None:
        """Start, then follow `log` until the command exits or this screen closes."""
        from textual.worker import get_current_worker

        worker = get_current_worker()
        with log.open("ab") as out:
            proc = subprocess.Popen(
                self.argv,
                stdout=out,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        with log.open(encoding="utf-8", errors="replace") as fh:
            while not worker.is_cancelled:
                line = fh.readline()
                if line:
                    self._say(line.rstrip("\n"))
                    continue
                if proc.poll() is not None:
                    return proc.returncode
                time.sleep(0.3)
        return None


class ViewApp(App[int]):
    TITLE = "scut view"
    CSS = """
    Screen { overflow: hidden; }
    #tabs, TabPane { height: 1fr; }
    #top { height: 1; background: $boost; padding: 0 1; }
    #summary { height: auto; max-height: 40%; overflow-y: auto; padding: 0 1;
               border: round $primary; }
    #filterbar { height: auto; }
    #states { width: auto; padding: 0 1; }
    #filter { width: 1fr; display: none; }
    #filter.shown { display: block; }
    #preview { height: auto; max-height: 6; padding: 0 1; border-top: solid $primary; }
    DataTable { height: 1fr; }
    #dialog { width: 90%; height: auto; max-height: 90%; padding: 1 2;
              border: thick $primary; background: $surface; }
    #output { height: 20; }
    .buttons { height: auto; margin-top: 1; }
    ModalScreen { align: center middle; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("q", "quit", "quit"),
        Binding("slash", "filter", "filter"),
        Binding("f", "state(1)", "state"),
        Binding("F", "state(-1)", "state", show=False),
        Binding("t", "next_tab", "tabs"),
        Binding("r", "refresh", "refresh"),
        Binding("l", "page_log", "log"),
        Binding("s", "submit_more", "submit more"),
        Binding("c", "collect", "collect"),
        Binding("question_mark", "help", "help"),
    ]

    def __init__(self, tasks_path: Path, *, slurm: bool, interval: float) -> None:
        super().__init__()
        self.tasks_path = tasks_path
        self.interval = interval
        self.poller = Poller(tasks_path, slurm=slurm, schedules=True)
        self.snapshot: Snapshot | None = None
        self.state_filter = 0
        self.query_text = ""
        self.plan_mode: bool | None = None
        self._shown: list[TaskView] = []
        self._rows: list[tuple[Any, ...]] = []
        #: A read is under way; see `refresh_snapshot`.
        self._reading = False
        #: The newest partial snapshot of the first read.  The reading thread
        #: only sets it; the UI thread draws it on a timer.
        self._partial: Snapshot | None = None

    # --- layout -------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static(id="top")
        yield Static("reading tasks.json…", id="summary")
        with TabbedContent(id="tabs"):
            with TabPane("Tasks", id="tasks-tab"):
                with Horizontal(id="filterbar"):
                    yield Static(id="states")
                    yield Input(placeholder="filter: words, or arm=… state=… set=…", id="filter")
                yield DataTable(id="tasks", cursor_type="row", zebra_stripes=True)
                yield Static(id="preview")
            with TabPane("Nodes", id="nodes-tab"):
                yield DataTable(id="nodes", cursor_type="row")
            with TabPane("Schedules", id="schedules-tab"):
                yield Static(id="schedules")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#tasks", DataTable).focus()
        self._draw_states()
        # In-process only: it looks at an attribute, not at the filesystem.
        self._partial_timer = self.set_interval(0.25, self._draw_partial)
        self.refresh_snapshot()
        self.set_interval(self.interval, self.refresh_snapshot)

    # --- refreshing ---------------------------------------------------------

    def refresh_snapshot(self) -> None:
        """Read the campaign again in the background, unless a read is under way.

        A read can outlast the interval (a large campaign, a busy filesystem).
        Starting another one beside it only doubled the load that made it slow:
        a cancelled thread worker carries on regardless.
        """
        if self._reading:
            return
        self._reading = True
        self._read_snapshot()

    @work(thread=True, group="refresh")
    def _read_snapshot(self) -> None:
        """Off the UI thread: on Lustre/GPFS reading outcomes can take minutes.

        Only the first read reports as it goes; after that, the last complete
        snapshot stays on screen until the next one is ready.
        """
        progress = self._got_partial if self.snapshot is None else None
        try:
            snap = self.poller.refresh(progress)
        except Exception as e:  # shown, then retried at the next refresh
            self.call_from_thread(self._show_error, e)
            return
        finally:
            self._reading = False
        self.call_from_thread(self.show, snap)

    def _got_partial(self, snap: Snapshot) -> None:
        """On the reading thread: keep the newest, for `_draw_partial`.

        Not ``call_from_thread``, which would wait for the drawing: the first
        partial fills the whole table, and the reading can go on meanwhile.
        """
        self._partial = snap

    def _draw_partial(self) -> None:
        snap = self._partial
        if snap is None or snap is self.snapshot:
            return  # nothing new since the last tick
        if self.snapshot is None or self.snapshot.loading is not None:
            self.show(snap)  # never over a complete one

    def _show_error(self, e: Exception) -> None:
        self.query_one("#top", Static).update(Text(f"could not refresh: {e!r}", style="bold red"))

    def show(self, snap: Snapshot) -> None:
        self.snapshot = snap
        if snap.loading is None:
            self._partial_timer.stop()  # the first read is complete
        # Most useful first: at 80 columns the end is cut off.
        top = Text(f"{text.short_path(self.tasks_path)}   ")
        if snap.loading is not None:
            top.append("reading…", style="bold")
        else:
            top.append(f"refreshed {snap.taken_at[11:19]} (every {self.interval:.0f}s)")
        if snap.slurm.startswith("unavailable"):
            top.append(f"   Slurm: {snap.slurm}", style="bold red")
        elif snap.slurm == "off" and host.has_slurm():
            top.append("   Slurm: not asked (--no-slurm)", style="yellow")
        top.append(f"   [?] help   scut {__version__}", style="dim")
        self.query_one("#top", Static).update(top)
        self._draw_summary(snap)
        self._draw_tasks()
        self._draw_nodes(snap)
        self._draw_schedules(snap)

    def _draw_summary(self, snap: Snapshot) -> None:
        lines = text.summary(snap)
        if not snap.started:
            lines.insert(1, "plan: nothing has run yet; the table shows what will")
        body = Text()
        for i, line in enumerate(lines):
            style = "bold red" if "(!)" in line or line.startswith("missing:") else ""
            body.append(line + ("\n" if i < len(lines) - 1 else ""), style=style)
        self.query_one("#summary", Static).update(body)

    def _draw_states(self) -> None:
        parts = Text()
        for i, name in enumerate(details.STATE_FILTERS):
            style = "reverse bold" if i == self.state_filter else "dim"
            parts.append(f"[{name}]", style=style)
            parts.append(" ")
        if self.query_text:
            parts.append(f"  filter: {self.query_text}", style="bold")
        self.query_one("#states", Static).update(parts)

    def _draw_tasks(self) -> None:
        snap = self.snapshot
        if snap is None:
            return
        table = self.query_one("#tasks", DataTable)
        plan = not snap.started
        if plan != self.plan_mode:
            self.plan_mode = plan
            table.clear(columns=True)
            table.add_columns(*(PLAN_COLUMNS if plan else RUN_COLUMNS))
            self._rows = []
            self.query_one("#preview", Static).display = plan
        state = details.STATE_FILTERS[self.state_filter]
        shown = details.select(snap, self.query_text, state)
        rows: list[tuple[Any, ...]] = [
            (str(v.index), v.id, v.arm, v.input)
            if plan
            else (
                v.id,
                _styled_state(v),
                v.node,
                v.elapsed,
                "" if v.state == "missing" else v.detail,
            )
            for v in shown
        ]
        if rows == self._rows:
            return  # nothing changed: keep the table (and the cursor) as it is
        if len(rows) == len(self._rows) and all(
            a.id == b.id for a, b in zip(shown, self._shown, strict=True)
        ):
            self._update_cells(table, rows)
            self._shown, self._rows = shown, rows
            self._update_preview()
            return
        keep = self._highlighted_id()
        table.clear()
        for v, row in zip(shown, rows, strict=True):
            table.add_row(*row, key=v.id)
        self._shown, self._rows = shown, rows
        if keep is not None:
            try:
                table.move_cursor(row=table.get_row_index(keep))
            except Exception:  # filtered out since: stay at the top
                table.move_cursor(row=0)
        self._update_preview()

    def _update_cells(self, table: DataTable[Any], rows: list[tuple[Any, ...]]) -> None:
        """The same tasks in the same order: change only the cells that differ.

        This is how the first read fills in, and how a task that ends shows up.
        Clearing and adding tens of thousands of rows takes seconds each time,
        and moves the view back to the cursor.
        """
        columns = table.ordered_columns
        for i, (old, new) in enumerate(zip(self._rows, rows, strict=True)):
            if old == new:
                continue
            for j, (was, now) in enumerate(zip(old, new, strict=True)):
                if was != now:
                    # Widen a column for a wider value, never narrow it: told to
                    # fit a narrower one, Textual measures every cell of it again.
                    wider = cell_len(str(now)) > columns[j].content_width
                    table.update_cell_at(Coordinate(i, j), now, update_width=wider)

    def _draw_nodes(self, snap: Snapshot) -> None:
        table = self.query_one("#nodes", DataTable)
        arms = [a.arm for a in snap.arms]
        per_node: dict[str, Counter[str]] = {}
        for v in snap.tasks:
            if v.node:
                per_node.setdefault(v.node, Counter())[v.arm] += 1
        table.clear(columns=True)
        table.add_columns("node", *arms, "total")
        for node in sorted(per_node):
            c = per_node[node]
            table.add_row(node, *(str(c.get(a, 0)) for a in arms), str(sum(c.values())))
        if not per_node:
            table.add_row("(no task has a node yet)", *([""] * (len(arms) + 1)))

    def _draw_schedules(self, snap: Snapshot) -> None:
        if not snap.schedules:
            body = "no local schedules for this campaign (`scut submit --local --at`)"
        else:
            body = "\n".join(
                f"{s['state']:<12s} {s['scheduled_for'] or '?':<26s} {s['id']}\n"
                f"{'':12s} log {s['log']}"
                for s in snap.schedules
            )
        self.query_one("#schedules", Static).update(body)

    # --- the highlighted task ----------------------------------------------

    def _highlighted_id(self) -> str | None:
        table = self.query_one("#tasks", DataTable)
        if not self._shown or table.cursor_row is None:
            return None
        row = table.cursor_row
        return self._shown[row].id if 0 <= row < len(self._shown) else None

    def _highlighted(self) -> tuple[Task, TaskView] | None:
        tid = self._highlighted_id()
        if tid is None or self.snapshot is None:
            return None
        view = next(v for v in self._shown if v.id == tid)
        return self.poller.data()["tasks"][view.index], view

    def on_data_table_row_highlighted(self, _event: DataTable.RowHighlighted) -> None:
        self._update_preview()

    def _update_preview(self) -> None:
        if not self.plan_mode:
            return
        got = self._highlighted()
        preview = self.query_one("#preview", Static)
        if got is None:
            preview.update("")
            return
        task, _ = got
        preview.update(Text(shlex.join(task_argv(task, self.poller.data()))))

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id != "tasks":
            return
        got = self._highlighted()
        if got is None:
            return
        task, view = got
        self.push_screen(
            DetailsScreen(details.details(task, view, self.poller.data(), self.tasks_path))
        )

    # --- keys ---------------------------------------------------------------

    def action_refresh(self) -> None:
        if self._reading:
            self.notify("still reading the last refresh")
            return
        self.refresh_snapshot()

    def action_help(self) -> None:
        from scut.tui import MIN_INTERVAL

        self.push_screen(HelpScreen(HELP.format(interval=self.interval, floor=MIN_INTERVAL)))

    def action_state(self, step: int) -> None:
        self.state_filter = (self.state_filter + step) % len(details.STATE_FILTERS)
        self._draw_states()
        self._draw_tasks()

    def action_next_tab(self) -> None:
        tabs = self.query_one("#tabs", TabbedContent)
        order = ["tasks-tab", "nodes-tab", "schedules-tab"]
        tabs.active = order[(order.index(tabs.active) + 1) % len(order)]

    def action_filter(self) -> None:
        box = self.query_one("#filter", Input)
        box.add_class("shown")
        box.value = self.query_text
        box.focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "filter":
            self.query_text = event.value
            self._draw_states()
            self._draw_tasks()
            q = details.parse_query(event.value)
            if q.unknown:
                keys = ", ".join(details.FILTER_KEYS)
                self.notify(f"unknown filter key(s) {', '.join(q.unknown)}; try {keys}")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "filter":
            self._close_filter()

    def _close_filter(self) -> None:
        box = self.query_one("#filter", Input)
        box.remove_class("shown")
        self.query_one("#tasks", DataTable).focus()

    def key_escape(self) -> None:
        box = self.query_one("#filter", Input)
        if box.has_class("shown") or self.query_text:
            self.query_text = ""
            box.value = ""
            self._close_filter()
            self._draw_states()
            self._draw_tasks()

    def action_page_log(self) -> None:
        got = self._highlighted()
        if got is None:
            return
        task, _ = got
        logs = details.log_files(task, self.tasks_path)
        if not logs:
            self.notify("no log for this task yet", severity="warning")
            return
        pager = shlex.split(os.environ.get("PAGER") or "less")
        if Path(pager[0]).name == "less":
            pager += ["+G"]  # the end is where a log says what went wrong
        with self.suspend():
            subprocess.run([*pager, *map(str, logs)], check=False)

    # --- actions: the ordinary commands, after a confirmation ---------------

    def _scut(self, *argv: str) -> list[str]:
        return [sys.executable, "-m", "scut.cli", *argv]

    def action_submit_more(self) -> None:
        log = None
        if host.has_slurm():
            argv = self._scut("submit", str(self.tasks_path))
            question = "Submit pending tasks, as far as the quota allows?"
        else:
            jobs = max(1, (os.cpu_count() or 2) // 2)
            argv = self._scut("submit", "--local", "--jobs", str(jobs), str(self.tasks_path))
            stamp = clock.now().strftime("%Y%m%d-%H%M%S")
            log = self.tasks_path.parent / f"local-{stamp}.log"
            question = (
                f"Run the pending tasks here, {jobs} at a time?  The run carries on if you "
                f"quit the viewer; Ctrl-C does not reach it (stop it with `kill`, which "
                f"puts its tasks back to pending)."
            )

        def confirmed(yes: bool | None) -> None:
            if yes:
                self.push_screen(CommandScreen(argv, log), self._after_command)

        self.push_screen(ConfirmScreen(question, argv), confirmed)

    def _after_command(self, _result: None) -> None:
        self.refresh_snapshot()

    def action_collect(self) -> None:
        def filled(values: dict[str, str] | None) -> None:
            if not values:
                return
            argv = self._scut("collect", str(self.tasks_path), "--into", values["into"])
            if values["product"]:
                argv += ["--product", values["product"]]
            if values["suffix"]:
                argv += ["--suffix", values["suffix"]]

            def confirmed(yes: bool | None) -> None:
                if yes:
                    self.push_screen(CommandScreen(argv))

            self.push_screen(ConfirmScreen("Collect?", argv), confirmed)

        self.push_screen(CollectForm(), filled)


def run(tasks_path: Path, *, slurm: bool, interval: float) -> int:
    result = ViewApp(tasks_path, slurm=slurm, interval=interval).run()
    return result or 0
