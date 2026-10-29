"""Running a task set on this machine, no scheduler.

There is no daemon and no queue service.  The ``pending`` tasks in ``tasks.json``
are the queue, and one ``scut submit --local`` process is the scheduler: it
launches tasks as subprocesses, ``jobs`` at a time, and polls them until all are
done.  The lifecycle of one run (``run_local``, then ``_run_locally``):

1. **Guards.**  Started past ``--not-after`` (a systemd timer that fired too
   late): record ``missed`` and exit 0.  ``tasks.json.lock`` already held by
   another run: record ``locked`` and exit ``LOCKED``.  The lock is then held
   for the whole run, so two runs can never claim the same task.
2. **Claim.**  Read ``tasks.json`` and take the ``pending`` tasks in list order
   (at most ``--limit``).  Refuse if the wrapper interpreter is gone or a declared
   dependency changed since ``build`` (outcome ``failed``, with the reason, if
   systemd started the run).  Otherwise, if systemd started it, write outcome
   ``running``.
3. **Feed loop.**  Every ``POLL_SECONDS``: check for a stop request, start tasks
   while fewer than ``jobs`` are running, and reap finished ones.  A finished
   task becomes ``done`` (exit 0) or ``failed`` and ``tasks.json`` is rewritten
   at once, so a crash loses at most the tasks in flight.  "N at a time" is just
   a slot count: a finished task frees a slot for the next tick.
4. **Stop (only if requested).**  SIGTERM, SIGINT or the ``--until`` deadline:
   start nothing new, SIGTERM the running tasks, SIGKILL any still alive after
   ``KILL_GRACE``.  Each task runs in its own process group, and it is the group
   that is signalled, so whatever the program started dies with it rather than
   running on as an orphan; the run ends once every such group is gone.
   Cut-off tasks go back to ``pending`` (flagged ``interrupted``), not
   ``failed``; unstarted ones were never touched.
5. **Wrap-up.**  Outcome is ``interrupted``, ``failed`` or ``done``.  It is
   written to ``<version_dir>/schedules/<id>.json`` (if systemd started the run)
   and printed with ``--json``.  Exit code 1 if any task failed, else 0.
   Alerts (`scut.alerts`): a ``schedule.*`` one if systemd started the run
   (also for ``missed`` and a refusal in phases 1-2), and ``campaign.finished``
   once nothing is left pending.

While it runs, ``running.json`` beside ``tasks.json`` lists the tasks in
flight (`write_running`): they stay ``pending`` in ``tasks.json`` until reaped,
and ``scut view`` must not try the lock to find out (trying it *takes* it, for
a moment in which a starting ``submit`` would be refused).  It is removed when
the run ends; one left behind by a killed run names a pid that is gone.

Nothing but ``tasks.json`` carries state between runs: rerunning picks up
whatever is still ``pending`` -- interrupted and never-started tasks included.
``scut submit --local --at`` adds nothing to this; it only installs a systemd
timer that later runs the same command.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import time
from datetime import datetime
from pathlib import Path
from types import FrameType
from typing import Any

from loguru import logger

from scut import alerts, clock, dependencies
from scut.config import Refusal
from scut.model import Task, TasksFile, WrapperInvocation
from scut.products import produced_from, read_outcome
from scut.tasks import task_argv

from . import outcome
from .common import (
    LOCKED,
    check_wrapper_python,
    pending_tasks,
    persist,
    start_one,
    task_lock,
    write_json,
)

KILL_GRACE = 30  # seconds between SIGTERM and SIGKILL for a local run
REAP_GRACE = 5  # seconds past the SIGKILL to wait for a group to be gone
POLL_SECONDS = 0.2
RUNNING_FILE = "running.json"


def running_path(tasks_path: Path) -> Path:
    return tasks_path.with_name(RUNNING_FILE)


def write_running(tasks_path: Path, running: dict[str, str]) -> None:
    """Record which tasks are in flight (id -> when it started), for viewers only."""
    write_json(
        running_path(tasks_path),
        {"pid": os.getpid(), "host": socket.gethostname(), "running": running},
    )


def _signal_group(pgid: int, sig: int) -> bool:
    """Signal a task's process group; -> whether it still had any process."""
    try:
        os.killpg(pgid, sig)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:  # a member changed uid; it is not ours to kill
        return True


class _Stop:
    """Why a local run stopped early, if it did; set from a signal handler."""

    reason: str | None = None


