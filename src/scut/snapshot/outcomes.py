"""Reading the ``outcome.json`` of every started task, as rarely as possible.

The first read of a large campaign is one file per task, and on a busy cluster
filesystem that took more than 90 seconds for one user.  So the reader is an
iterator: each step it yields says how far reading has got, and between steps
the caller may show what has been read so far (`OutcomeReader.outcomes`).

The files are read `READERS` at a time (`scut.products.iter_outcomes`, which a
campaign's summary job reads them with too).  Each read is a round trip to the
filesystem's metadata server, spent waiting rather than working: on
DelftBlue's ``/scratch``, one at a time read 6 files a second, and 8 at a
time read 46.  The load on the server is the same number of requests, sent
sooner.  `READERS` stays small all the same: many more in flight from one
login node is the kind of I/O pattern HPC staff ask about.
"""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from scut.halt import halted_outcome
from scut.model import Task
from scut.postprocess import Summary
from scut.products import READERS, Found, iter_outcomes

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

    def seed(self, tasks: list[Task], summary: Summary) -> int:
        """Remember what `summary` (``postprocess/<n>/summary.json``) holds of `tasks`
        that this cache has not looked at yet; -> how many it supplied.

        This is what lets a finished campaign be shown from one file rather
        than one per task.  Only what the summary *has* is taken, and only
        for the Slurm job the task ran as (`Summary.outcome_of`); what it does
        not have, an outcome may have appeared for since, so it is read from
        the run dir as before.  A halted outcome is never taken either: it is
        what the previous submission left, and the task has been put back
        (and may have run again) since the summary was written.
        """
        supplied = 0
        for t in tasks:
            if t["status"] in ("pending", "aborted"):
                continue
            found = summary.outcome_of(t)
            if found is None or halted_outcome(found) or isinstance(self.lookup(t), Hit):
                continue
            self.remember(t, found)
            supplied += 1
        return supplied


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

    The reads run on up to `readers` threads, ahead of the steps, but their
    results are taken in task order and only on the iterating thread: the
    outcomes, the cache and every `Loading` are as they were when one thread
    read everything, a prefix of the tasks at a time.  With ``readers=1``
    nothing is read ahead: each file is read when its turn comes, on the
    iterating thread (tests with a fake clock rely on that).  A reader dropped
    half way (an error while drawing, Ctrl-C under ``--watch``) waits only for
    the few reads already handed out.
    """

    def __init__(
        self,
        tasks: list[Task],
        cache: OutcomeCache,
        monotonic: Callable[[], float],
        readers: int = READERS,
    ) -> None:
        #: Task id -> its ``outcome.json``.  A task with none (yet) has no key:
        #: nothing in scut tells "not looked for" apart from "not there", except
        #: `unread`.
        self.outcomes: dict[str, dict[str, Any]] = {}
        #: The ids of the tasks whose file has not been looked for yet.
        self.unread: set[str] = set()
        self._cache = cache
        self._monotonic = monotonic
        self._readers = readers
        self._todo: list[Task] = []
        for t in tasks:
            if t["status"] in ("pending", "aborted"):
                continue  # nothing to read: it did not run, or was given up on
            match cache.lookup(t):
                case Miss():
                    self._todo.append(t)
                case Hit(value=None):
                    pass  # looked, and nothing was there
                case Hit(value=found):
                    assert found is not None  # noqa: S101 -- narrowing: `Hit(value=None)` is above
                    self.outcomes[t["id"]] = found
        self.unread = {t["id"] for t in self._todo}

    def __iter__(self) -> Generator[Loading]:
        yield Loading(0, len(self._todo))
        yield from self._take(iter_outcomes([t["run_dir"] for t in self._todo], self._readers))

    def _take(self, found_in_order: Iterable[Found]) -> Iterator[Loading]:
        """Keep each result, in task order; yield a `Loading` when one is due."""
        total = len(self._todo)
        due, every = self._monotonic(), PROGRESS_EVERY
        for n, (t, found) in enumerate(zip(self._todo, found_in_order, strict=True), 1):
            if found is not None:
                self.outcomes[t["id"]] = found
            self.unread.discard(t["id"])
            self._cache.remember(t, found)
            if n < total and self._monotonic() - due >= every:
                yielded = self._monotonic()
                yield Loading(n, total)
                due = self._monotonic()
                every = max(PROGRESS_EVERY, 9 * (due - yielded))
