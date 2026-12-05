"""A scut command's output, streamed as it runs."""

from __future__ import annotations

import shlex
import subprocess
import time
from pathlib import Path
from typing import ClassVar

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Label, RichLog, Static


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
