"""Stock parser: lift ``| EVT {...}`` payloads out of loguru-formatted stderr.

Pair it with ``scut.events.emit_event`` in your program.  The contract is that
this parser reads *two* things and no more:

  * the JSON payload behind the ``| EVT `` marker, re-emitted verbatim;
  * the loguru **level** -- every WARNING and ERROR becomes an event, so a
    campaign can count them without this parser knowing what any of them say.

No prose is matched anywhere.  That coupling is what made the previous
generation of parsers go stale every time a log line was reworded.

Copy this file into your own repo and edit it if your program's telemetry is
shaped differently -- a parser is experiment-specific by nature, and this one is
a starting point rather than a framework.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # not at run time: a parser runs without scut installed
    from scut.wrap import Context

EVENT_MARKER = "| EVT "
PARSER_VERSION = "3.1"

# loguru colors its output when it believes someone is watching, which includes
# a CI runner (CI and GITHUB_ACTIONS set) and FORCE_COLOR, even with stderr a
# pipe.  The escapes break the timestamp and trail the JSON payload, so every
# event of such a run was dropped without a word; they go before anything else.
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")


def on_start(ctx: Context) -> None:
    ctx.emit({"type": "meta", "parser": "loguru_evt", "parser_version": PARSER_VERSION})


def _parse_time(ts: str) -> float:
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            # loguru writes local time without an offset; say so explicitly.
            return datetime.strptime(ts, fmt).astimezone().timestamp()
        except ValueError:  # noqa: PERF203 -- two formats, once per line
            continue
    raise ValueError(ts)


def on_stderr(ctx: Context, line: str) -> None:
    line = _ANSI_ESCAPE.sub("", line)
    if not line.strip() or "|" not in line:
        return  # blank, or a "\n" inside a log message
    ts, level, message = (x.strip() for x in line.split("|", 2))
    try:
        log_time = _parse_time(ts)
    except ValueError:
        return  # not a loguru record (e.g. solver output with a pipe)

    if EVENT_MARKER in message:
        payload = message.split(EVENT_MARKER, 1)[1]
        try:
            ctx.emit({"log_time": log_time, **json.loads(payload)})
        except json.JSONDecodeError:
            ctx.emit({"log_time": log_time, "type": "malformed_event", "raw": payload[:500]})
        return

    if level in ("WARNING", "ERROR", "CRITICAL"):
        ctx.emit({"log_time": log_time, "type": "log", "level": level, "message": message[:500]})


def on_exit(ctx: Context, code: int | None) -> None:
    ctx.emit({"type": "meta", "parser_exit": code})
