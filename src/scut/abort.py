"""Aborting a campaign: cancel its Slurm jobs, and record that it was given up on.

``scut abort`` is for a campaign that is still in the queue or running and
should not go on: its failures say something is wrong, and the fix means a new
campaign (``scut build``).  Cancelling by hand (``scancel``) leaves
``tasks.json`` saying ``submitted`` for tasks that will never run, and leaves
the campaign open to the next ``scut submit``, which would queue its backlog.

What abort does, under the task-set lock (so that no ``scut submit`` adds jobs
while it works):

1. Records what already finished (`settle_unrecorded`, ``reconcile``): the
   failures that triggered the abort are evidence, and stay ``failed``.
2. Cancels the Slurm arrays that still have a ``submitted`` task, one
   ``scancel`` per few dozen arrays, not per task.  A running task gets
   SIGTERM, which `submit.slurm.run_one` passes on to the wrapper, so it keeps
   its ``outcome.json`` (``signal: 15``), like a run cut off at the time limit.
   Before that it asks Slurm to send no mail for them (`silence_mail`), so that
   one abort is not a mail per array.
3. Only when Slurm has cancelled them, writes ``<campaign>/ABORTED.json`` and
   moves every task still ``pending`` or ``submitted`` to ``aborted``.

Why this order: a ``scancel`` that fails leaves the campaign as it was, so
running ``scut abort`` again is the retry; a crash after it leaves jobs that
are gone and a record that is not, which the second run completes.  Aborting
an aborted campaign changes nothing.

Why a record file *and* a task status.  The status keeps ``scut status`` true:
a task that was cancelled is neither ``pending`` (``scut submit`` would run it
again, into a run directory that holds a killed run) nor ``submitted`` (nothing
will ever settle it).  An older scut that does not know the status finds no
``pending`` task, and so submits nothing.  The file is what stops the rest:
``scut submit``, a scheduled local run and ``scut build --extend`` refuse an
aborted campaign (`check`), the same way as for a changed dependency
(`scut.halt`), whose remedy is the same: a new campaign.

Not done, deliberately: waiting for the jobs to end (a poll on a login node;
the next ``scut status`` and the run dirs show how it ended), and resuming an
aborted campaign (what was cancelled has partial output in its run dirs;
the numbered campaign dirs exist so that a rerun is a new one).
"""

from __future__ import annotations

import json
import socket
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from scut import clock

from .config import Refusal, ScutError
from .model import Task, TasksFile
from .products import reconcile
from .submit.common import LOCKED, persist, task_lock, write_json

#: In the campaign's directory, beside its tasks.json: the campaign was aborted.
ABORT_FILE = "ABORTED.json"

#: Array ids per ``scancel``: a few calls for any campaign, an argv that stays short.
SCANCEL_BATCH = 50

REMEDY = "fix what went wrong and `scut build` a new campaign; an aborted one is not resumed"


def path(tasks_path: Path) -> Path:
    return tasks_path.parent / ABORT_FILE


@dataclass(frozen=True, slots=True)
class AbortRecord:
    """``ABORTED.json``: when and where a campaign was aborted, and why."""

    #: When, ``clock.iso``.
    at: str
    #: The host the abort ran on.
    host: str
    #: What the user said (``--reason``); empty if nothing.
    reason: str
    #: The Slurm arrays that were cancelled (their job ids).
    arrays: list[str]
    #: How many tasks were moved to ``aborted``.
    tasks: int
    #: Fields a newer scut wrote, kept.
    unknown: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            **self.unknown,
            "at": self.at,
            "host": self.host,
            "reason": self.reason,
            "arrays": self.arrays,
            "tasks": self.tasks,
        }

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> AbortRecord:
        known = {"at", "host", "reason", "arrays", "tasks"}
        arrays = record.get("arrays")
        tasks = record.get("tasks")
        return cls(
            at=str(record.get("at", "")),
            host=str(record.get("host", "")),
            reason=str(record.get("reason", "")),
            arrays=[str(a) for a in arrays] if isinstance(arrays, list) else [],
            tasks=tasks if isinstance(tasks, int) else 0,
            unknown={k: v for k, v in record.items() if k not in known},
        )

    def describe(self) -> str:
        why = f": {self.reason}" if self.reason else ""
        return f"aborted at {self.at} on {self.host}{why}"


def read(tasks_path: Path) -> AbortRecord | None:
    """The campaign's abort record, or None if it was not aborted."""
    try:
        text = path(tasks_path).read_text()
    except FileNotFoundError:
        return None
    return AbortRecord.from_json(json.loads(text))


def check(tasks_path: Path) -> None:
    """Refuse to run, submit or extend an aborted campaign."""
    record = read(tasks_path)
    if record is not None:
        raise Refusal(f"{tasks_path.parent.name} was {record.describe()}", REMEDY)


@dataclass(frozen=True, slots=True)
class Plan:
    """What aborting a campaign now would cancel."""

    #: The Slurm arrays with a task still ``submitted``, or queued by an
    #: interrupted submit whose record is not yet in tasks.json.
    arrays: list[str]
    #: Tasks queued or running (``submitted``) now.
    submitted: int
    #: Tasks not yet submitted (``pending``).
    pending: int


def array_of(job_id: str) -> str:
    """The array a task's job belongs to: ``12345_7`` -> ``12345``."""
    return job_id.partition("_")[0]


