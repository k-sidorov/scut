"""Archiving run directories, with a progress bar (`scut.archive` does the work)."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import ClassVar

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, Static

from scut import archive
from scut.archive import ArchiveJob, ArchiveResult, Cancelled, human_size, write
from scut.config import ScutError


def progress_bar(done: int, total: int, width: int = 40) -> str:
    """``████████░░░░`` for done of total: drawn in text, so it reads in any theme."""
    filled = width if total <= 0 else min(width, done * width // total)
    return "█" * filled + "░" * (width - filled)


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
        #: When the entries were counted and writing began, for the time left.
        self._began = 0.0
        #: A destination in a git repository that the user has been warned about,
        #: and so may be written to by pressing Archive again.
        self._warned: Path | None = None

    def compose(self) -> ComposeResult:
        n = len(self.job.run_dirs)
        with Vertical(id="dialog"):
            yield Label(Text(f"Archive {self.job.label}", style="bold"))
            yield Static(
                f"{n:,} run director{'y' if n == 1 else 'ies'} and tasks.json, as a gzipped tar.  "
                "A task that has not run has no directory and is skipped; pickle files are "
                "left out.  An existing file is never overwritten."
            )
            yield Input(value=str(archive.default_directory() / self.job.default_name), id="dest")
            yield Static(id="warning")
            with Horizontal(classes="buttons", id="form-buttons"):
                yield Button("Archive", id="start", variant="primary")
                yield Button("Cancel", id="cancel")
            yield Static(id="bar")
            yield Static(id="status")

    def on_mount(self) -> None:
        self.query_one("#bar", Static).display = False
        self.query_one("#dest", Input).focus()
        self._warn(self.query_one("#dest", Input).value)

    def on_unmount(self) -> None:
        self._cancel_requested.set()  # a thread must not carry on writing for a screen that is gone

    def on_input_changed(self, event: Input.Changed) -> None:
        self._warn(event.value)

    def _repository(self, name: str) -> Path | None:
        """The git repository the archive would be written into, if any."""
        if not name.strip():
            return None
        return archive.git_root(Path(name.strip()).expanduser().parent)

    def _warn(self, name: str) -> None:
        repo = self._repository(name)
        self.query_one("#warning", Static).update(
            Text(
                f"{repo} is a git repository: a file here makes it dirty, and scut checks "
                "the code it runs.  Archive again to write it there anyway.",
                style="bold yellow",
            )
            if repo
            else ""
        )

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
        for widget in ("#dest", "#form-buttons", "#warning"):
            self.query_one(widget).display = shown
        self.query_one("#bar", Static).display = not shown

    def _start(self) -> None:
        if self._archiving:
            return
        name = self.query_one("#dest", Input).value.strip()
        if not name:
            self.notify("say where to write it", severity="error")
            return
        dest = Path(name).expanduser()
        if self._repository(name) and self._warned != dest:
            self._warned = dest  # the warning is on screen already; a second press means it
            self.query_one("#status", Static).update("not written yet: see the warning above")
            return
        self._archiving = True
        self._cancel_requested.clear()
        self._began = 0.0
        self._form(shown=False)
        self.query_one("#bar", Static).update("")
        self.query_one("#status", Static).update("counting what there is to archive…")
        self._write(dest)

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
        self._draw_bar(done, total)

    def _draw_bar(self, done: int, total: int) -> None:
        """A bar of blocks (Textual's own is invisible in some themes), the share, the time left."""
        if not self._began:
            self._began = time.monotonic()  # the first report comes when counting is over
        share = 100 * done // total if total else 100
        left = ""
        if 0 < done < total:
            seconds = (time.monotonic() - self._began) * (total - done) / done
            left = f"   about {int(seconds) // 60}:{int(seconds) % 60:02d} left"
        self.query_one("#bar", Static).update(Text(progress_bar(done, total), style="green"))
        self.query_one("#status", Static).update(f"{share}%   {done:,} of {total:,} entries{left}")

    def _failed(self, message: str) -> None:
        """Back to the form: a name that exists is the usual reason, and is quick to change."""
        self._archiving = False
        self._form(shown=True)
        self.query_one("#status", Static).update(Text(message, style="bold red"))
        self.query_one("#dest", Input).focus()

    def _done(self, result: ArchiveResult) -> None:
        self._archiving = False
        self._draw_bar(result.members, result.members)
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
