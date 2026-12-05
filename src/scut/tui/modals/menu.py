"""``o``: what can be done to the highlighted task, or to the tasks shown."""

from __future__ import annotations

from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Label, OptionList
from textual.widgets.option_list import Option


class TaskMenu(ModalScreen[str | None]):
    """One line per operation; the answer is the operation's name, or None.

    The operations themselves are the app's: this only asks which.  The first
    letter is the key, and Enter takes the line under the cursor.
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape,q", "dismiss", "close"),
        Binding("p", "pick('path')", show=False),
        Binding("c", "pick('command')", show=False),
        Binding("l", "pick('log')", show=False),
        Binding("a", "pick('archive')", show=False),
        Binding("s", "pick('archive_shown')", show=False),
    ]

    def __init__(self, task_id: str, shown: str) -> None:
        super().__init__()
        self.task_id = task_id
        #: The tasks the table shows now, in words: ``the 12 tasks shown (state: failed)``.
        self.shown = shown

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(Text(self.task_id, style="bold"))
            yield OptionList(
                Option("(p)ath: copy the run directory's path", id="path"),
                Option("(c)ommand: copy the command line, to rerun it by hand", id="command"),
                Option("(l)og: read one of its logs", id="log"),
                Option("(a)rchive this run: a .tgz of its directory", id="archive"),
                Option(f"archive (s)hown: a .tgz of {self.shown}", id="archive_shown"),
            )

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option_id)

    def action_pick(self, what: str) -> None:
        self.dismiss(what)
