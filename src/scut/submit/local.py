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
   (at most ``--limit``).  Refuse if the wrapper interpreter is gone, a declared
   dependency changed since ``build``, or the campaign is halted and what halted
   it is not restored (outcome ``failed``, with the reason, if systemd started
   the run); a halted campaign whose change is undone is resumed (`scut.halt`).
   Otherwise, if systemd started it, write outcome ``running``.
3. **Feed loop.**  Every ``POLL_SECONDS``: check for a stop request, start tasks
   while fewer than ``jobs`` are running, and reap finished ones.  A finished
   task becomes ``done`` (exit 0) or ``failed`` and ``tasks.json`` is rewritten
   at once, so a crash loses at most the tasks in flight.  "N at a time" is just
   a slot count: a finished task frees a slot for the next tick.  A task whose
   run halted the campaign goes back to ``pending``, and nothing new is
   started; the running ones finish (each checks for itself on its way out).
4. **Stop (only if requested).**  SIGTERM, SIGINT or the ``--until`` deadline:
   start nothing new, SIGTERM the running tasks, SIGKILL any still alive after
   ``KILL_GRACE``.  Each task runs in its own process group, and it is the group
   that is signalled, so whatever the program started dies with it rather than
   running on as an orphan; the run ends once every such group is gone.
   Cut-off tasks go back to ``pending`` (flagged ``interrupted``), not
   ``failed``; unstarted ones were never touched.
5. **Postprocess.**  If nothing is left pending, the summary is written and the
   ``[postprocess]`` command, if there is one, runs now, in this process's
   lock, through the wrapper (`scut.postprocess`); a run that stopped early or
   halted does neither.
6. **Wrap-up.**  Outcome is ``halted``, ``interrupted``, ``failed`` or ``done``.
   It is written to ``<version_dir>/schedules/<id>.json`` (if systemd started
   the run) and printed with ``--json``.  Exit code ``HALTED`` (75) if the
   campaign halted, else 1 if any task failed, else 0.  Alerts
   (`scut.alerts`): a ``schedule.*`` one if systemd started the run (also for
   ``missed`` and a refusal in phases 1-2), ``campaign.halted``, and
   ``campaign.finished`` once nothing is left pending.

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

import copy
import json
import os
import signal
import socket
import subprocess
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from types import FrameType
from typing import Any

from loguru import logger

from scut import abort, alerts, clock, halt, postprocess, products
from scut.config import Refusal
from scut.model import HaltRecord, NodeChecks, Task, TasksFile, WrapperInvocation
from scut.products import Found, produced_from, read_outcome
from scut.tasks import task_argv
from scut.wrap import HALT_EXIT, write_summary_only_outcome

from . import outcome
from .common import (
    HALTED,
    LOCKED,
    check_wrapper_python,
    pending_tasks,
    persist,
    start_one,
    task_lock,
    write_json,
)
from .outcome import State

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


class _Tally:
    """The task counts of a `LocalResult`, while the feed loop changes them."""

    ran = 0
    done = 0
    failed = 0
    interrupted = 0
    halted = 0
    not_started = 0


@dataclass(frozen=True, slots=True)
class LocalResult:
    """What the feed loop (`_run_locally`) did.  The counts are of tasks."""

    #: How the run as a whole ended: `State.DONE`, ``FAILED``, ``INTERRUPTED``
    #: or ``HALTED``.
    outcome: State
    #: Why it stopped early: a signal's name, or ``deadline`` for ``--until``;
    #: None if nothing asked it to stop.
    stop_reason: str | None
    #: Started by this run.
    ran: int
    #: Exited 0, and so ``done``.
    done: int
    #: Exited non-zero, and so ``failed``.
    failed: int
    #: Cut off by a stop, and back to ``pending``.
    interrupted: int
    #: Halted (`scut.halt`), and back to ``pending``.
    halted: int
    #: Never started, because of a stop or a halt; still ``pending``.
    not_started: int
    #: ``pending`` in the whole campaign afterwards, those above included.
    pending_left: int


