"""The stock parser, fed lines directly rather than through a wrapped run."""

from __future__ import annotations

import json
from datetime import datetime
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
    assert "log_time_us" in event


def test_times_are_exact_integer_microseconds(tmp_path):
    """No float anywhere: a JSON reader may parse one into less precision than was written."""
    (event,) = parse(tmp_path, PLAIN)
    # loguru writes local time; the millisecond survives exactly, as an integer.
    local = datetime(2026, 10, 30, 20, 25, 50).astimezone()
    assert event["log_time_us"] == int(local.timestamp()) * 1_000_000 + 580_000
    assert isinstance(event["_ts_us"], int)
    assert "_ts" not in event


def test_counts_a_colored_warning_by_its_level(tmp_path):
    (event,) = parse(tmp_path, COLORED_WARNING)
    assert (event["type"], event["level"], event["message"]) == (
        "log",
        "WARNING",
        "m:f:1 - low memory",
    )


def test_loading_a_parser_writes_no_bytecode_beside_it(tmp_path, monkeypatch):
    """A parser lives on a shared filesystem, often in the experiment's repo,
    and every run of an array loads it: thousands of tasks racing to write the
    same ``__pycache__`` there is metadata load on /home or /scratch for no
    gain, and a stray directory in someone's checkout."""
    import sys

    from scut.wrap import load_parser

    monkeypatch.setattr(sys, "dont_write_bytecode", False)  # restored after the test
    monkeypatch.setattr(sys, "path", list(sys.path))
    (tmp_path / "shared_bits.py").write_text("X = 1\n")
    (tmp_path / "nobytecode_parser.py").write_text("import shared_bits\nY = shared_bits.X\n")
    monkeypatch.delitem(sys.modules, "shared_bits", raising=False)
    try:
        assert load_parser(tmp_path / "nobytecode_parser.py").Y == 1
    finally:
        sys.modules.pop("shared_bits", None)
        sys.modules.pop("nobytecode_parser", None)
    assert not (tmp_path / "__pycache__").exists()