def plan(data: TasksFile, tasks_path: Path) -> Plan:
    """What an abort of `data` would cancel, from the recorded job ids."""
    # Imported here: submit.slurm refuses aborted campaigns, so it imports this module.
    from .submit.slurm import UnrecordedBatch, unrecorded_dir

    submitted = [t for t in data["tasks"] if t["status"] == "submitted"]
    arrays = {array_of(t["slurm_job_id"]) for t in submitted if t["slurm_job_id"]}
    for file in unrecorded_dir(tasks_path).glob("*.json"):
        arrays.add(UnrecordedBatch.from_json(json.loads(file.read_text())).array)
    return Plan(
        # Job ids are numbers: numeric order is submission order.
        arrays=sorted(arrays, key=int),
        submitted=len(submitted),
        pending=sum(1 for t in data["tasks"] if t["status"] == "pending"),
    )


def _slurm(argv: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(argv, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        raise ScutError(f"{argv[0]} not found; please check your Slurm configuration") from None


def silence_mail(arrays: list[str]) -> None:
    """Ask Slurm to send no mail about `arrays`, which are about to be cancelled.

    A cancelled array would otherwise mail as it ends, which is what makes a
    by-hand ``scancel`` noisy.  The mail type is fixed at submission, and
    ``scontrol update`` is the one way to change it afterwards.  Best effort: a
    cluster that does not allow it gets a warning, and the abort goes on.
    """
    failed = []
    for array in arrays:
        r = _slurm(["scontrol", "update", f"JobId={array}", "MailType=NONE"])
        if r.returncode != 0:
            failed.append(array)
            logger.debug(f"scontrol update JobId={array} MailType=NONE: {r.stderr.strip()}")
    if failed:
        logger.warning(
            f"could not turn off Slurm's mail for {len(failed)} of {len(arrays)} arrays; "
            f"cancelling them may send some"
        )


def still_queued(arrays: list[str]) -> list[str]:
    """The arrays of `arrays` that Slurm still lists (queued, running or ending)."""
    r = _slurm(["squeue", "-h", "-r", "-o", "%i", "-j", ",".join(arrays)])
    # A job id Slurm has forgotten is an error from squeue, and means "gone".
    return sorted({array_of(line) for line in r.stdout.split()} & set(arrays), key=int)


def cancel(arrays: list[str]) -> None:
    """``scancel`` `arrays`, or raise if any is still in the queue afterwards.

    ``scancel`` exits nonzero for a job id that already ended, which is not a
    failure here (the array finished while we were cancelling it), so what
    counts is what the queue still holds.
    """
    for i in range(0, len(arrays), SCANCEL_BATCH):
        batch = arrays[i : i + SCANCEL_BATCH]
        r = _slurm(["scancel", *batch])
        if r.returncode == 0:
            continue
        left = still_queued(batch)
        if left:
            raise ScutError(
                f"scancel failed ({r.stderr.strip() or f'exit {r.returncode}'}) and Slurm "
                f"still lists arrays {', '.join(left)}; nothing was recorded, run "
                f"`scut abort` again"
            )


@dataclass(frozen=True, slots=True)
class Result:
    """What an abort did (or, with ``dry_run``, would do)."""

    dry_run: bool
    #: The arrays cancelled (or that would be).
    arrays: list[str]
    #: Tasks that were queued or running, now ``aborted``.
    cancelled: int
    #: Tasks that had not been submitted, now ``aborted``.
    never_submitted: int
    #: ``done`` and ``failed`` tasks, which keep their status.
    finished: int
    #: The record of an earlier abort, if there was one: nothing but a retry then.
    already_aborted: AbortRecord | None

    def to_json(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "arrays": self.arrays,
            "cancelled": self.cancelled,
            "never_submitted": self.never_submitted,
            "finished": self.finished,
            "already_aborted": self.already_aborted.to_json() if self.already_aborted else None,
        }


def _move_to_aborted(tasks: list[Task]) -> int:
    n = 0
    for t in tasks:
        if t["status"] in ("pending", "submitted"):
            t["status"] = "aborted"
            n += 1
    return n


def abort(tasks_path: Path, *, reason: str = "", dry_run: bool = False) -> tuple[Result, int]:
    """Abort the campaign of `tasks_path`.  -> the result, and an exit code
    (`LOCKED` if a scut run holds the task set, else 0)."""
    tasks_path = tasks_path.resolve()  # `latest` -> its number
    with task_lock(tasks_path) as held:
        if not held:
            logger.error(f"{tasks_path} is locked by a running scut run; not aborting")
            return Result(dry_run, [], 0, 0, 0, None), LOCKED
        from .submit.slurm import settle_unrecorded  # see `plan`

        before = read(tasks_path)
        data: TasksFile = json.loads(tasks_path.read_text())
        if not dry_run:
            settle_unrecorded(data, tasks_path)
        # Not persisted yet, and not at all for a dry run.
        if reconcile(data) and not dry_run:
            persist(data, tasks_path)
        todo = plan(data, tasks_path)
        finished = sum(1 for t in data["tasks"] if t["status"] in ("done", "failed"))
        result = Result(
            dry_run, todo.arrays, todo.submitted, todo.pending, finished, already_aborted=before
        )
        if dry_run:
            return result, 0
        if todo.arrays:
            silence_mail(todo.arrays)
            cancel(todo.arrays)
        if before is None:
            write_json(
                path(tasks_path),
                AbortRecord(
                    at=clock.iso(clock.now()),
                    host=socket.gethostname(),
                    reason=reason,
                    arrays=todo.arrays,
                    tasks=todo.submitted + todo.pending,
                ).to_json(),
            )
        if _move_to_aborted(data["tasks"]):
            persist(data, tasks_path)
        return result, 0
