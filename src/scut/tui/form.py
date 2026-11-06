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
from pathlib import Path
from typing import ClassVar

from rich.table import Table
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.suggester import Suggester
from textual.timer import Timer
from textual.widgets import Button, Input, Label, Static

from scut.cli.prompt import complete_path, emphasise
from scut.config import Plan, Variable
from scut.variables import normalise

from .preview import TIMES, Arms, Cancelled, Check, Preview, code_of, names_in, preview, waiting_for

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


#: Lines the inline frame takes beyond the content (the heading and its borders).
INLINE_CHROME = 3
#: Never squeeze the rows below this, however tall the footer.
MIN_ROWS = 4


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
        out.append_text(Text.from_markup(emphasise(_escape(shown), name, "[b]", "[/b]")))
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


class BuildForm(App[dict[str, str] | None]):
    CSS = """
    Screen { height: auto; }
    #rows { height: auto; }
    #footer { height: auto; }
    .row { height: auto; margin-bottom: 1; }
    .head { height: 1; }
    .name { content-align: left middle; text-style: bold; }
    .source { width: 16; padding-left: 1; }
    .source.missing { color: $warning; }
    .source.stale { color: $error; text-style: bold; }
    .head Input { width: 1fr; height: 1; border: none; padding: 0 1; }
    .head Input:disabled { color: $text-muted; }
    .used { color: $text-muted; height: auto; }
    /* One line per input however narrow the terminal: the tasks line repeats what is missing. */
    #summary { height: auto; text-wrap: nowrap; text-overflow: ellipsis; }
    #error { color: $error; text-style: bold; }
    .checks { height: auto; }
    .checks Static { width: 1fr; height: auto; }
    #actions { height: 1; margin-top: 1; }
    #actions Button { height: 1; min-width: 9; border: none; margin-right: 2; }
    """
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
                box = PathInput(
                    value=v.value or v.default or "",
                    placeholder="(required)",
                    suggester=PathSuggester(),
                    id=f"v-{v.name}",
                    disabled=v.source == "define",
                )
                yield box
                yield Label(source, classes=classes, id=f"s-{v.name}")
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


def summary(p: Preview, width: int) -> Text:
    """The inputs, arms and tasks, each once, under labels as wide as the names::

    inputs    [rcpsp-max]  ${rcpsp_max}/${glob}  waiting for ${rcpsp_max}
              [rcpsp]      ${rcpsp}/${glob}      1 080 files
    arms      12: solver 4 x lifting 3
    tasks     waiting for ${rcpsp_max}
    """
    out = Text("\n")

    def label(name: str) -> None:
        out.append(name.ljust(width), style="bold")

    pattern_width = max((len(c.pattern) for c in p.inputs), default=0)
    input_width = max((len(c.input) for c in p.inputs), default=0) + 2
    for i, c in enumerate(p.inputs):
        label("inputs" if i == 0 else "")
        out.append(f"[{c.input}]".ljust(input_width + 1))
        out.append(c.pattern.ljust(pattern_width + 2), style="dim")
        style = "dim" if c.count is None else "red" if c.count == 0 else "green"
        out.append(c.describe() + "\n", style=style)

    label("arms")
    if p.arms.count is not None:
        out.append(f"{p.arms.count}")
        out.append(f": {p.arms.detail}\n" if p.arms.detail else "\n", style="dim")
    elif p.arms.waiting:
        out.append(waiting_for(p.arms.waiting) + "\n", style="dim")
    else:
        out.append("known once it builds\n", style="dim")

    label("tasks")
    if p.tasks is None:
        waiting = p.waiting()
        out.append(waiting_for(waiting) if waiting else "not known", style="dim")
        return out
    files = f"{p.files:,} file{'s' if p.files != 1 else ''}"
    out.append(f"{p.tasks:,}".replace(",", " "), style="bold green" if p.complete else "bold")
    out.append(f" = {files}{TIMES}{p.arms.count} arms".replace(",", " "))
    if not p.complete and not p.error:
        out.append(", if it builds", style="dim")
        if p.unfilled:
            out.append(f" ({waiting_for(p.unfilled)})", style="dim")
    return out


#: The footer's rows of checks: `Check.section` -> its label.
SECTIONS = {"dependency": "deps", "program": "programs"}
MARKS = {"warning": ("! ", "yellow"), "error": ("✗ ", "red")}


def check_lines(checks: list[Check]) -> Table:
    """A grid: each check's name, then what is fine on one line (cut with "…"
    when narrow), then one line per problem, wrapped under it in full::

    [pumpkin]  at its expect · clean · pumpkin-solver is executable · main @ 5fab…
               ✗ dirty (in src/a.rs): the build will refuse; commit or stash, or
               pass --allow-dirty
    """
    grid = Table.grid(padding=(0, 1))
    grid.add_column(no_wrap=True)
    grid.add_column(ratio=1)
    for c in checks:
        # What it waits for first: it is what to do, and the end may be cut.
        fine = [waiting_for(c.waiting)] if c.waiting else []
        fine += [n.text for n in c.notes if n.level == "ok"]
        style = "" if c.notes else "dim"
        # Text, not a str: Rich would read "[name]" in a cell as markup.
        grid.add_row(
            Text(f"[{c.name}]"), Text(" · ".join(fine), style, no_wrap=True, overflow="ellipsis")
        )
        for n in c.notes:
            if n.level in MARKS:
                mark, style = MARKS[n.level]
                grid.add_row("", Text(mark + n.text, style))
    return grid


def _escape(text: str) -> str:
    """For `Text.from_markup`: the config line's own brackets are not markup."""
    return text.replace("[", r"\[")


def ask(plan: Plan, title: str, *, allow_dirty: bool = False) -> dict[str, str] | None:
    """Show the form; -> the typed values, or None if it was aborted."""
    return BuildForm(plan, title, allow_dirty=allow_dirty).run(inline=True)