@dataclass(frozen=True, slots=True)
class RunSummary:
    """The record of one `run_local`: printed with ``--json``, written to the
    schedule's outcome file, and the detail of its ``schedule.*`` alert.

    Built at the start and replaced as the run goes on (`dataclasses.replace`),
    so every exit, early ones included, reports the same shape.
    """

    tasks_path: Path
    started_at: datetime
    #: The schedule id, when systemd started the run.
    id: str | None
    outcome: State
    #: Why the run was refused before it started anything (outcome ``failed``).
    error: str | None = None
    #: What the feed loop did; None if it never ran (missed, locked, refused).
    result: LocalResult | None = None
    finished_at: datetime | None = None
    #: The campaign's halt record, for outcome ``halted``.
    halt: HaltRecord | None = None
    nice: int | None = None

    def to_json(self) -> dict[str, Any]:
        """The document ``scut schedule list`` and ``--json`` show; a field
        that does not apply to this run is left out, not null."""
        out: dict[str, Any] = {
            "tasks_path": str(self.tasks_path),
            "started_at": clock.iso(self.started_at),
        }
        if self.nice is not None:
            out["nice"] = self.nice
        if self.id:
            out["id"] = self.id
        out["outcome"] = str(self.outcome)
        if self.error is not None:
            out["error"] = self.error
        if self.result is not None:
            r = self.result
            out["stop_reason"] = r.stop_reason
            out["ran"], out["done"], out["failed"] = r.ran, r.done, r.failed
            out["interrupted"], out["halted"] = r.interrupted, r.halted
            out["not_started"], out["pending_left"] = r.not_started, r.pending_left
        if self.finished_at is not None:
            out["finished_at"] = clock.iso(self.finished_at)
        if self.halt is not None:
            out["halt"] = self.halt.to_json()
        return out


def _effective_nice(requested: int | None) -> int | None:
    """A local runner can only lower priority, including when already niced."""
    return None if requested is None else max(requested, os.getpriority(os.PRIO_PROCESS, 0))


