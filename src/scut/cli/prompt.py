"""Asking at the terminal for the ``${name}`` values a build is missing.

`ask` is what ``scut build`` hands `scut.config.load` as its `ask` callback;
the config side knows only that something may be able to supply the missing
values, not that it is a prompt.  What gets stored, and how a typed value is
normalised first, is `scut.variables`.
"""

from __future__ import annotations

import contextlib
import glob
import os
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Literal, Self

from scut.config import PLACEHOLDER, CannotAsk, ScutError
from scut.variables import normalise


def available() -> bool:
    """Both ends must be a terminal: a prompt nobody can see hangs a batch job."""
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


BOLD, RESET = "\033[1m", "\033[0m"


def style_enabled() -> bool:
    """Bold only on a real terminal, and not if the user opted out of styling."""
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    try:
        return sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def emphasise(line: str, name: str, on: str, off: str) -> str:
    """`line` with every ``${name}`` wrapped in `on`/`off`.

    Uses the pattern substitution uses (`config.PLACEHOLDER`), so a bare
    ``$name`` and ``$${name}`` (both literal) and other names that merely start
    with `name` are left alone.
    """
    out, last = [], 0
    for m in PLACEHOLDER.finditer(line):
        if m.group("braced") == name:
            out += [line[last : m.start()], on, m.group(0), off]
            last = m.end()
    return "".join(out) + line[last:]


def ask(
    names: list[str],
    context: dict[str, tuple[str, str]],
    defaults: dict[str, str] | None = None,
    *,
    input_fn: Callable[[str], str] | None = None,
) -> dict[str, str]:
    """Ask for each name in turn.  `context` maps a name to (``file:line``,
    the text of that line), to show where it is used.

    A name in `defaults` (``--reprompt``) is offered its stored value: with
    GNU readline it is already on the input line, to edit in place, which is
    what correcting one character of a hash wants; otherwise it is shown in
    brackets.  Either way an empty answer keeps it.
    """
    defaults = defaults or {}
    if input_fn is None and not available():
        raise CannotAsk("not prompting: stdin/stdout is not a terminal")
    values: dict[str, str] = {}
    with _PathCompletion(enabled=input_fn is None) as completion:
        read = input_fn or input
        on, off = ("", "")
        if style_enabled():
            on, off = BOLD, RESET
            if completion.rl is not None:
                # readline (GNU or libedit) counts escape bytes as printed columns
                # unless fenced in \001..\002, and then misplaces the cursor.
                on, off = f"\001{on}\002", f"\001{off}\002"
        for name in names:
            hint = ""
            if name in context:
                where, line = context[name]
                hint = f"  ({where}: {emphasise(line, name, on, off)})"
            default = defaults.get(name)
            shown = ""
            if default is not None and not completion.can_prefill:
                shown = f" [{default}]"
            while True:
                try:
                    with completion.prefilled(default):
                        raw = read(f"{on}${{{name}}}{off}{hint}{shown}: ").strip()
                except (EOFError, KeyboardInterrupt):
                    print(file=sys.stderr)
                    raise ScutError("aborted at the prompt; nothing was stored") from None
                if not raw and default is not None:
                    raw = default
                if raw:
                    break
                print(f"  ${{{name}}} cannot be empty", file=sys.stderr)
            value = normalise(raw)
            if value != raw:
                print(f"  -> {value}", file=sys.stderr)
            values[name] = value
    return values


def complete_path(text: str) -> list[str]:
    """Filesystem candidates for `text`, directories with a trailing ``/``.

    `text` is returned with its own spelling of the prefix (``~`` included),
    so readline's replacement of the word stays consistent with what was typed.
    """
    # Strings, not Path: Path("") is "." and Path("a/") drops the "/", and
    # completion must keep the user's spelling of both.
    expanded = os.path.expanduser(text)  # noqa: PTH111 -- see above
    out = []
    for match in sorted(glob.glob(glob.escape(expanded) + "*")):  # noqa: PTH207 -- see above
        shown = text + match[len(expanded) :] if expanded != text else match
        out.append(shown + "/" if Path(match).is_dir() else shown)
    return out


class _PathCompletion:
    """Tab-complete paths for the duration of the prompts, then restore readline."""

    def __init__(self, enabled: bool) -> None:
        self.rl: ModuleType | None = None
        #: Whether `prefilled` can put text on the line.  libedit, which the
        #: Pythons uv installs link, ignores both of readline's hooks for it
        #: (tried on CPython 3.13): the value is then offered in brackets.
        self.can_prefill = False
        if not enabled:
            return
        try:
            import readline
        except ImportError:  # Windows, some minimal builds: prompts still work
            return
        self.rl = readline
        self.can_prefill = "libedit" not in (readline.__doc__ or "")

    def __enter__(self) -> Self:
        rl = self.rl
        if rl is None:
            return self
        self.saved = (rl.get_completer(), rl.get_completer_delims())
        cache: list[str] = []

        def completer(text: str, state: int) -> str | None:
            if state == 0:
                cache[:] = complete_path(text)
            return cache[state] if state < len(cache) else None

        rl.set_completer(completer)
        # The default delimiters include / - ~ = : completion would restart at
        # every path separator.  Only whitespace separates words here.
        rl.set_completer_delims(" \t\n")
        if "libedit" in (rl.__doc__ or ""):
            rl.parse_and_bind("bind ^I rl_complete")
        else:
            rl.parse_and_bind("tab: complete")
        return self

    @contextlib.contextmanager
    def prefilled(self, text: str | None) -> Iterator[None]:
        """Put `text` on the input line of the next read, ready to edit."""
        rl = self.rl
        if rl is None or not self.can_prefill or text is None:
            yield
            return
        rl.set_startup_hook(lambda: rl.insert_text(text))
        try:
            yield
        finally:
            # Unhooked after each read: the next prompt may have no default.
            rl.set_startup_hook()

    def __exit__(self, *_exc: object) -> Literal[False]:
        if self.rl is not None:
            self.rl.set_completer(self.saved[0])
            self.rl.set_completer_delims(self.saved[1])
        return False
