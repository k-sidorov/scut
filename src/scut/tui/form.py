"""``scut build``'s form: every ``${variable}`` at once, with a live preview.

Shown instead of the line prompts (`scut.cli.prompt`) when a build in a
terminal is missing values, or always with ``-i``.  The prompts stay the
fallback: without Textual, with ``SCUT_NO_TUI=1``, or if the form cannot start.

One row per variable, in file order.  ``-D`` rows are locked (a ``-D`` is a
per-command override; editing it means rerunning with another).  Stored rows
are filled in and editable, and flagged if they name a path that is gone.
Missing rows are empty and come first in the focus order.  Under each row: the
first line of code that uses it.  Below the rows, once each: every
``[input.*]`` glob with the files it matches now (or the values it waits
for), the arms, and the tasks they make; then why it would not build, if it
would not.  See `scut.tui.preview` for when each number is known.

It runs inline, under the shell prompt, so the build's own log follows it.
It returns the typed values; it builds nothing and stores nothing, which is
the caller's job (after a successful build, as for the prompts).
"""

from __future__ import annotations

import os
import sys
from pathlib import PurePath
from typing import ClassVar

from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.timer import Timer
from textual.widgets import Button, Input, Label, Static

from scut.config import Plan, Variable
from scut.variables import normalise

from .form_text import SECTIONS, check_lines, summary
from .form_widgets import Candidates, Footer, PathInput, Uses, stale
from .preview import Arms, Cancelled, Preview, preview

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


#: Lines the inline frame takes beyond the content (the heading and its borders).
INLINE_CHROME = 3
#: Never squeeze the rows below this, however tall the footer.
MIN_ROWS = 4


