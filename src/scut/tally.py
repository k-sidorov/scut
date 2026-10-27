"""Counting finished tasks across compute nodes: who finished last?

On Slurm, each task's `submit.slurm.run_one` runs on some node, and the one
that finishes an array (or the whole campaign) is the one that should say so,
at once, by an alert that it can mail (`scut.alerts`, `scut.notify`).  The
nodes share only a filesystem, usually NFS, so "am I the last?" is answered
with **numbered tickets**:

* Each finishing task creates the lowest-numbered free file ``<dir>/1``,
  ``<dir>/2``, ... with an exclusive create (``O_CREAT | O_EXCL``), and writes
  its record into it.  An exclusive create is decided by the file server, so no
  two tasks get the same number, and nobody skips one.
* The task that gets ticket N, where N is how many there are, finished last.

Counting the files in a directory instead would be simpler, but NFS clients
cache directory listings for up to a minute: two tasks finishing together on
different nodes could each see the other's file missing, and then neither
would know it was last.  The listing is still used, as a hint of where to
start, since it can only lag behind, never run ahead.

A task that dies before it gets here (a failed node, a SIGKILLed wrapper, a
job killed at its time limit) takes no ticket, so its array never counts as
finished from the nodes; Slurm's FAIL mail and ``scut submit`` (and #16's
``lost``) are what notice those.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

READ_TRIES = 5  # a ticket whose taker has not written its record yet
READ_PAUSE = 0.5  # seconds


def take_ticket(directory: Path, record: dict[str, Any]) -> int:
    """Take the lowest free ticket in `directory` and write `record` into it.  -> its number."""
    directory.mkdir(parents=True, exist_ok=True)
    number = sum(1 for _ in directory.iterdir()) + 1
    while True:
        try:
            fd = os.open(directory / str(number), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            number += 1
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(record))
        return number


def claim(path: Path) -> bool:
    """Create `path` if nobody has.  -> whether this call created it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
    except FileExistsError:
        return False
    return True


def read_tickets(directory: Path, count: int) -> list[dict[str, Any] | None]:
    """The records of tickets 1..`count`; None for one still unwritten after a few tries.

    Only the holder of ticket `count` calls this, so all of them exist; one
    may have been created a moment ago and not written yet.
    """
    out: list[dict[str, Any] | None] = []
    for number in range(1, count + 1):
        record = None
        for attempt in range(READ_TRIES):
            try:
                record = json.loads((directory / str(number)).read_text())
                break
            except (OSError, json.JSONDecodeError):
                if attempt < READ_TRIES - 1:
                    time.sleep(READ_PAUSE)
        out.append(record)
    return out


def failures_by_host(records: list[dict[str, Any]]) -> dict[str, int]:
    """How many of `records` exited nonzero, per host, most first.

    Failures piling up on one node is a broken node, not a flaky program, and
    only shows when they are counted per node.
    """
    counts: dict[str, int] = {}
    for r in records:
        if r.get("exit_code") != 0:
            host = str(r.get("host", "?"))
            counts[host] = counts.get(host, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
