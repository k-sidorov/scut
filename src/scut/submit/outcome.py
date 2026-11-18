"""The outcome file of a local run: ``<version_dir>/schedules/<id>.json``.

Written by ``local.run_local`` (``running`` at start, terminal at exit) and read
by ``scut schedule list``.  It is what makes a run's state survive a reboot
(systemd forgets a service's history; the file does not) and what distinguishes
``lost`` -- started and never finished -- from ``missed``.
"""

from __future__ import annotations

import json
from enum import StrEnum
from pathlib import Path
from typing import Any

from scut.config import ScutError

from .common import write_json


class State(StrEnum):
    """The state of one scheduled local run, as ``scut schedule list`` reports it.

    A `StrEnum`, so that it is stored and printed as its plain value
    (``"done"``) and compares equal to it.  the agent-help manual must document
    each one; a test holds it to that.
    """

    #: The timer is set and has not fired.
    SCHEDULED = "scheduled"
    #: The run has started and not ended.
    RUNNING = "running"
    #: Every task it ran exited 0.
    DONE = "done"
    #: A task exited non-zero, or the run was refused before it started any.
    FAILED = "failed"
    #: The time passed and the run never started (machine off, or past ``--grace``).
    MISSED = "missed"
    #: Cut off by ``--until`` or a signal; its tasks are ``pending`` again.
    INTERRUPTED = "interrupted"
    #: A dependency changed under the campaign (`scut.halt`).
    HALTED = "halted"
    #: Another scut run held ``tasks.json``; this one did nothing.
    LOCKED = "locked"
    #: Started and never recorded an end: killed, or the machine went down.
    LOST = "lost"

    @classmethod
    def parse(cls, value: str) -> State:
        """`value` as a state; an outcome file with any other value is refused
        rather than passed on, since every reader switches on it."""
        try:
            return cls(value)
        except ValueError:
            raise ScutError(
                f"unknown schedule state {value!r}; expected one of {', '.join(cls)}"
            ) from None

    @property
    def is_terminal(self) -> bool:
        """Whether the run is over: anything but ``scheduled`` and ``running``."""
        return self not in (State.SCHEDULED, State.RUNNING)


def path(tasks_path: Path, schedule_id: str) -> Path:
    return tasks_path.parent / "schedules" / f"{schedule_id}.json"


write = write_json


def read(file: Path) -> dict[str, Any] | None:
    if not file.exists():
        return None
    out: dict[str, Any] = json.loads(file.read_text())
    return out


def recorded_state(outcome: dict[str, Any] | None) -> State | None:
    """The state an outcome file records, or None if there is none."""
    return State.parse(outcome["outcome"]) if outcome else None


def derive_state(
    outcome: dict[str, Any] | None, service: dict[str, str], timer: dict[str, str]
) -> State:
    """The state of one schedule, from what scut and systemd each know.

    The outcome file wins: scut wrote it, and unlike systemd's view it
    survives a reboot.  A ``running`` outcome whose service is no longer active
    means the run was killed before it could record anything -- ``lost``.
    """
    active = service.get("ActiveState") in ("active", "activating", "reloading", "deactivating")
    recorded = recorded_state(outcome)
    if recorded is State.RUNNING:
        return State.RUNNING if active else State.LOST
    if recorded is not None:
        return recorded
    if active:
        return State.RUNNING
    if timer.get("NextElapseUSecRealtime"):
        return State.SCHEDULED
    return State.MISSED  # the time passed and the run never started
