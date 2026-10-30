"""What a build would produce with the values typed so far: the build form's preview.

Plain functions, run by the form in a background thread and tested without
one.  Globbing is the slow part (``**`` over Lustre can take seconds), so it is
lazy, capped at `CAP` matches, and stops as soon as `cancelled` says a newer
edit has made the answer moot.

The task count is files x arms, and it is shown as soon as both are known,
before every value is in: most variables (a solver's path, a commit) decide
whether the build succeeds, not how many tasks it makes.  Files need the
variables in the ``[input.*]`` globs.  Arms need only the ``[program.*]`` and
``[factors]`` tables, which a missing value can change only from outside a
string (``arm = [${arms}]``); so arms are counted from the config with every
other missing value read as ``0``, as `config.declared_factor_names` reads it.
Until every value is in and `config.apply` accepts them, the count is
labelled "if it builds".
"""

from __future__ import annotations

import dataclasses
import glob
import math
import re
import string
import tomllib
from collections.abc import Callable
from dataclasses import dataclass

from scut.config import Plan, Refusal, ScutError, apply

#: Between the factors of a product, on screen.
TIMES = " \N{MULTIPLICATION SIGN} "

#: Stop counting a pattern's matches here: past it, the number stops informing.
CAP = 10_000


class Cancelled(Exception):  # noqa: N818 -- an outcome, read as `except Cancelled`
    """A newer edit superseded this preview."""


def waiting_for(names: tuple[str, ...]) -> str:
    return "waiting for " + ", ".join(f"${{{n}}}" for n in names)


@dataclass(frozen=True, slots=True)
class InputCount:
    """One ``path|<glob>`` of an ``[input.*]`` table, and how many files it matches."""

    input: str
    pattern: str
    #: The variables it needs that have no value yet; while any, it is not counted.
    waiting: tuple[str, ...]
    count: int | None
    capped: bool = False

    def describe(self) -> str:
        if self.count is None:
            return waiting_for(self.waiting)
        n = f"≥ {CAP:,}" if self.capped else f"{self.count:,}"
        return f"{n} file{'s' if self.count != 1 else ''}".replace(",", " ")


@dataclass(frozen=True, slots=True)
class Arms:
    """How many arms (programs x factor levels) every input file is run under."""

    count: int | None
    #: ``2 programs x solver 4 x lifting 3``: where the count comes from.
    detail: str = ""
    #: Missing variables that could change the count (used outside a string).
    waiting: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Preview:
    inputs: tuple[InputCount, ...]
    arms: Arms
    #: Files over every input, once every glob is counted (and none hit `CAP`).
    files: int | None = None
    #: Files x arms, once both are known: what the build makes *if* it builds.
    tasks: int | None = None
    #: Variables with no value yet, in file order.
    unfilled: tuple[str, ...] = ()
    #: Every value is in and `config.apply` accepted them: it would build.
    complete: bool = False
    #: Why it would not build, in the words the build would use.
    error: str | None = None

    def waiting(self) -> tuple[str, ...]:
        """What the task count waits for, in the order the inputs and arms need them."""
        names = [n for c in self.inputs for n in c.waiting] + list(self.arms.waiting)
        return tuple(dict.fromkeys(names))


def count_matches(pattern: str, cancelled: Callable[[], bool]) -> tuple[int, bool]:
    """-> (matches, whether it stopped at `CAP`).  Raises `Cancelled`."""
    n = 0
    for _ in glob.iglob(pattern, recursive=True):  # noqa: PTH207 -- lazy; Path.glob is not
        n += 1
        if cancelled():
            raise Cancelled
        if n >= CAP:
            return n, True
    return n, False


def _scan(line: str, stop: int) -> tuple[str | None, int]:
    """Walk `line` up to column `stop` -> (the open quote there or None, where a
    comment starts, or `stop` if none does first).

    Basic (``"``, with ``\\`` escapes) and literal (``'``) strings on one line;
    multi-line strings are not followed, which at worst makes a placeholder
    inside one look like code (so a count waits for it).
    """
    quote = None
    i = 0
    while i < stop:
        c = line[i]
        if quote is None and c == "#":
            return None, i
        if quote is None and c in "\"'":
            quote = c
        elif c == quote:
            quote = None
        elif quote == '"' and c == "\\":
            i += 1
        i += 1
    return quote, stop


def code_of(line: str) -> str:
    """`line` without its trailing TOML comment."""
    return line[: _scan(line, len(line))[1]].rstrip()


def in_string(line: str, col: int) -> bool:
    """Whether column `col` of `line` is inside a string or a comment: a value
    substituted there is text, and cannot change the shape of the TOML."""
    quote, end = _scan(line, col)
    return quote is not None or end < col