def run_local(
    tasks_path: Path,
    *,
    limit: int | None = None,
    jobs: int = 1,
    nice: int | None = None,
    until: datetime | None = None,
    not_after: datetime | None = None,
    schedule_id: str | None = None,
    json_out: bool = False,
    rerun_postprocess: bool = False,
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
    # tasks.json untouched.  `summary` is the record of this run, replaced as we go.
    out_file = outcome.path(tasks_path, schedule_id) if schedule_id else None
    nice = _effective_nice(nice)
    summary = RunSummary(tasks_path, clock.now(), schedule_id, State.RUNNING, nice=nice)

    # The timer fired too late (machine was off or busy): skip rather than run
    # at a time the user did not choose.  Not a failure, hence exit 0.
    if not_after is not None and summary.started_at > not_after:
        logger.warning(
            f"started at {clock.iso(summary.started_at)}, past the not-after time "
            f"{clock.iso(not_after)}: skipping, recorded as missed"
        )
        missed = replace(summary, outcome=State.MISSED)
        _report(missed, out_file, json_out)
        if schedule_id:
            alerts.schedule_ended(missed.to_json(), tasks_path)
        return 0

    # The lock is held from here to the end of the `with`: phases 2-4 are
    # exclusive, so no other run (manual, scheduled, or Slurm) can claim a task.
    with task_lock(tasks_path) as held:
        if not held:
            logger.error(f"{tasks_path} is locked by another scut run; not starting")
            _report(replace(summary, outcome=State.LOCKED), out_file, json_out)
            return LOCKED

        # --- Phase 2: claim.  Read under the lock, so the pending set cannot
        # change underneath us.
        data: TasksFile = json.loads(tasks_path.read_text())
        wrapper: WrapperInvocation = {
            "wrapper_python": data["wrapper_python"],
            "wrapper_path": data["wrapper_path"],
        }
        remaining = pending_tasks(data, limit)
        if rerun_postprocess and not postprocess.is_declared(data):
            raise Refusal(
                f"{tasks_path} runs nothing at the end (no summary, no command), "
                f"so there is nothing to run again",
                "build a new campaign from a config that does not turn the summary off "
                "(docs/postprocess.rst)",
            )
        try:
            check_wrapper_python(data, remaining)
            abort.check(tasks_path)
            if remaining:
                halt.check(data, tasks_path)
        except Refusal as r:
            if out_file:  # so `schedule list` says why, rather than `missed`
                refused = replace(summary, outcome=State.FAILED, error=r.message).to_json()
                outcome.write(out_file, refused)
                alerts.schedule_ended(refused, tasks_path)
            raise
        if out_file:
            outcome.write(out_file, summary.to_json())
        if rerun_postprocess:
            data["postprocess_due"] = True
        if remaining and postprocess.is_declared(data):
            # Work is about to run: a hook left unfinished (this process was
            # killed during it) would report on an unfinished campaign.
            postprocess.supersede(data, tasks_path)
            data["postprocess_due"] = True
            persist(data, tasks_path)

        # --- Phases 3-4: feed loop and (if requested) stop; see _run_locally.
        result = _run_locally(
            data,
            tasks_path,
            remaining,
            wrapper,
            halt.node_checks(data, tasks_path),
            jobs=jobs,
            nice=nice,
            until=until,
            # fd 2: the programs' stdout must not corrupt the
            # JSON on ours.
            child_stdout=2 if json_out else None,
        )
        # --- Phase 5: the hook, still under the lock; see _postprocess_locally.
        hook_code = _postprocess_locally(
            data, tasks_path, result, nice=nice, child_stdout=2 if json_out else None
        )

    # --- Phase 6: wrap-up, after the lock is released.
    record = halt.read(tasks_path) if result.outcome is State.HALTED else None
    summary = replace(
        summary, outcome=result.outcome, result=result, finished_at=clock.now(), halt=record
    )
    _report(summary, out_file, json_out)
    if schedule_id:
        alerts.schedule_ended(summary.to_json(), tasks_path)
    if record is not None:
        alerts.campaign_halted(tasks_path, record, data)
        return HALTED
    alerts.campaign_finished(data, tasks_path)
    return 1 if result.failed or hook_code else 0


def _postprocess_locally(
    data: TasksFile,
    tasks_path: Path,
    result: LocalResult,
    *,
    nice: int | None,
    child_stdout: int | None,
) -> int:
    """Run the ``[postprocess]`` hook if it is due and the campaign has nothing
    left pending.  -> its exit code; 0 if it did not run.

    A stop or a halt means the campaign is not finished, so the hook waits for
    the run that finishes it.  The hook's failure does not change a task: it is
    in the generation's ``outcome.json`` and an alert.
    """
    if (
        not postprocess.is_due(data)
        or result.pending_left
        or result.outcome
        not in (
            State.DONE,
            State.FAILED,
        )
    ):
        return 0
    generation = postprocess.begin(data, tasks_path)
    postprocess.record(data, generation, job_id=None, after=[])
    persist(data, tasks_path)
    directory = postprocess.generation_dir(tasks_path, generation)
    table = data["postprocess"]
    if table["summary"]:
        _summarize_locally(data, tasks_path, generation, postprocess.local_readers(table))
    if not postprocess.has_command(table):
        write_summary_only_outcome(directory)
        postprocess.repoint_latest(tasks_path, generation)
        return 0
    logger.info(f"running the postprocess hook, generation {generation}, in {directory}")
    code = _run_hook_process(
        postprocess.wrapper_argv(data, tasks_path, generation, on_this_machine=True, nice=nice),
        str(directory),
        child_stdout,
    )
    ended = read_outcome(directory)
    if code == HALT_EXIT and halt.halted_outcome(ended):
        return 0
    if code == 0:
        postprocess.repoint_latest(tasks_path, generation)
        logger.success(f"postprocess generation {generation} landed ({directory})")
    else:
        logger.error(
            f"postprocess generation {generation} failed (exit {code}); "
            f"see {directory}/stderr, then `scut submit --local --postprocess` to run it again"
        )
    alerts.postprocess_ended(
        tasks_path, generation, ended or {"exit_code": code, "signal": None}, directory
    )
    return code


def _summarize_locally(data: TasksFile, tasks_path: Path, generation: int, readers: int) -> None:
    """The generation's ``summary.json``.  Never raises: the command runs
    whether or not it could be written."""
    try:
        # A campaign copied from the cluster has run dirs that exist only there; the
        # summary reads them where they are now.  A copy, so that `data`, which is
        # persisted, keeps the paths it was built with.
        here = products.rebase_run_dirs(copy.deepcopy(data), tasks_path)
        outcomes: dict[str, Found] = {}
        postprocess.read_missing(here, outcomes, readers)
        path = postprocess.write_summary(
            tasks_path, postprocess.summarize(here, outcomes, generation)
        )
        logger.info(f"wrote {path}")
    except Exception as e:  # the summary is a convenience; the command is what was asked
        logger.warning(f"could not write the summary of generation {generation}: {e!r}")


def _run_hook_process(argv: list[str], run_dir: str, child_stdout: int | None) -> int:
    """Start the hook's wrapper and wait for it; SIGTERM or SIGINT go to its
    process group, and SIGKILL follows after `KILL_GRACE` if it is still there.

    The wait is a poll, as in the feed loop, because a handler must not do the
    signalling (see `_run_locally`): this is the local runner, on a machine
    of the user's own.
    """
    received: list[int] = []

    def on_signal(signum: int, _frame: FrameType | None) -> None:
        received.append(signum)

    previous = {s: signal.signal(s, on_signal) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        proc = start_one(argv, run_dir, child_stdout, own_group=True)
        termed_at = None
        while proc.poll() is None:
            if received and termed_at is None:
                _signal_group(proc.pid, signal.SIGTERM)
                termed_at = time.monotonic()
            if termed_at is not None and time.monotonic() - termed_at > KILL_GRACE:
                _signal_group(proc.pid, signal.SIGKILL)
            time.sleep(POLL_SECONDS)
        return proc.returncode
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)


def _report(summary: RunSummary, out_file: Path | None, json_out: bool) -> None:
    if out_file:
        outcome.write(out_file, summary.to_json())
    if json_out:
        print(json.dumps(summary.to_json(), indent=2))


def _run_locally(  # noqa: PLR0912, PLR0915 -- one scheduling loop; splitting it scatters its state
    data: TasksFile,
    tasks_path: Path,
    remaining: list[Task],
    wrapper: WrapperInvocation,
    checks: NodeChecks | None = None,
    *,
    jobs: int = 1,
    nice: int | None = None,
    until: datetime | None = None,
    child_stdout: int | None = None,
) -> LocalResult:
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
    tally = _Tally()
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
                tally.not_started += len(queue)
                queue = []
                logger.warning(
                    f"stopping ({stop.reason}): terminating {len(running)} "
                    f"running task(s); {tally.not_started} not started"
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
                if nice is None:
                    t.pop("nice", None)  # a retry need not use its interrupted run's priority
                else:
                    t["nice"] = nice
                argv = task_argv(t, wrapper, checks, nice=nice)
                logger.debug(f"{t['id']}: {' '.join(argv)}")
                t["started_at"] = clock.iso(clock.now())
                running[start_one(argv, t["run_dir"], child_stdout, own_group=True)] = t
                tally.ran += 1
                started_any = True

            # --- (c) Phase 3: reap.  A task's status is decided here, from its exit
            # code, and persisted immediately (see `persist`).
            finished = [p for p in running if p.poll() is not None]
            for proc in finished:
                t = running.pop(proc)
                code = proc.returncode
                t["finished_at"] = clock.iso(clock.now())
                run_outcome = read_outcome(t["run_dir"])
                if code == HALT_EXIT and halt.halted_outcome(run_outcome):
                    # The campaign is halted: start nothing more, and let the
                    # running ones finish; they would only halt themselves.
                    assert run_outcome is not None  # noqa: S101 -- narrowing
                    halt.put_back(t, run_outcome)
                    t["last_exit_code"] = code
                    tally.halted += 1
                    if queue:
                        logger.error(f"{t['id']}: the campaign halted; starting nothing more")
                    tally.not_started += len(queue)
                    queue = []
                elif stop.reason is not None and code != 0:
                    # Cut off, not broken: back in the queue for the next run.
                    t["status"], t["interrupted"] = "pending", True
                    t["last_exit_code"] = code
                    tally.interrupted += 1
                else:
                    t["status"] = "done" if code == 0 else "failed"
                    t["exit_code"] = code
                    t.pop("interrupted", None)
                    if code == 0:
                        tally.done += 1
                    else:
                        tally.failed += 1
                if t.get("products"):
                    t["produced"] = t["status"] == "done" and produced_from(code, run_outcome)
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

    # --- Phase 6 (summary half): classify the run and report it.  A halt wins:
    # it is the one that needs the user.  A stop that cut nothing off
    # (everything had already finished) is not "interrupted".
    if tally.halted:
        ended = State.HALTED
    elif stop.reason and (tally.interrupted or tally.not_started):
        ended = State.INTERRUPTED
    else:
        ended = State.FAILED if tally.failed else State.DONE
    pending_left = sum(1 for t in data["tasks"] if t["status"] == "pending")
    if tally.failed:
        logger.warning(f"{tally.failed} of {tally.ran} task(s) exited non-zero")
    if ended is State.HALTED:
        logger.error(
            f"the campaign halted, a dependency changed; {pending_left} task(s) "
            f"pending. `scut status` says what changed"
        )
    elif ended is State.INTERRUPTED:
        logger.warning(
            f"interrupted ({stop.reason}); {pending_left} task(s) "
            f"still pending, rerun to finish them"
        )
    elif not tally.failed:
        logger.success(f"all {tally.ran} task(s) exited 0")
    return LocalResult(
        outcome=ended,
        stop_reason=stop.reason,
        ran=tally.ran,
        done=tally.done,
        failed=tally.failed,
        interrupted=tally.interrupted,
        halted=tally.halted,
        not_started=tally.not_started,
        pending_left=pending_left,
    )
