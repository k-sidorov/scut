"""Reading the ``outcome.json`` of every started task, as rarely as possible.

The first read of a large campaign is one file per task, and on a busy cluster
filesystem that took more than 90 seconds for one user.  So the reader is an
iterator: each step it yields says how far reading has got, and between steps
the caller may show what has been read so far (`OutcomeReader.outcomes`).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from scut.model import Task

from .model import Loading

#: Seconds between the steps an `OutcomeReader` yields while it reads.
PROGRESS_EVERY = 2.0


@dataclass(frozen=True, slots=True)
class Hit:
    """The cache has looked at this task before.  `value` is what it found, or None
    if the task had no ``outcome.json`` then."""

    value: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class Miss:
    """The cache has not looked at this task (or must look again)."""


class OutcomeCache:
    """What has been read of each task's ``outcome.json``, for the session.

    A task is known by its id *and* its Slurm job id, so a resubmitted task is
    read afresh.  What is kept depends on the task: a ``submitted`` task with no
    file yet may still get one, so that is not remembered; a task that is
    settled and has none never will, so that is (and is not asked about again).
    """

    def __init__(self) -> None:
        self._found: dict[tuple[str, str | None], dict[str, Any] | None] = {}

    def lookup(self, task: Task) -> Hit | Miss:
        key = (task["id"], task.get("slurm_job_id"))
        if key not in self._found:
            return Miss()
        return Hit(self._found[key])

    def remember(self, task: Task, found: dict[str, Any] | None) -> None:
        if found is not None or task["status"] != "submitted":
            self._found[(task["id"], task.get("slurm_job_id"))] = found


class OutcomeReader:
    """Each started task's ``outcome.json``, read in task order, and kept.

    A ``submitted`` task's is looked for on every refresh until it appears.
    A settled task's is read once per session, found or not: it only adds the
    node and the run time, but that is what the co-location count needs without
    asking ``sacct`` about every finished task.

    One reader is made per refresh, and iterated once: it yields a `Loading`
    before the first read and then roughly every `PROGRESS_EVERY` seconds, so
    that the top of a table can be drawn at once and filled in as the rest
    arrives.  The time the caller spends between two steps is measured, and
    the steps are spaced to keep it under a tenth of the total: building a
    partial snapshot goes over every task (0.3 s for 20 000 of them on a
    laptop), and the viewer then draws it on the same interpreter.
    """

    def __init__(
        self,
        tasks: list[Task],
        cache: OutcomeCache,
        monotonic: Callable[[], float],
    ) -> None:
        #: Task id -> its ``outcome.json``.  A task with none (yet) has no key:
        #: nothing in scut tells "not looked for" apart from "not there", except
        #: `unread`.
        self.outcomes: dict[str, dict[str, Any]] = {}
        #: The ids of the tasks whose file has not been looked for yet.
        self.unread: set[str] = set()
        self._cache = cache
        self._monotonic = monotonic
        self._todo: list[Task] = []
        for t in tasks:
            if t["status"] == "pending":
                continue
            match cache.lookup(t):
                case Miss():
                    self._todo.append(t)
                case Hit(value=None):
                    pass  # looked, and nothing was there
                case Hit(value=found):
                    assert found is not None  # noqa: S101 -- narrowing: `Hit(value=None)` is above
                    self.outcomes[t["id"]] = found
        self.unread = {t["id"] for t in self._todo}

    def __iter__(self) -> Iterator[Loading]:
        from scut.products import read_outcome  # lazily: `scut --help` need not import it

        total = len(self._todo)
        yield Loading(0, total)
        due, every = self._monotonic(), PROGRESS_EVERY
        for n, t in enumerate(self._todo, 1):
            found = read_outcome(t["run_dir"])
            if found is not None:
                self.outcomes[t["id"]] = found
            self.unread.discard(t["id"])
            self._cache.remember(t, found)
            if n < total and self._monotonic() - due >= every:
                yielded = self._monotonic()
                yield Loading(n, total)
                due = self._monotonic()
                every = max(PROGRESS_EVERY, 9 * (due - yielded))
