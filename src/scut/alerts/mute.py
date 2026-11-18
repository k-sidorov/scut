"""Muting a campaign: a file beside its tasks.json that silences its pushes."""

from __future__ import annotations

import json
import os
import socket
import uuid
from pathlib import Path

from scut import clock

#: In the campaign's directory, beside its tasks.json: the campaign is muted.
MUTE_FILE = "MUTED.json"


def mute_path(tasks_path: Path) -> Path:
    return tasks_path.parent / MUTE_FILE


def is_muted(tasks_path: Path) -> bool:
    """Whether the campaign of `tasks_path` is muted; an unreadable directory is not."""
    try:
        return mute_path(tasks_path).exists()
    except OSError:
        return False


def mute(tasks_path: Path) -> bool:
    """Mute the campaign of `tasks_path`.  -> whether it was not muted before.

    Muting is a property of the campaign, not of one command, so that it
    holds for everything that may alert about it: the runs on the nodes, a
    local or timed run, and a later ``scut submit``.  Its alerts are still
    recorded (and listed by ``scut alerts``); they are not pushed, not shown by
    the banner, and Slurm sends no job mail for arrays submitted while muted.
    A file in the campaign's directory, so that a node sees it with one stat,
    it goes when the campaign does, and ``ls`` shows it.
    """
    path = mute_path(tasks_path)
    was_muted = path.exists()
    record = {"at": clock.iso(clock.now()), "host": socket.gethostname()}
    tmp = path.with_name(f".{MUTE_FILE}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return not was_muted


def unmute(tasks_path: Path) -> bool:
    """Unmute the campaign of `tasks_path`.  -> whether it was muted.

    Alerts emitted while it was muted stay unpushed: unmuting is about what
    happens next, not a backlog of pushes about the past.
    """
    path = mute_path(tasks_path)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True
