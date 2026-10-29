"""``scut build``'s form: every ``${variable}`` at once, with a live preview.

Shown instead of the line prompts (`scut.cli.prompt`) when a build in a
terminal is missing values, or always with ``-i``.  The prompts stay the
fallback: without Textual, with ``SCUT_NO_TUI=1``, or if the form cannot start.

One row per variable, in file order.  ``-D`` rows are locked (a ``-D`` is a
per-command override; editing it means rerunning with another).  Stored rows
are filled in and editable, and flagged if they name a path that is gone.
Missing rows are empty and come first in the focus order.  Under each row: the
line that first uses it, and, for a variable that feeds an ``[input.*]``
glob, how many files that glob matches now.  The footer says how many tasks
the build would make, or why it would not build.

It runs inline, under the shell prompt, so the build's own log follows it.
It returns the typed values; it builds nothing and stores nothing, which is
the caller's job (after a successful build, as for the prompts).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import ClassVar

from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.suggester import Suggester
from textual.timer import Timer
from textual.widgets import Button, Input, Label, Static

from scut.cli.prompt import complete_path, emphasise
from scut.config import Plan, Variable
from scut.variables import normalise

from .preview import Cancelled, Preview, preview

#: Wait this long after the last key press before recomputing the preview.
DEBOUNCE = 0.4


def available() -> bool:
    """A real terminal at both ends, and nobody said no.  (Not `prompt.available`:
    tests make that one say yes, to script the line prompts.)"""
    if os.environ.get("SCUT_NO_TUI"):
        return False
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def looks_like_path(value: str) -> bool:
    return value.startswith(("/", "~", ".")) or "/" in value


def stale(v: Variable) -> bool:
    """A stored absolute path that no longer exists: the value most likely to be wrong."""
    if v.source != "stored" or not v.value:
        return False
    p = Path(v.value).expanduser()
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


class BuildForm(App[dict[str, str] | None]):
    CSS = """
    Screen { height: auto; }
    #rows { height: auto; }
    .row { height: auto; margin-bottom: 1; }
    .head { height: 1; }
    .name { width: 14; content-align: left middle; text-style: bold; }
    .source { width: 16; padding-left: 1; }
    .source.missing { color: $warning; }
    .source.stale { color: $error; text-style: bold; }
    .head Input { width: 1fr; height: 1; border: none; padding: 0 1; }
    .head Input:disabled { color: $text-muted; }
    .used { padding-left: 14; color: $text-muted; height: auto; }
    .count { padding-left: 14; color: $success; height: auto; }
    #total { margin-top: 1; text-style: bold; }
    #total.error { color: $error; }
    #actions { height: 1; }
    #actions Button { height: 1; min-width: 9; border: none; margin-right: 2; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "abort", "abort; nothing is stored"),
        Binding("ctrl+r", "reset", "reset to stored"),
    ]

    def __init__(self, plan: Plan, title: str) -> None:
        super().__init__()
        self.plan = plan
        self.heading = title
        self._timer: Timer | None = None

    # --- layout -------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Label(Text(self.heading, style="bold"))
        with Vertical(id="rows"):
            for v in self.plan.variables:
                yield from self._row(v)
        yield Static("", id="total")
        with Horizontal(id="actions"):
            yield Button("Build", id="build", variant="primary")
            yield Label("Enter: next (last: build) · Tab: complete · Esc: abort")

    def _row(self, v: Variable) -> ComposeResult:
        line = v.lines[0]
        used = Text(f"{self.plan.config_path.name}:{line}  ")
        text = self.plan.line(line)
        used.append_text(Text.from_markup(emphasise(_escape(text), v.name, "[b]", "[/b]")))
        if len(v.lines) > 1:
            used.append(f"  (+{len(v.lines) - 1} more)", style="dim")
        source, classes = v.source, f"source {v.source}"
        if v.source == "define":
            source = "-D (locked)"
        elif stale(v):
            source, classes = "stored: gone!", "source stale"
        with Vertical(classes="row"):
            with Horizontal(classes="head"):
                yield Label(f"${{{v.name}}}", classes="name")
                box = PathInput(
                    value=v.value or v.default or "",
                    placeholder="(required)",
                    suggester=PathSuggester(),
                    id=f"v-{v.name}",
                    disabled=v.source == "define",
                )
                yield box
                yield Label(source, classes=classes, id=f"s-{v.name}")
            yield Static(used, classes="used")
            count = Static("", classes="count", id=f"c-{v.name}")
            count.display = False
            yield count

    def on_mount(self) -> None:
        missing = [v for v in self.plan.variables if v.source == "missing"]
        first = (
            missing[0]
            if missing
            else next((v for v in self.plan.variables if v.source != "define"), None)
        )
        if first is not None:
            self.query_one(f"#v-{first.name}", Input).focus()
        self.schedule_preview()

    # --- values -------------------------------------------------------------

    def values(self) -> dict[str, str]:
        """Every row's current value, normalised as the line prompt would store it."""
        out = {}
        for v in self.plan.variables:
            raw = self.query_one(f"#v-{v.name}", Input).value.strip()
            out[v.name] = raw if v.source == "define" else normalise(raw) if raw else ""
        return out

    def typed(self) -> dict[str, str]:
        """What the build should take from the form: missing rows, and edited stored ones."""
        values = self.values()
        return {
            v.name: values[v.name]
            for v in self.plan.variables
            if v.source != "define" and (v.source == "missing" or values[v.name] != v.value)
        }

    # --- preview ------------------------------------------------------------

    def on_input_changed(self, event: Input.Changed) -> None:
        name = (event.input.id or "").removeprefix("v-")
        v = next((v for v in self.plan.variables if v.name == name), None)
        if v is not None and v.source == "stored":
            edited = event.value.strip() != v.value
            self.query_one(f"#s-{name}", Label).update("edited" if edited else "stored")
        elif v is not None and v.source == "missing":
            self.query_one(f"#s-{name}", Label).update(
                "typed" if event.value.strip() else "missing"
            )
        self.schedule_preview()

    def schedule_preview(self) -> None:
        if self._timer is not None:
            self._timer.stop()
        self._timer = self.set_timer(DEBOUNCE, self.run_preview)
        self.query_one("#total", Static).update(Text("counting…", style="dim"))

    @work(thread=True, exclusive=True, group="preview")
    def run_preview(self) -> None:
        from textual.worker import get_current_worker

        worker = get_current_worker()
        try:
            got = preview(self.plan, self.values(), lambda: worker.is_cancelled)
        except Cancelled:
            return
        if not worker.is_cancelled:
            self.call_from_thread(self.show_preview, got)

    def show_preview(self, p: Preview) -> None:
        for v in self.plan.variables:
            parts = [f"↳ [{c.input}] {c.describe()}" for c in p.inputs if v.name in c.variables]
            count = self.query_one(f"#c-{v.name}", Static)
            count.update("\n".join(parts))
            count.display = bool(parts)
        total = self.query_one("#total", Static)
        if p.error:
            total.update(f"✗ {p.error}")
            total.add_class("error")
        elif p.tasks is not None:
            total.update(
                f"→ {p.tasks:,} tasks · {p.arms} arms · {p.inputs_total:,} inputs".replace(",", " ")
            )
            total.remove_class("error")
        else:
            total.update(Text("→ fill in every value to see the build", style="dim"))
            total.remove_class("error")

    # --- keys ---------------------------------------------------------------

    def on_input_submitted(self, event: Input.Submitted) -> None:
        enabled = [i for i in self.query(PathInput) if not i.disabled]
        if enabled and event.input is enabled[-1]:
            self.action_build()
        else:
            self.screen.focus_next()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "build":
            self.action_build()

    def action_build(self) -> None:
        values = self.values()
        empty = [v.name for v in self.plan.variables if not values[v.name]]
        if empty:
            self.notify(f"no value for {', '.join(f'${{{n}}}' for n in empty)}", severity="error")
            self.query_one(f"#v-{empty[0]}", Input).focus()
            return
        self.exit(self.typed())

    def action_abort(self) -> None:
        self.exit(None)

    def action_reset(self) -> None:
        focused = self.focused
        if not isinstance(focused, Input):
            return
        name = (focused.id or "").removeprefix("v-")
        v = next((v for v in self.plan.variables if v.name == name), None)
        if v is not None and (v.value or v.default):
            focused.value = v.value or v.default or ""


def _escape(text: str) -> str:
    """For `Text.from_markup`: the config line's own brackets are not markup."""
    return text.replace("[", r"\[")


def ask(plan: Plan, title: str) -> dict[str, str] | None:
    """Show the form; -> the typed values, or None if it was aborted."""
    return BuildForm(plan, title).run(inline=True)
