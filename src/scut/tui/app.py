"""``scut view``: one campaign, full-screen, refreshed in the background.

Orchestration only: the screens it pushes are in `scut.tui.modals`, its layout
in ``app.tcss``.  With them, the only code that imports Textual (see `scut.tui`).  It lays out what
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
Its actions (``s`` submit more, ``c`` collect, ``A`` abort) run the ordinary
``scut`` commands as subprocesses, after a confirmation, so every rule about
submitting, collecting and aborting stays in one place: those commands.  Abort
cannot be undone, so it asks for more than a yes (`AbortScreen`).

A campaign that has ended has a summary of its outcomes (`scut.postprocess`);
the first read then takes them from it, two reads instead of one per task, and
the viewer says so, since the outcomes are then as of the summary.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from collections import Counter
from pathlib import Path, PurePath
from typing import Any, ClassVar

from rich.cells import cell_len
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal
from textual.coordinate import Coordinate
from textual.widgets import (
    DataTable,
    Footer,
    Input,
    Static,
    TabbedContent,
    TabPane,
)

from scut import __version__, archive, clock, host
from scut import abort as scut_abort
from scut.model import Task
from scut.selection import FILTER_KEYS, STATE_FILTERS, TaskSelection, factor_names
from scut.snapshot.model import Arm, Snapshot, TaskView
from scut.snapshot.poller import Poller
from scut.tasks import task_argv

from . import details, text
from .modals.abort import AbortScreen
from .modals.archive import ArchiveScreen
from .modals.collect import CollectForm
from .modals.command import CommandScreen
from .modals.confirm import ConfirmScreen
from .modals.copying import send_to_clipboard
from .modals.help import HELP, HelpScreen
from .modals.logs import LogPicker
from .modals.menu import TaskMenu
from .modals.task import DetailsScreen
from .states import styled_state


def table_columns(plan: bool, identity: details.IdentityColumns) -> tuple[str, ...]:
    """The task table's columns, the same identity in the plan and in a run.

    A task is named by one column per part of its id: its program, a column for each
    factor of the config, its input set and its run name.  The keys of ``factor=level``
    are then in the header once, not in every row (about 15 columns narrower for a config
    with 4 factors than one id column), and the table can be sorted by a factor.  What
    only one view has follows: the position in the plan, the state and where it ran in a
    run.  The identity can be wider than the terminal; the table scrolls sideways.
    """
    names = identity.headers
    return (*names, "#") if plan else (*names, "state", "node", "elapsed", "reason / exit")


class ViewApp(App[int]):
    TITLE = "scut view"
    CSS_PATH: ClassVar[list[str | PurePath]] = [
        "app.tcss",
        "modals/dialog.tcss",
        "modals/abort.tcss",
    ]
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("q", "quit", "quit"),
        Binding("slash", "filter", "filter"),
        Binding("f", "state(1)", "state"),
        Binding("F", "state(-1)", "state", show=False),
        Binding("t", "next_tab", "tabs"),
        Binding("r", "refresh", "refresh"),
        Binding("o", "operations", "task operations"),
        Binding("z", "archive_shown", "archive shown"),
        Binding("l", "page_log", "logs"),
        Binding("s", "submit_more", "submit more"),
        Binding("c", "collect", "collect"),
        Binding("A", "abort", "abort campaign"),
        Binding("question_mark", "help", "help"),
    ]

    def __init__(self, tasks_path: Path, *, slurm: bool, interval: float) -> None:
        super().__init__()
        self.tasks_path = tasks_path
        self.interval = interval
        self.poller = Poller(tasks_path, slurm=slurm, schedules=True)
        self.snapshot: Snapshot | None = None
        #: ``ABORTED.json``, if the campaign was aborted; read with each snapshot.
        self.aborted: scut_abort.AbortRecord | None = None
        self.state_filter = 0
        self.query_text = ""
        self.plan_mode: bool | None = None
        self._shown: list[TaskView] = []
        self._rows: list[tuple[Any, ...]] = []
        #: The columns the task table has now; it is rebuilt when they change.
        self._columns: tuple[str, ...] = ()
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
                    yield Input(
                        placeholder="filter: words, or column=… (state=, set=, a factor)",
                        id="filter",
                    )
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
            self.aborted = self._read_aborted()
        except Exception as e:  # shown, then retried at the next refresh
            self.call_from_thread(self._show_error, e)
            return
        finally:
            self._reading = False
        self.call_from_thread(self.show, snap)

    def _read_aborted(self) -> scut_abort.AbortRecord | None:
        """The campaign's abort record; a file that cannot be read is no record."""
        try:
            return scut_abort.read(self.tasks_path)
        except (OSError, ValueError):
            return None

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
        if self.aborted is not None:
            lines = [f"ABORTED: {self.aborted.describe()}", scut_abort.REMEDY, *lines]
        if self.poller.summarised:
            lines.append(
                f"{self.poller.summarised:,} outcomes are from the campaign's summary.json, "
                "not from the run directories"
            )
        body = Text()
        for i, line in enumerate(lines):
            red = "(!)" in line or line.startswith(("missing:", "ABORTED"))
            style = "bold red" if red else "dim" if "summary.json" in line else ""
            body.append(line + ("\n" if i < len(lines) - 1 else ""), style=style)
        self.query_one("#summary", Static).update(body)

    def _draw_states(self) -> None:
        parts = Text()
        for i, name in enumerate(STATE_FILTERS):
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
        identity = details.IdentityColumns.of(snap.tasks)
        columns = table_columns(plan, identity)
        if columns != self._columns:
            table.clear(columns=True)
            table.add_columns(*columns)
            self._columns = columns
            self._rows = []
            self._shown = []
        if plan != self.plan_mode:
            self.plan_mode = plan
            self.query_one("#preview", Static).display = plan
        selection = self._selection(identity.factors)
        shown = [v for v in snap.tasks if selection(v)]
        rows: list[tuple[Any, ...]] = [
            (*identity.cells(v), str(v.index))
            if plan
            else (
                *identity.cells(v),
                styled_state(v),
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

    def _selection(self, factors: tuple[str, ...]) -> TaskSelection:
        """What the table shows now: the state tab and the typed filter."""
        return TaskSelection.parse(self.query_text, STATE_FILTERS[self.state_filter], factors)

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
        per_node: dict[str, Counter[Arm]] = {}
        for v in snap.tasks:
            if v.node:
                per_node.setdefault(v.node, Counter())[v.arm] += 1
        table.clear(columns=True)
        table.add_columns("node", *(a.describe() for a in arms), "total")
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
        self.state_filter = (self.state_filter + step) % len(STATE_FILTERS)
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
            if self.snapshot is None:
                return  # the factors are not known yet, and there is nothing to filter
            factors = factor_names(self.snapshot.tasks)
            q = self._selection(factors)
            if q.unknown:
                keys = ", ".join(dict.fromkeys((*FILTER_KEYS, *factors)))
                self.notify(f"unknown filter key(s) {', '.join(q.unknown)}; try {keys}")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "filter":
            # On Enter, not per keystroke: "state=failed|killed" passes through "state=failed".
            tasks = () if self.snapshot is None else self.snapshot.tasks
            if hint := self._selection(factor_names(tasks)).hint:
                self.notify(hint)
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
        self._page(details.log_files(task, self.tasks_path))

    def _page(self, logs: list[Path]) -> None:
        if not logs:
            self.notify("no log for this task yet", severity="warning")
            return
        pager = shlex.split(os.environ.get("PAGER") or "less")
        if Path(pager[0]).name == "less":
            pager += ["+G"]  # the end is where a log says what went wrong
        with self.suspend():
            subprocess.run([*pager, *map(str, logs)], check=False)

    # --- operations on the highlighted task, or on the tasks shown ----------

    def action_operations(self) -> None:
        got = self._highlighted()
        if got is None:
            return
        _, view = got
        self.push_screen(TaskMenu(view.id), self._operate)

    def _describe_shown(self) -> str:
        """The tasks the table shows, in words: what an archive of "shown" holds."""
        state = STATE_FILTERS[self.state_filter]
        how = [f"state: {state}"] if state != "all" else []
        if self.query_text:
            how.append(f"filter: {self.query_text}")
        n = len(self._shown)
        return f"{n:,} task{'' if n == 1 else 's'}" + (f" ({', '.join(how)})" if how else "")

    def _operate(self, what: str | None) -> None:
        """Do what `TaskMenu` was asked for, on the task under the cursor."""
        got = self._highlighted()
        if what is None or got is None:
            return
        task, view = got
        run_dir = task["run_dir"]
        if what == "path":
            send_to_clipboard(self, run_dir, "run directory")
        elif what == "command":
            send_to_clipboard(self, shlex.join(task_argv(task, self.poller.data())), "command")
        elif what == "log":
            logs = details.log_files(task, self.tasks_path)
            if len(logs) > 1:

                def picked(chosen: list[Path] | None) -> None:
                    if chosen:  # None: closed without choosing
                        self._page(chosen)

                self.push_screen(LogPicker(logs), picked)
            else:
                self._page(logs)
        elif what == "archive":
            self.push_screen(
                ArchiveScreen(
                    archive.ArchiveJob.for_tasks([task], self.tasks_path, "this run", view.id)
                )
            )

    def action_archive_shown(self) -> None:
        """Archive the tasks the table shows now: the filter is what picks them."""
        if not self._shown:
            self.notify("no task is shown: nothing to archive", severity="warning")
            return
        tasks = self.poller.data()["tasks"]
        self.push_screen(
            ArchiveScreen(
                archive.ArchiveJob.for_tasks(
                    (tasks[v.index] for v in self._shown),
                    self.tasks_path,
                    f"the {self._describe_shown()}",
                    f"{self.tasks_path.resolve().parent.name}-{len(self._shown)}-runs",
                )
            )
        )

    # --- actions: the ordinary commands, after a confirmation ---------------

    def _scut(self, *argv: str) -> list[str]:
        return [sys.executable, "-m", "scut.cli", *argv]

    def action_submit_more(self) -> None:
        if self.aborted is not None:
            self.notify(
                f"this campaign was aborted and is not resumed; {scut_abort.REMEDY}",
                severity="warning",
            )
            return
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

    def action_abort(self) -> None:
        snap = self.snapshot
        if snap is None or snap.loading is not None:
            self.notify("still reading the campaign: wait for the counts", severity="warning")
            return
        if self.aborted is not None:
            self.notify(f"already {self.aborted.describe()}")
            return
        if not host.has_slurm():
            self.notify(
                "scut abort cancels Slurm jobs, and this machine has no Slurm. "
                "A local run is stopped with `kill`, which puts its tasks back to pending.",
                severity="warning",
            )
            return
        effects = details.AbortEffects.of(snap)
        if not effects.to_abort:
            self.notify("nothing to abort: every task has finished")
            return

        def argv_for(reason: str) -> list[str]:
            argv = self._scut("abort", str(self.tasks_path))
            return [*argv, "--reason", reason] if reason else argv

        def confirmed(reason: str | None) -> None:
            if reason is not None:
                self.push_screen(CommandScreen(argv_for(reason)), self._after_command)

        self.push_screen(
            AbortScreen(self.tasks_path.resolve().parent.name, effects, argv_for), confirmed
        )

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
