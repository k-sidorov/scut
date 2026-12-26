"""A `Snapshot` as plain lines: for ``status``, ``status --watch`` and the viewer's header.

No colour and no terminal control here; the caller decides how to draw.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from scut.snapshot.model import IMBALANCE, MISSING_KINDS, STATES, Arm, ArmProgress, Snapshot
from scut.snapshot.poller import Poller


def number(n: int) -> str:
    """``6 000``: thin groups, as the issue's mock-ups write them."""
    return f"{n:,}".replace(",", " ")


def counts_line(s: Snapshot) -> str:
    parts = []
    for state in STATES:
        if s.effective.get(state):
            part = f"{state} {number(s.effective[state])}"
            # Still done: Slurm ended a step of these OUT_OF_MEMORY (#100).
            if state == "done" and s.oom:
                part += f" ({number(s.oom)} oom)"
            parts.append(part)
    line = "  ".join(parts)
    if s.missing:
        kinds = ", ".join(f"{k} {s.missing[k]}" for k in MISSING_KINDS if s.missing.get(k))
        line += f"  ({kinds})"
    return line


def backlog_line(s: Snapshot) -> str:
    if s.backlog is None:
        return f"Slurm: {s.slurm}" if s.slurm != "off" else ""
    b = s.backlog
    quota = "?" if b.quota is None else number(b.quota)
    free = "?" if b.free is None else number(b.free)
    return (
        f"backlog: {number(b.not_submitted)} not submitted · quota {quota} · "
        f"in use {number(b.in_use)} · free {free}"
    )


def bar(fraction: float, width: int = 20) -> str:
    filled = round(fraction * width)
    return "█" * filled + "░" * (width - filled)


def arm_line(a: ArmProgress, width: int, *, skewed: bool = False) -> str:
    """One arm: how far, how it ended, how much is left (compact: fits 80 columns)."""
    kinds = ("done", "failed", "killed", "missing", "aborted")
    ended = [f"{k} {number(a.counts[k])}" for k in kinds if a.counts.get(k)]
    left = a.total - a.finished - a.counts.get("missing", 0) - a.counts.get("aborted", 0)
    if left:
        ended.append(f"left {number(left)}")
    flag = "  (!) behind" if skewed else ""
    name = f"{a.arm.describe():<{width}s}"
    return f"{name} {bar(a.fraction)} {a.fraction:4.0%}  {'  '.join(ended)}{flag}"


def colocation_line(s: Snapshot) -> str:
    c = s.colocation
    if not c.complete:
        return ""
    return (
        f"co-located: {number(c.same)} / {number(c.complete)} inputs ran every arm "
        f"on one node ({c.same / c.complete:.0%})"
    )


def behind(s: Snapshot) -> set[Arm]:
    """The arms to flag when the campaign is imbalanced: the slowest ones."""
    if not s.imbalanced:
        return set()
    best = max(a.fraction for a in s.arms)
    return {a.arm for a in s.arms if best - a.fraction > IMBALANCE}


def loading_line(s: Snapshot) -> str:
    """How far a partial snapshot has got; empty for a complete one."""
    if s.loading is None:
        return ""
    r = s.loading
    return (
        f"reading outcome.json: {number(r.read)} / {number(r.total)} "
        f"{bar(r.fraction)} {r.fraction:4.0%}  (counts and arms when done)"
    )


def summary(s: Snapshot, *, max_arms: int = 12) -> list[str]:
    """The campaign block of ``status --watch`` and the viewer: counts, backlog, arms.

    A partial snapshot (`Snapshot.loading`) gets its progress instead: counts
    and arms over half the outcomes would be wrong, not just incomplete.
    """
    first = f"{number(len(s.tasks))} tasks · {len(s.arms)} arms · {number(s.inputs)} inputs"
    if s.loading is not None:
        return [first, loading_line(s)]
    lines = [
        first + (f" · produced {number(s.produced)}" if s.produced is not None else ""),
        counts_line(s),
    ]
    if b := backlog_line(s):
        lines.append(b)
    width = max((len(a.arm.describe()) for a in s.arms[:max_arms]), default=0)
    slow = behind(s)
    lines += [arm_line(a, width, skewed=a.arm in slow) for a in s.arms[:max_arms]]
    if len(s.arms) > max_arms:
        lines.append(f"... and {len(s.arms) - max_arms} more arms")
    if c := colocation_line(s):
        lines.append(c)
    if s.missing:
        lines.append("missing: killed by Slurm before writing an outcome (why: in brackets)")
    return lines


def short_path(path: Path) -> str:
    """Relative to here if under it, else ``…/<experiment>/<version>/tasks.json``."""
    try:
        return str(path.resolve().relative_to(Path.cwd()))
    except ValueError:
        parts = path.parts
        return str(path) if len(parts) <= 4 else "…/" + "/".join(parts[-4:])


def header(s: Snapshot, interval: float | None = None) -> str:
    every = f" (every {interval:.0f}s)" if interval else ""
    return f"{short_path(Path(s.tasks_path))}   refreshed {s.taken_at[11:19]}{every}"


CLEAR = "\033[H\033[2J"


def watch(
    poller: Poller,
    interval: float,
    *,
    out: TextIO,
    clear: bool,
    sleep: Callable[[float], None] = time.sleep,
    rounds: int | None = None,
) -> int:
    """``status --watch``: redraw the summary every `interval` seconds until Ctrl-C.

    `clear` redraws in place (a terminal); otherwise each refresh is appended,
    which is what a log file or a dumb terminal wants.  `rounds` is for tests.
    """
    done = 0
    try:
        while rounds is None or done < rounds:
            s = poller.refresh()
            if clear:
                out.write(CLEAR)
            else:
                out.write("\n")
            out.write("\n".join([header(s, interval), *summary(s)]) + "\n")
            out.flush()
            done += 1
            if rounds is None or done < rounds:
                sleep(interval)
    except KeyboardInterrupt:
        out.write("\n")
    return 0
