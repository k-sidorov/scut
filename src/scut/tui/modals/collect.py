"""The form ``c`` shows before ``scut collect``."""

from __future__ import annotations

from typing import ClassVar

from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label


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