def run_local(
    tasks_path: Path,
    *,
    limit: int | None = None,
    jobs: int = 1,
    until: datetime | None = None,
    not_after: datetime | None = None,
    schedule_id: str | None = None,
    json_out: bool = False,
) -> int:
    """No scheduler: run the pending tasks here, `jobs` at a time.

    For a machine of your own, now or (``scut submit --local --at``) while it
    would otherwise sit idle; ``cli`` refuses it where Slurm is (`scut.host`).
    A run cut off by `until` or by SIGTERM puts its in-flight tasks back to
    ``pending`` (flagged ``interrupted``), so the next run picks them up rather
    than counting them as failures.

    `schedule_id` is set when systemd started this run; the outcome then also
    goes to ``<version_dir>/schedules/<id>.json`` for ``scut schedule list``.
    """
    # --- Phase 1: guards.  Nothing has been claimed yet, so a refusal here leaves
    # tasks.json untouched.  `summary` is the record of this run, filled in as we go.
    out_file = outcome.path(tasks_path, schedule_id) if schedule_id else None
    started = clock.now()
    summary = {"tasks_path": str(tasks_path), "started_at": clock.iso(started)}
    if schedule_id:
        summary["id"] = schedule_id

    # The timer fired too late (machine was off or busy): skip rather than run
    # at a time the user did not choose.  Not a failure, hence exit 0.
    if not_after is not None and started > not_after:
        logger.warning(
            f"started at {clock.iso(started)}, past the not-after time "
            f"{clock.iso(not_after)}: skipping, recorded as missed"
        )
        _report({**summary, "outcome": "missed"}, out_file, json_out)
        if schedule_id:
            alerts.schedule_ended({**summary, "outcome": "missed"}, tasks_path)
        return 0

    # The lock is held from here to the end of the `with`: phases 2-4 are
    # exclusive, so no other run (manual, scheduled, or Slurm) can claim a task.
    with task_lock(tasks_path) as held:
        if not held:
            logger.error(f"{tasks_path} is locked by another scut run; not starting")
            _report({**summary, "outcome": "locked"}, out_file, json_out)
            return LOCKED

        # --- Phase 2: claim.  Read under the lock, so the pending set cannot
        # change underneath us.
        data: TasksFile = json.loads(tasks_path.read_text())
        wrapper: WrapperInvocation = {
            "wrapper_python": data["wrapper_python"],
            "wrapper_path": data["wrapper_path"],
        }
        remaining = pending_tasks(data, limit)
        try:
            check_wrapper_python(data, remaining)
            if remaining:
                dependencies.check(data, tasks_path)
        except Refusal as r:
            if out_file:  # so `schedule list` says why, rather than `missed`
                refused = {**summary, "outcome": "failed", "error": r.message}
                outcome.write(out_file, refused)
                alerts.schedule_ended(refused, tasks_path)
            raise
        if out_file:
            outcome.write(out_file, {**summary, "outcome": "running"})

        # --- Phases 3-4: feed loop and (if requested) stop; see _run_locally.
        result = _run_locally(
            data,
            tasks_path,
            remaining,
            wrapper,
            jobs=jobs,
            until=until,
            # fd 2: the programs' stdout must not corrupt the
            # JSON on ours.
            child_stdout=2 if json_out else None,
        )

    # --- Phase 5: wrap-up, after the lock is released.
    summary.update(result, finished_at=clock.iso(clock.now()))
    _report(summary, out_file, json_out)
    if schedule_id:
        alerts.schedule_ended(summary, tasks_path)
    alerts.campaign_finished(data, tasks_path)
    return 1 if result["failed"] else 0


def _report(summary: dict[str, Any], out_file: Path | None, json_out: bool) -> None:
    if out_file:
        outcome.write(out_file, summary)
    if json_out:
        print(json.dumps(summary, indent=2))