class BuildForm(App[dict[str, str] | None]):
    CSS_PATH: ClassVar[list[str | PurePath]] = ["form.tcss"]
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "abort", "abort; nothing is stored"),
        Binding("ctrl+r", "reset", "reset to stored"),
        Binding("ctrl+o", "all_uses", "every use of every variable"),
        Binding("ctrl+t", "uses", "every use of the focused variable"),
    ]

    def __init__(self, plan: Plan, title: str, *, allow_dirty: bool = False) -> None:
        super().__init__()
        self.plan = plan
        #: As the build was asked: a dirty work tree is then a warning, not a refusal.
        self.allow_dirty = allow_dirty
        self.heading = title
        self._timer: Timer | None = None
        #: The preview shown last, for tests.
        self.last: Preview | None = None
        # The longest ${name}, so every name fits; the summary's labels too.
        names = [f"${{{v.name}}}" for v in plan.variables] + ["inputs", *SECTIONS.values()]
        self.name_width = max(len(n) for n in names) + 2

    # --- layout -------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Label(Text(self.heading, style="bold"))
        # The rows scroll; the summary and the button stay below them, in
        # view however many variables there are (see `fit`).
        with VerticalScroll(id="rows"):
            for v in self.plan.variables:
                yield from self._row(v)
        with Footer(id="footer"):
            yield Static("", id="summary")
            for section, label in SECTIONS.items():
                with Horizontal(classes="checks", id=f"row-{section}") as row:
                    row.display = False
                    name = Label(label, classes="name")
                    name.styles.width = self.name_width
                    yield name
                    yield Static("", id=f"checks-{section}")
            error = Static("", id="error")
            error.display = False
            yield error
            with Horizontal(id="actions"):
                yield Button("Build", id="build", variant="primary")
                yield Label("Enter: next · Tab: complete · ^T/^O: uses (this/all) · Esc: abort")

    def _row(self, v: Variable) -> ComposeResult:
        source, classes = v.source, f"source {v.source}"
        if v.source == "define":
            source = "-D (locked)"
        elif stale(v):
            source, classes = "stored: gone!", "source stale"
        with Vertical(classes="row"):
            with Horizontal(classes="head"):
                name = Label(f"${{{v.name}}}", classes="name")
                name.styles.width = self.name_width
                yield name
                # Under the row's head, filled by the input as Tab is pressed.
                listing = Candidates(classes="candidates")
                listing.display = False
                listing.styles.padding = (0, 0, 0, self.name_width)
                yield PathInput(
                    listing,
                    value=v.value or v.default or "",
                    id=f"v-{v.name}",
                    disabled=v.source == "define",
                )
                yield Label(source, classes=classes, id=f"s-{v.name}")
            yield listing
            under = Uses(self.plan, v, classes="used", id=f"u-{v.name}")
            under.styles.padding = (0, 0, 0, self.name_width)
            yield under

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

    def on_resize(self) -> None:
        self.call_after_refresh(self.fit)

    def on_footer_resized(self) -> None:
        self.fit()

    def fit(self) -> None:
        """Cap the rows at what the terminal leaves after the heading and the
        footer, so the footer stays on screen.  CSS cannot say this: inline,
        the screen is as tall as its content, so ``1fr`` has nothing to share."""
        footer = self.query_one("#footer").outer_size.height
        room = self.size.height - footer - INLINE_CHROME
        rows = self.query_one("#rows")
        rows.styles.max_height = max(room, MIN_ROWS)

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
            label = self.query_one(f"#s-{name}", Label)
            label.update("edited" if edited else "stored: gone!" if stale(v) else "stored")
            label.set_class(stale(v) and not edited, "stale")
        elif v is not None and v.source == "missing":
            self.query_one(f"#s-{name}", Label).update(
                "typed" if event.value.strip() else "missing"
            )
        self.schedule_preview()

    def schedule_preview(self) -> None:
        if self._timer is not None:
            self._timer.stop()
        self._timer = self.set_timer(DEBOUNCE, self.run_preview)
        self.query_one("#summary", Static).update(Text("\ncounting…", style="dim"))

    @work(thread=True, exclusive=True, group="preview")
    def run_preview(self) -> None:
        from textual.worker import get_current_worker

        worker = get_current_worker()
        try:
            got = preview(
                self.plan,
                self.values(),
                lambda: worker.is_cancelled,
                allow_dirty=self.allow_dirty,
            )
        except Cancelled:
            return
        except Exception as e:
            # The preview is advice: losing what was typed to its bug is worse.
            got = Preview((), Arms(None), error=f"no preview: {type(e).__name__}: {e}")
        if not worker.is_cancelled:
            self.call_from_thread(self.show_preview, got)

    def show_preview(self, p: Preview) -> None:
        self.query_one("#summary", Static).update(summary(p, self.name_width))
        error = self.query_one("#error", Static)
        error.update(f"✗ {p.error}" if p.error else "")
        error.display = bool(p.error)
        for section in SECTIONS:
            checks = [c for c in p.checks if c.section == section]
            self.query_one(f"#checks-{section}", Static).update(check_lines(checks))
            self.query_one(f"#row-{section}").display = bool(checks)
        self.last = p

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

    def action_uses(self) -> None:
        focused = self.focused
        if isinstance(focused, Input) and focused.id:
            self.query_one(f"#u-{focused.id.removeprefix('v-')}", Uses).toggle()

    def action_all_uses(self) -> None:
        """Expand every row, or, if all are expanded already, collapse them:
        one press always shows everything, whatever ^T did to single rows."""
        rows = list(self.query(Uses))
        expand = not all(u.expanded for u in rows)
        for u in rows:
            u.show(expanded=expand)
        # Rows above it grew or shrank: keep the field being edited in view.
        focused = self.focused
        if focused is not None:
            self.call_after_refresh(focused.scroll_visible)

    def action_reset(self) -> None:
        focused = self.focused
        if not isinstance(focused, Input):
            return
        name = (focused.id or "").removeprefix("v-")
        v = next((v for v in self.plan.variables if v.name == name), None)
        if v is not None and (v.value or v.default):
            focused.value = v.value or v.default or ""


def ask(plan: Plan, title: str, *, allow_dirty: bool = False) -> dict[str, str] | None:
    """Show the form; -> the typed values, or None if it was aborted."""
    return BuildForm(plan, title, allow_dirty=allow_dirty).run(inline=True)
