"""``A``: the one question in the viewer that cannot be taken back.

Aborting kills what is running and gives up on everything not finished, for
good: `scut.abort` never resumes a campaign, since what was cancelled left
partial output in its run dirs.  So where ``s`` and ``c`` ask yes or no, this
says what will happen in numbers, asks for a reason to keep in ``ABORTED.json``,
and wants the word ``abort`` typed; ``y`` or Enter alone does nothing.
"""

from __future__ import annotations

import shlex
from collections.abc import Callable
from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, Static

from scut import abort as scut_abort
from scut.tui.details import AbortEffects

#: What has to be typed before the button works.
CONFIRM_WORD = "abort"


class AbortScreen(ModalScreen[str | None]):
    """Dismisses with the reason (maybe empty) once the word is typed, else with None.

    `argv_for` gives the command for a reason: it is shown as it will run, and
    follows what is typed.  Running it is the caller's.
    """

    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "cancel", "cancel")]

    def __init__(
        self, campaign: str, effects: AbortEffects, argv_for: Callable[[str], list[str]]
    ) -> None:
        super().__init__()
        self.campaign = campaign
        self.effects = effects
        self.argv_for = argv_for

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="dialog", classes="danger"):
            yield Static(
                Text(f" ABORT {self.campaign}? THIS CANNOT BE UNDONE ", style="bold white on red")
            )
            yield Static(self._what_happens(), id="effects")
            yield Label("Reason, kept in ABORTED.json (optional):")
            yield Input(id="reason", compact=True)
            yield Label(f"Type {CONFIRM_WORD} to confirm:")
            yield Input(id="confirm", placeholder=CONFIRM_WORD, compact=True)
            yield Static(self._command(""), id="command")
            with Horizontal(classes="buttons"):
                yield Button("Abort the campaign", id="go", variant="error", disabled=True)
                yield Button("Cancel (Esc)", id="cancel")

    def on_mount(self) -> None:
        self.query_one("#reason", Input).focus()

    def _what_happens(self) -> Text:
        e = self.effects
        body = Text()
        for number, line in (
            (e.in_slurm, "queued or running: cancelled in Slurm (a running task gets SIGTERM)"),
            (e.not_submitted, "not submitted yet: marked aborted, never run"),
            (e.missing, "gone from the queue without a result: marked aborted"),
        ):
            if number:
                body.append(f"  {number:>7,d} tasks  {line}\n")
        body.append(f"  {e.kept:>7,d} tasks  finished: their results are kept\n", style="green")
        body.append(
            "\nThe campaign is then closed for good: it cannot be resumed, submitted or "
            f"extended. To go on you must `scut build` a new campaign and start over. "
            f"({scut_abort.REMEDY})",
            style="bold",
        )
        return body

    def _command(self, reason: str) -> Text:
        return Text("$ " + shlex.join(self.argv_for(reason.strip())), style="bold")

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "reason":
            self.query_one("#command", Static).update(self._command(event.value))
        else:
            self.query_one("#go", Button).disabled = not self._confirmed()

    def _confirmed(self) -> bool:
        return self.query_one("#confirm", Input).value.strip().lower() == CONFIRM_WORD

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "reason":
            self.query_one("#confirm", Input).focus()
        elif self._confirmed():
            self._go()
        else:
            self.notify(f"type {CONFIRM_WORD} to confirm, or Esc to cancel", severity="warning")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "go" and self._confirmed():
            self._go()
        else:
            self.dismiss(None)

    def _go(self) -> None:
        self.dismiss(self.query_one("#reason", Input).value.strip())

    def action_cancel(self) -> None:
        self.dismiss(None)