def _run_locally(  # noqa: PLR0912, PLR0915 -- one scheduling loop; splitting it scatters its state
    data: TasksFile,
    tasks_path: Path,
    remaining: list[Task],
    wrapper: WrapperInvocation,
    *,
    jobs: int = 1,
    until: datetime | None = None,
    child_stdout: int | None = None,
) -> dict[str, Any]:
    """Run `remaining` in list order, at most `jobs` at once.

    List order is instance-major, so with ``jobs > 1`` an input's arms run side
    by side, as they would share an array on the cluster.  State is persisted
    after every task, from this thread only.
    """
    # Setup.  Signal handlers only record *why* to stop; all the work of stopping
    # happens in the loop below, so there is no state change inside a handler.
    stop = _Stop()

    def on_signal(signum: int, _frame: FrameType | None) -> None:
        stop.reason = signal.Signals(signum).name

    previous = {s: signal.signal(s, on_signal) for s in (signal.SIGTERM, signal.SIGINT)}
    logger.info(
        f"running {len(remaining)} task(s) locally, {jobs} at a time"
        + (f", until {until.isoformat()}" if until else "")
    )
    queue = list(remaining)
    running: dict[subprocess.Popen[bytes], Task] = {}
    counts = {"ran": 0, "done": 0, "failed": 0, "interrupted": 0, "not_started": 0}
    terminated_at = None
    # Process groups of the tasks a stop cut off.  A group can outlive its
    # wrapper (a grandchild that ignored SIGTERM, or let go of the pipes), so
    # it is tracked apart from `running` until it is empty.
    stopped: set[int] = set()
    try:
        # Each pass of this loop is one tick: (a) stop check, (b) top up free
        # slots, (c) reap finished tasks.  It ends when nothing is queued and
        # nothing is running -- after a stop, once the killed tasks are reaped
        # and no process of theirs is left.
        while queue or running or stopped:
            # --- (a) Phase 4: stop.  The deadline is polled like a signal.  On the
            # first tick after a stop request, drop the queue (those tasks stay
            # `pending` untouched) and ask the running ones to exit.
            if stop.reason is None and until is not None and clock.now() >= until:
                stop.reason = "deadline"
            if stop.reason and terminated_at is None:
                counts["not_started"], queue = len(queue), []
                logger.warning(
                    f"stopping ({stop.reason}): terminating {len(running)} "
                    f"running task(s); {counts['not_started']} not started"
                )
                # The whole group, not just the wrapper: the wrapper still
                # forwards it to the program, which may receive it twice.
                for proc in running:
                    if _signal_group(proc.pid, signal.SIGTERM):
                        stopped.add(proc.pid)
                terminated_at = time.monotonic()
            # Escalate: any group that ignored SIGTERM for KILL_GRACE is killed.
            if terminated_at and time.monotonic() - terminated_at > KILL_GRACE:
                stopped = {g for g in stopped if _signal_group(g, signal.SIGKILL)}
                if stopped and time.monotonic() - terminated_at > KILL_GRACE + REAP_GRACE:
                    # Unkillable (e.g. stuck in uninterruptible I/O): say so, don't hang.
                    logger.error(
                        f"process group(s) {sorted(stopped)} survived SIGKILL; giving up on them"
                    )
                    stopped = set()

            # --- (b) Phase 3: top up.  Fill free slots in list order.  After a
            # stop the queue is empty, so this is a no-op.
            started_any = False
            while queue and len(running) < jobs:
                t = queue.pop(0)
                argv = task_argv(t, wrapper)
                logger.debug(f"{t['id']}: {' '.join(argv)}")
                t["started_at"] = clock.iso(clock.now())
                running[start_one(argv, t["run_dir"], child_stdout, own_group=True)] = t
                counts["ran"] += 1
                started_any = True

            # --- (c) Phase 3: reap.  A task's status is decided here, from its exit
            # code, and persisted immediately (see `persist`).
            finished = [p for p in running if p.poll() is not None]
            for proc in finished:
                t = running.pop(proc)
                code = proc.returncode
                t["finished_at"] = clock.iso(clock.now())
                if stop.reason is not None and code != 0:
                    # Cut off, not broken: back in the queue for the next run.
                    t["status"], t["interrupted"] = "pending", True
                    t["last_exit_code"] = code
                    counts["interrupted"] += 1
                else:
                    t["status"] = "done" if code == 0 else "failed"
                    t["exit_code"] = code
                    t.pop("interrupted", None)
                    counts["done" if code == 0 else "failed"] += 1
                if t.get("products"):
                    t["produced"] = t["status"] == "done" and produced_from(
                        code, read_outcome(t["run_dir"])
                    )
                persist(data, tasks_path)
            if started_any or finished:
                write_running(
                    tasks_path, {t["id"]: t["started_at"] or "" for t in running.values()}
                )
            # A reaped wrapper's group lingers only while something it started does.
            stopped = {g for g in stopped if _signal_group(g, 0)}
            if not finished:
                time.sleep(POLL_SECONDS)  # idle tick; the only place we wait
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)
        running_path(tasks_path).unlink(missing_ok=True)

    # --- Phase 5 (summary half): classify the run and report it.  A stop that
    # cut nothing off (everything had already finished) is not "interrupted".
    if stop.reason and (counts["interrupted"] or counts["not_started"]):
        outcome = "interrupted"
    else:
        outcome = "failed" if counts["failed"] else "done"
    counts["pending_left"] = sum(1 for t in data["tasks"] if t["status"] == "pending")
    if counts["failed"]:
        logger.warning(f"{counts['failed']} of {counts['ran']} task(s) exited non-zero")
    if outcome == "interrupted":
        logger.warning(
            f"interrupted ({stop.reason}); {counts['pending_left']} task(s) "
            f"still pending, rerun to finish them"
        )
    elif not counts["failed"]:
        logger.success(f"all {counts['ran']} task(s) exited 0")
    return {"outcome": outcome, "stop_reason": stop.reason, **counts}
