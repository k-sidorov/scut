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


#: Past this many candidates, only their number is shown: a list that long is
#: not read, and would push the rows around it out of view.
MAX_LISTED = 24


class Candidates(Static):
    """The completions under a path input, the one Tab has put in it marked."""

    def list_paths(self, found: list[str], at: int | None = None) -> None:
        if len(found) > MAX_LISTED:
            self.update(Text(f"{len(found)} candidates: type more to narrow them down"))
        else:
            out = Text()
            for i, path in enumerate(found):
                # The last component only, as a shell lists them.
                name = path.rstrip("/").rsplit("/", 1)[-1] + ("/" if path.endswith("/") else "")
                out.append("  " if i else "")
                out.append(name, style="reverse" if i == at else "")
            self.update(out)
        self.display = True
        # The row grew: keep the list on screen.
        self.call_after_refresh(self.scroll_visible)


class PathInput(Input):
    """An input whose Tab completes a path, as a shell's does.

    Tab extends the value to what every candidate shares.  If several remain,
    they are listed below, and further Tabs (Shift+Tab: backwards) put each in
    the input in turn.  Typing narrows the list; Enter keeps the value and
    closes it (another Tab then completes inside a chosen directory); Esc puts
    back what was typed.  Empty, or nothing left to complete: Tab moves on.
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("tab", "complete(1)", "complete", show=False),
        Binding("shift+tab", "complete(-1)", "previous completion", show=False),
        Binding("escape", "dismiss", "close the completions", show=False),
    ]

    def __init__(
        self,
        candidates: Candidates,
        *,
        value: str,
        id: str,  # noqa: A002 -- Textual's own name for it
        disabled: bool,
    ) -> None:
        super().__init__(
            value=value,
            placeholder="(required)",
            suggester=PathSuggester(),
            id=id,
            disabled=disabled,
        )
        self.candidates = candidates
        #: The completions listed now; empty while there is no list.
        self._found: list[str] = []
        #: Which of them is in the input, once Tab has started cycling.
        self._at: int | None = None
        #: The value as typed, which Esc puts back.
        self._typed = ""
        #: The value as this widget last set or listed it: any other is an edit.
        self._listed_for = ""

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool:
        """With no list, Esc and Shift+Tab are the form's: abort, and the field above."""
        backwards = action == "complete" and parameters == (-1,)
        return bool(self._found) or not (action == "dismiss" or backwards)

    def _put(self, value: str) -> None:
        self._listed_for = value
        self.value = value
        self.cursor_position = len(value)

    def _list(self, found: list[str]) -> None:
        self._found, self._at = found, None
        self._typed = self._listed_for = self.value
        self.candidates.list_paths(found)

    def close(self) -> None:
        self._found, self._at = [], None
        self.candidates.display = False

    def action_complete(self, step: int) -> None:
        if self._found:
            # Too many to list is too many to cycle through: typing narrows them.
            if len(self._found) <= MAX_LISTED:
                if self._at is None:
                    self._at = 0 if step > 0 else len(self._found) - 1
                else:
                    self._at = (self._at + step) % len(self._found)
                self._put(self._found[self._at])
                self.candidates.list_paths(self._found, self._at)
            return
        # Any word, not only one that looks like a path: `da` completes to
        # `data/` in the config's directory, as it would in a shell.
        found = complete_path(self.value) if self.value else []
        if not found or found == [self.value]:
            self.screen.focus_next()
            return
        prefix = os.path.commonprefix(found)
        if len(prefix) > len(self.value):
            self._put(prefix)
        if len(found) > 1:
            self._list(found)

    def action_dismiss(self) -> None:
        if self._at is not None:
            self._put(self._typed)
        self.close()

    def on_input_changed(self) -> None:
        if not self._found or self.value == self._listed_for:
            return
        if found := complete_path(self.value) if self.value else []:
            self._list(found)
        else:
            self.close()

    async def action_submit(self) -> None:
        """Enter on a completion picked from the list takes it, and stays here."""
        picked = self._at is not None
        self.close()
        if not picked:
            await super().action_submit()

    def on_blur(self) -> None:
        self.close()


class Uses(Static):
    """Where a variable is used: the first line of code, ``(+N more)``; or,
    toggled by ^T (the focused row), ^O (every row) or a click, every line that uses it.

    Lines are shown without their comments: a use is always in code.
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
        shown = escape(self.plan.code_line(n))
        out = Text(f"{self.plan.config_path.name}:{n}  ")
        out.append_text(Text.from_markup(emphasise(shown, name, "[b]", "[/b]")))
        return out

    def text(self) -> Text:
        lines = self.variable.lines
        if self.expanded:
            return Text("\n").join(self._line(n) for n in lines)
        out = self._line(lines[0])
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
