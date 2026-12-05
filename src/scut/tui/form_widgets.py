"""The form's own widgets: path inputs that complete, and a variable's uses."""

from __future__ import annotations

import os
from pathlib import Path
from typing import ClassVar

from rich.text import Text
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.message import Message
from textual.suggester import Suggester
from textual.widgets import Input, Static

from scut.cli.prompt import complete_path, emphasise
from scut.config import Plan, Variable

from .form_text import escape
from .preview import code_of, names_in


def looks_like_path(value: str) -> bool:
    return value.startswith(("/", "~", ".")) or "/" in value


def stale(v: Variable) -> bool:
    """A stored absolute path that no longer exists: the value most likely to be wrong."""
    if v.source != "stored" or not v.value:
        return False
    try:
        p = Path(v.value).expanduser()
    except RuntimeError:  # `~name` for no such user: not a path
        return False
    return p.is_absolute() and not p.exists()


class PathSuggester(Suggester):
    """The first path completion, as grey text after the cursor (→ accepts it)."""

    def __init__(self) -> None:
        super().__init__(use_cache=False, case_sensitive=True)

    async def get_suggestion(self, value: str) -> str | None:
        if not looks_like_path(value):
            return None
        found = complete_path(value)
        return found[0] if found else None


class PathInput(Input):
    """An input whose Tab completes a path, as a shell's does.

    Tab extends the value to what every candidate shares; with nothing left to
    extend, it lists the candidates.  Empty, or no candidate: Tab moves on.
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("tab", "complete", "complete", show=False),
    ]

    def action_complete(self) -> None:
        # Any word, not only one that looks like a path: `da` completes to
        # `data/` in the config's directory, as it would in a shell.
        found = complete_path(self.value) if self.value else []
        if not found:
            self.screen.focus_next()
            return
        prefix = os.path.commonprefix(found)
        if len(prefix) > len(self.value):
            self.value = prefix
            self.cursor_position = len(prefix)
            return
        names = [f.rstrip("/").rsplit("/", 1)[-1] + ("/" if f.endswith("/") else "") for f in found]
        shown = "  ".join(names[:12]) + ("  …" if len(names) > 12 else "")
        self.app.notify(shown, title=f"{len(found)} candidates", timeout=4)


class Uses(Static):
    """Where a variable is used: the first line of code, ``(+N more)``; or,
    toggled by ^T (the focused row), ^O (every row) or a click, every line that uses it.

    The first use shown is in code, not a comment (a header comment's usage
    example would otherwise come first), without the line's own comment.
    """

    def __init__(self, plan: Plan, v: Variable, *, id: str, classes: str) -> None:  # noqa: A002 -- Textual's own name for it
        super().__init__(id=id, classes=classes)
        self.plan, self.variable = plan, v
        self.expanded = False

    def on_mount(self) -> None:
        self.update(self.text())

    def toggle(self) -> None:
        self.show(expanded=not self.expanded)
        # The lines it grew by may be below the rows' visible part.
        self.call_after_refresh(self.scroll_visible)

    def show(self, *, expanded: bool) -> None:
        self.expanded = expanded
        self.update(self.text())

    def on_click(self) -> None:
        self.toggle()

    def _line(self, n: int) -> Text:
        name = self.variable.name
        code = code_of(self.plan.line(n))
        # A use in a comment is shown with its comment, or nothing would be left.
        shown = code if name in names_in(code) else self.plan.line(n)
        out = Text(f"{self.plan.config_path.name}:{n}  ")
        out.append_text(Text.from_markup(emphasise(escape(shown), name, "[b]", "[/b]")))
        return out

    def text(self) -> Text:
        name, lines = self.variable.name, self.variable.lines
        if self.expanded:
            return Text("\n").join(self._line(n) for n in lines)
        in_code = [n for n in lines if name in names_in(code_of(self.plan.line(n)))]
        out = self._line(in_code[0] if in_code else lines[0])
        if len(lines) > 1:
            out.append(f"  (+{len(lines) - 1} more)", style="dim")
        return out


class Footer(Vertical):
    """The summary, the checks and the button.  It grows and shrinks with
    them, and says so, for `BuildForm.fit` to measure it once its layout is done."""

    class Resized(Message):
        pass

    def on_resize(self) -> None:
        self.post_message(self.Resized())
