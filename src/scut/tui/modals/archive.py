"""Archiving run directories, with a progress bar (`scut.tui.archive` does the work)."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import ClassVar

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, ProgressBar, Static

from scut.config import ScutError
from scut.tui.archive import ArchiveJob, ArchiveResult, Cancelled, human_size, write


class ArchiveScreen(ModalScreen[None]):
    """Where to write the archive, then how far it has got.

    Esc cancels a running archive (and removes what it wrote), and closes a
    finished one.  The work is in a thread, so the viewer keeps refreshing.
    """

    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "cancel", "cancel / close")]
    CSS_PATH = "archive.tcss"

    def __init__(self, job: ArchiveJob) -> None:
        super().__init__()
        self.job = job
        # Not `_stop` and `_running`: those are Textual's own, on every widget and
        # screen, and setting them stops the screen from working at all.
        self._cancel_requested = threading.Event()
        self._archiving = False

    def compose(self) -> ComposeResult:
        n = len(self.job.run_dirs)
        with Vertical(id="dialog"):
            yield Label(Text(f"Archive {self.job.label}", style="bold"))
            yield Static(
                f"{n:,} run director{'y' if n == 1 else 'ies'} and tasks.json, as a gzipped tar.  "
                "A task that has not run has no directory and is skipped; pickle files are "
                "left out.  Relative to where you started scut view; an existing file is "
                "never overwritten."
            )
            yield Input(value=self.job.default_name, id="dest")
            with Horizontal(classes="buttons", id="form-buttons"):
                yield Button("Archive", id="start", variant="primary")
                yield Button("Cancel", id="cancel")
            yield ProgressBar(id="bar", show_eta=True)
            yield Static(id="status")

    def on_mount(self) -> None:
        self.query_one("#bar", ProgressBar).display = False
        self.query_one("#dest", Input).focus()

    def on_unmount(self) -> None:
        self._cancel_requested.set()  # a thread must not carry on writing for a screen that is gone

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        self._start()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "start":
            self._start()
        else:
            self.action_cancel()

    def action_cancel(self) -> None:
        if self._archiving:
            self._cancel_requested.set()
            self.query_one("#status", Static).update("cancelling, and removing what was written…")
        else:
            self.dismiss(None)

    def _form(self, shown: bool) -> None:
        self.query_one("#dest", Input).display = shown
        self.query_one("#form-buttons").display = shown
        self.query_one("#bar", ProgressBar).display = not shown

    def _start(self) -> None:
        if self._archiving:
            return
        name = self.query_one("#dest", Input).value.strip()
        if not name:
            self.notify("say where to write it", severity="error")
            return
        self._archiving = True
        self._cancel_requested.clear()
        self._form(shown=False)
        self.query_one("#bar", ProgressBar).update(total=None, progress=0)
        self.query_one("#status", Static).update("counting what there is to archive…")
        self._write(Path(name).expanduser())

    @work(thread=True)
    def _write(self, dest: Path) -> None:
        def progress(done: int, total: int) -> None:
            self.app.call_from_thread(self._progress, done, total)

        try:
            result = write(self.job, dest, progress, self._cancel_requested.is_set)
        except Cancelled:
            self.app.call_from_thread(self.dismiss, None)
        except (ScutError, OSError) as e:
            self.app.call_from_thread(self._failed, str(e))
        else:
            self.app.call_from_thread(self._done, result)

    def _progress(self, done: int, total: int) -> None:
        self.query_one("#bar", ProgressBar).update(total=total, progress=done)
        self.query_one("#status", Static).update(f"{done:,} of {total:,} entries")

    def _failed(self, message: str) -> None:
        """Back to the form: a name that exists is the usual reason, and is quick to change."""
        self._archiving = False
        self._form(shown=True)
        self.query_one("#status", Static).update(Text(message, style="bold red"))
        self.query_one("#dest", Input).focus()

    def _done(self, result: ArchiveResult) -> None:
        self._archiving = False
        self.query_one("#bar", ProgressBar).update(total=result.members, progress=result.members)
        skipped = f"; {result.not_run:,} had not run" if result.not_run else ""
        if result.pickles:
            skipped += f"; {result.pickles:,} pickle files left out"
        self.query_one("#status", Static).update(
            Text(
                f"wrote {result.path.resolve()}\n{human_size(result.size)}, "
                f"{result.members:,} entries{skipped}.  Esc closes.",
                style="green",
            )
        )
