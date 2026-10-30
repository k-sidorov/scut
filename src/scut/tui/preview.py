"""What a build would produce with the values typed so far: the build form's preview.

Plain functions, run by the form in a background thread and tested without
one.  Globbing is the slow part (``**`` over Lustre can take seconds), so it is
lazy, capped at `CAP` matches, and stops as soon as `cancelled` says a newer
edit has made the answer moot.
"""

from __future__ import annotations

import glob
import string
import tomllib
from collections.abc import Callable
from dataclasses import dataclass

from scut.config import Plan, Refusal, ScutError, apply
from scut.tasks import factor_combinations

#: Stop counting a pattern's matches here: past it, the number stops informing.
CAP = 10_000


class Cancelled(Exception):  # noqa: N818 -- an outcome, read as `except Cancelled`
    """A newer edit superseded this preview."""


@dataclass(frozen=True, slots=True)
class InputCount:
    """One ``path|<glob>`` of an ``[input.*]`` table, and how many files it matches."""

    input: str
    pattern: str
    #: Which variables appear in it, so the form can show the count under them.
    variables: tuple[str, ...]
    #: None when it cannot be counted yet (a variable it needs has no value).
    count: int | None
    capped: bool = False

    def describe(self) -> str:
        if self.count is None:
            return "waiting for a value"
        n = f"≥ {CAP:,}" if self.capped else f"{self.count:,}"
        return f"{n} file{'s' if self.count != 1 else ''}".replace(",", " ")


@dataclass(frozen=True, slots=True)
class Preview:
    inputs: tuple[InputCount, ...]
    #: Tasks, arms and inputs of the build, when every value is there and it would build.
    tasks: int | None = None
    arms: int | None = None
    inputs_total: int | None = None
    #: Why it would not build, in the words the build would use.
    error: str | None = None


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


def _patterns(plan: Plan) -> list[tuple[str, str]]:
    """``(input name, raw pattern)`` from the config as written, before substitution."""
    try:
        raw = tomllib.loads(plan.raw)
    except tomllib.TOMLDecodeError:  # a ${} outside a string: nothing to show early
        return []
    out = []
    for name, table in (raw.get("input") or {}).items():
        # The first path| argument only, as `tasks.expand_input_args` reads it.
        paths = [a for a in table.get("arguments", [])[1:] if str(a).startswith("path|")]
        if paths:
            out.append((name, str(paths[0]).removeprefix("path|")))
    return out


def _names_in(text: str) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            m.group("named") or m.group("braced")
            for m in string.Template.pattern.finditer(text)
            if m.group("named") or m.group("braced")
        )
    )


def preview(
    plan: Plan, values: dict[str, str], cancelled: Callable[[], bool] = lambda: False
) -> Preview:
    """Counts per input pattern, then (if those are all there) the whole build.

    `values` are the form's rows, ``-D`` ones included.  Raises `Cancelled`.
    """
    counts = []
    for name, raw_pattern in _patterns(plan):
        needed = _names_in(raw_pattern)
        if any(not values.get(n) for n in needed):
            counts.append(InputCount(name, raw_pattern, needed, None))
            continue
        # Exactly as `tasks.expand_input_args` will glob it: no ~ expansion either.
        pattern = string.Template(raw_pattern).safe_substitute(values)
        n, capped = count_matches(pattern, cancelled)
        counts.append(InputCount(name, raw_pattern, needed, n, capped))
    result = Preview(tuple(counts))
    if any(c.count is None for c in counts) or any(not values.get(v.name) for v in plan.variables):
        return result
    if empty := [c for c in counts if c.count == 0]:
        # What the build would refuse on, said before it does.
        return Preview(tuple(counts), error=f"[input.{empty[0].input}] matches no files")
    if any(c.capped for c in counts):
        return Preview(tuple(counts), error=f"over {CAP:,} matches: not expanded here")
    try:
        typed = {v.name: values[v.name] for v in plan.variables if v.source != "define"}
        cfg, _, _ = apply(plan, typed)
        files = sum(c.count or 0 for c in counts)
        arms = len(cfg.programs) * len(factor_combinations(cfg.levels()))
    except (ScutError, Refusal, tomllib.TOMLDecodeError) as e:
        return Preview(tuple(counts), error=str(e).splitlines()[0])
    if cancelled():
        raise Cancelled
    return Preview(tuple(counts), tasks=files * arms, arms=arms, inputs_total=files)
