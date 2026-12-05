"""``o``: what can be done to the highlighted task."""

from __future__ import annotations

from typing import ClassVar

from rich.errors import StyleSyntaxError
from rich.style import Style
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Label, OptionList
from textual.widgets.option_list import Option

#: ``(key, answer, what it does)``, in the order shown.
OPERATIONS = (
    ("p", "path", "copy the run directory's path"),
    ("c", "command", "copy the command line, to rerun it by hand"),
    ("l", "log", "read one of its logs"),
    ("a", "archive", "archive this run: a .tgz of its directory"),
)


class TaskMenu(ModalScreen[str | None]):
    """One line per operation; the answer is the operation's name, or None.

    The operations themselves are the app's: this only asks which.  Each line
    starts with its key, drawn as the footer draws keys, and Enter takes the
    line under the cursor.  What acts on the whole filter (archiving every
    task shown) is not here: it is not about this task, and is in the footer.
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape,q", "dismiss", "close"),
        *(Binding(key, f"pick('{answer}')", show=False) for key, answer, _ in OPERATIONS),
    ]

    def __init__(self, task_id: str) -> None:
        super().__init__()
        self.task_id = task_id

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(Text(self.task_id, style="bold"))
            yield OptionList(
                *(Option(self._line(key, what), id=answer) for key, answer, what in OPERATIONS)
            )

    def _line(self, key: str, what: str) -> Text:
        """`` p  copy ...``: the key as the footer shows it, then a gap, then the words.

        The footer draws a key in bold in the theme's accent colour (its background
        is ``transparent``, which Rich cannot parse, so only the colour is taken).
        """
        accent = self.app.get_css_variables().get("footer-key-foreground", "")
        try:
            style = Style.parse(f"bold {accent}")
        except StyleSyntaxError:  # a theme whose colour Rich cannot read: still marked
            style = Style.parse("bold reverse")
        return Text.assemble((f" {key} ", style), "  ", what)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option_id)

    def action_pick(self, what: str) -> None:
        self.dismiss(what)