def _parse(raw: str, values: dict[str, str]) -> dict[str, object] | None:
    """`raw` as TOML, each placeholder outside a string replaced by its value
    or ``0``, and those inside strings left as written; None if even that is
    not TOML (`apply` says why, once every value is in)."""
    lines = raw.splitlines()

    def fill(m: re.Match[str]) -> str:
        name = _name(m)
        line_start = raw.rfind("\n", 0, m.start()) + 1
        if not name or in_string(lines[raw.count("\n", 0, m.start())], m.start() - line_start):
            return m.group()
        return values.get(name) or "0"

    try:
        return tomllib.loads(string.Template.pattern.sub(fill, raw))
    except tomllib.TOMLDecodeError:
        return None


def _patterns(plan: Plan) -> list[tuple[str, str]]:
    """``(input name, raw pattern)`` from the config as written, before substitution."""
    raw = _parse(plan.raw, {})
    if raw is None:
        return []
    out = []
    inputs = raw.get("input")
    for name, table in inputs.items() if isinstance(inputs, dict) else ():
        # The first path| argument only, as `tasks.expand_input_args` reads it.
        args = table.get("arguments") if isinstance(table, dict) else None
        paths = [a for a in (args or [])[1:] if str(a).startswith("path|")]
        if paths:
            out.append((name, str(paths[0]).removeprefix("path|")))
    return out


def _name(m: re.Match[str]) -> str | None:
    return m.group("named") or m.group("braced")


def names_in(text: str) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(n for m in string.Template.pattern.finditer(text) if (n := _name(m)))
    )


def _outside_strings(raw: str, names: set[str]) -> tuple[str, ...]:
    """Those of `names` used somewhere outside a string and a comment."""
    found: list[str] = []
    lines = raw.splitlines()
    for m in string.Template.pattern.finditer(raw):
        name = _name(m)
        if name not in names or name in found:
            continue
        line_start = raw.rfind("\n", 0, m.start()) + 1
        if not in_string(lines[raw.count("\n", 0, m.start())], m.start() - line_start):
            found.append(name)
    return tuple(found)


def count_arms(plan: Plan, values: dict[str, str]) -> Arms:
    """Programs x factor levels, from the config with `values` substituted
    (see the module docstring)."""
    missing = {v.name for v in plan.variables if not values.get(v.name)}
    if waiting := _outside_strings(plan.raw, missing):
        return Arms(None, waiting=waiting)
    doc = _parse(plan.raw, values)
    if doc is None:
        return Arms(None)
    programs, factors = doc.get("program"), doc.get("factors")
    if not isinstance(programs, dict) or not programs:
        return Arms(None)
    # A list factor's levels, or a table factor's named ones.
    levels = {
        name: len(f) if isinstance(f, list | dict) else 1
        for name, f in (factors.items() if isinstance(factors, dict) else ())
    }
    parts = [f"{len(programs)} programs"] if len(programs) > 1 else []
    parts += [f"{name} {n}" for name, n in levels.items()]
    return Arms(len(programs) * math.prod(levels.values()), TIMES.join(parts))


def preview(
    plan: Plan, values: dict[str, str], cancelled: Callable[[], bool] = lambda: False
) -> Preview:
    """Counts per input pattern, the arms, the tasks they make, and (once every
    value is there) whether it would build.

    `values` are the form's rows, ``-D`` ones included.  Raises `Cancelled`.
    """
    counts = []
    for name, raw_pattern in _patterns(plan):
        waiting = tuple(n for n in names_in(raw_pattern) if not values.get(n))
        if waiting:
            counts.append(InputCount(name, raw_pattern, waiting, None))
            continue
        # Exactly as `tasks.expand_input_args` will glob it: no ~ expansion either.
        pattern = string.Template(raw_pattern).safe_substitute(values)
        n, capped = count_matches(pattern, cancelled)
        counts.append(InputCount(name, raw_pattern, (), n, capped))
    arms = count_arms(plan, values)
    capped = any(c.capped for c in counts)
    files = None
    if not capped and all(c.count is not None for c in counts):
        files = sum(c.count or 0 for c in counts)
    result = Preview(
        tuple(counts),
        arms,
        files=files,
        tasks=files * arms.count if files is not None and arms.count is not None else None,
        unfilled=tuple(v.name for v in plan.variables if not values.get(v.name)),
    )
    # What the build would refuse on, said as soon as it is known.
    if empty := [c for c in counts if c.count == 0]:
        return dataclasses.replace(result, error=f"[input.{empty[0].input}] matches no files")
    if capped:
        error = f"over {CAP:,} matches: not expanded here".replace(",", " ")
        return dataclasses.replace(result, error=error)
    if result.unfilled:
        return result
    try:
        typed = {v.name: values[v.name] for v in plan.variables if v.source != "define"}
        apply(plan, typed)
    except (ScutError, Refusal, tomllib.TOMLDecodeError) as e:
        return dataclasses.replace(result, error=str(e).splitlines()[0])
    if cancelled():
        raise Cancelled
    return dataclasses.replace(result, complete=True)
