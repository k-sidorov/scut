"""Which log of a task to read."""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar

from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Label, OptionList
from textual.widgets.option_list import Option

from scut.tui.archive import human_size


class LogPicker(ModalScreen[list[Path] | None]):
    """The task's log files, and "all of them"; the answer is what to open, or None."""

    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape,q", "dismiss", "close")]

    def __init__(self, logs: list[Path]) -> None:
        super().__init__()
        self.logs = logs

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label("Read which log?")
            yield OptionList(
                Option("all of them, one after the other (what `l` in the table opens)", id="all"),
                *(Option(_describe(p), id=str(i)) for i, p in enumerate(self.logs)),
            )

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(
            self.logs if event.option_id == "all" else [self.logs[int(event.option_id or 0)]]
        )


def _describe(path: Path) -> str:
    try:
        size = human_size(path.stat().st_size)
    except OSError:
        size = "?"
    return f"{path.name:<28} {size:>9}"
