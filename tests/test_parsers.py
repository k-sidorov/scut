"""The stock parser, fed lines directly rather than through a wrapped run."""

from __future__ import annotations

import json
from pathlib import Path

from scut.parsers import loguru_evt
from scut.wrap import Context

PLAIN = '2026-10-30 20:25:50.580 | DEBUG    | __main__:<module>:4 - | EVT {"type":"tick"}'

# What loguru writes when it decides to colorize, which it does on GitHub
# Actions (CI and GITHUB_ACTIONS set) even though stderr is a pipe.
COLORED = (
    "\x1b[32m2026-10-30 20:25:50.580\x1b[0m | \x1b[34m\x1b[1mDEBUG   \x1b[0m | "
    "\x1b[36m__main__\x1b[0m:\x1b[36m<module>\x1b[0m:\x1b[36m4\x1b[0m - "
    '\x1b[34m\x1b[1m| EVT {"type":"tick"}\x1b[0m'
)

COLORED_WARNING = (
    "\x1b[32m2026-10-30 20:25:50.580\x1b[0m | \x1b[33m\x1b[1mWARNING \x1b[0m | m:f:1 - "
    "\x1b[33m\x1b[1mlow memory\x1b[0m"
)


def parse(tmp_path, line):
    ctx = Context(tmp_path, [])
    try:
        loguru_evt.on_stderr(ctx, line)
    finally:
        ctx.close()
    return [json.loads(x) for x in Path(ctx.events_path.name).read_text().splitlines()]


def test_reads_an_event(tmp_path):
    assert [e["type"] for e in parse(tmp_path, PLAIN)] == ["tick"]


def test_reads_an_event_from_colored_output(tmp_path):
    """Colored output once lost every event of a run, silently."""
    (event,) = parse(tmp_path, COLORED)
    assert event["type"] == "tick"
    assert "log_time" in event


def test_counts_a_colored_warning_by_its_level(tmp_path):
    (event,) = parse(tmp_path, COLORED_WARNING)
    assert (event["type"], event["level"], event["message"]) == (
        "log",
        "WARNING",
        "m:f:1 - low memory",
    )
