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
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # not at run time: a parser runs without scut installed
    from scut.wrap import Context

EVENT_MARKER = "| EVT "
PARSER_VERSION = "4.0"

# loguru colors its output when it believes someone is watching, which includes
# a CI runner (CI and GITHUB_ACTIONS set) and FORCE_COLOR, even with stderr a
# pipe.  The escapes break the timestamp and trail the JSON payload, so every
# event of such a run was dropped without a word; they go before anything else.
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")


def on_start(ctx: Context) -> None:
    ctx.emit({"type": "meta", "parser": "loguru_evt", "parser_version": PARSER_VERSION})


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MICROSECOND = timedelta(microseconds=1)


def _parse_time_us(ts: str) -> int:
    """A loguru timestamp as integer microseconds since the Unix epoch, like
    the wrapper's ``_ts_us``.

    Integer arithmetic on the timedelta, not ``datetime.timestamp()``, which
    goes through a float and so can be off by a microsecond.
    """
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            # loguru writes local time without an offset; say so explicitly.
            when = datetime.strptime(ts, fmt).astimezone()
        except ValueError:
            continue
        return (when - _EPOCH) // _MICROSECOND
    raise ValueError(ts)


def on_stderr(ctx: Context, line: str) -> None:
    line = _ANSI_ESCAPE.sub("", line)
    if not line.strip() or "|" not in line:
        return  # blank, or a "\n" inside a log message
    ts, level, message = (x.strip() for x in line.split("|", 2))
    try:
        log_time_us = _parse_time_us(ts)
    except ValueError:
        return  # not a loguru record (e.g. solver output with a pipe)

    if EVENT_MARKER in message:
        payload = message.split(EVENT_MARKER, 1)[1]
        try:
            ctx.emit({"log_time_us": log_time_us, **json.loads(payload)})
        except json.JSONDecodeError:
            ctx.emit({"log_time_us": log_time_us, "type": "malformed_event", "raw": payload[:500]})
        return

    if level in ("WARNING", "ERROR", "CRITICAL"):
        ctx.emit(
            {"log_time_us": log_time_us, "type": "log", "level": level, "message": message[:500]}
        )


def on_exit(ctx: Context, code: int | None) -> None:
    ctx.emit({"type": "meta", "parser_exit": code})
