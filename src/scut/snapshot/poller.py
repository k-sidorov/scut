"""`Poller`: reads a campaign over and over, as cheaply as it can.

The bounds on the load it puts on a cluster are in `scut.snapshot`'s docstring.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from scut import clock, postprocess, slurm_steps
from scut.halt import halted_outcome
from scut.model import TasksFile
from scut.products import READERS
from scut.tui import MIN_INTERVAL

from . import views
from .model import (
    AcctRow,
    Arm,
    ArmProgress,
    Backlog,
    Colocation,
    Loading,
    Placement,
    QueueRow,
    Snapshot,
)
from .outcomes import OutcomeCache, OutcomeReader

SQUEUE_FORMAT = "%i|%T|%r|%N|%M"
SACCT_FIELDS = ("JobID", "State", "NodeList", "Elapsed", "ExitCode")


def parse_squeue(text: str) -> dict[str, QueueRow]:
    """Job id (``662100_17``) -> its row, from ``squeue --format`` `SQUEUE_FORMAT`."""
    out = {}
    for line in text.splitlines():
        parts = line.strip().split("|")
        if len(parts) < 5:
            continue
        job_id, state, reason, node, elapsed = parts[:5]
        # Only a waiting job's reason means anything; a running one says "None".
        out[job_id] = QueueRow(state, "" if reason == "None" else reason, node, elapsed)
    return out


def parse_sacct(text: str) -> dict[str, AcctRow]:
    """Job id -> its row, from ``sacct --parsable2`` with `SACCT_FIELDS`.

    As in `scut.nodes.parse_sacct`, step rows (``<id>.batch``) are dropped:
    they would overwrite the job's own State with the step's.
    """
    out = {}
    for line in text.splitlines():
        parts = line.split("|")
        if len(parts) < len(SACCT_FIELDS) or "." in parts[0]:
            continue
        out[parts[0]] = AcctRow(state=parts[1], node=parts[2], elapsed=parts[3], exit_code=parts[4])
    return out


class Runner(Protocol):
    """Runs a Slurm command; tests pass a fake."""

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        """Run `argv` (``squeue``, ``sacct`` or ``sacctmgr`` and its arguments) and
        return the finished process; raise `FileNotFoundError` if there is no such
        command on this machine."""
        ...


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, check=False)


def read_running(tasks_path: Path) -> dict[str, str]:
    """A local run's tasks in flight, from its ``running.json``, if that run is alive.

    A run on another machine (a shared home directory) cannot be checked, and
    is believed; one on this machine whose pid is gone was killed, and is not.
    """
    from scut.submit.local import running_path

    try:
        rec = json.loads(running_path(tasks_path).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    if rec.get("host") == socket.gethostname():
        try:
            os.kill(int(rec["pid"]), 0)
        except ProcessLookupError:
            return {}
        except (PermissionError, KeyError, ValueError):
            pass
    return dict(rec.get("running") or {})


class Poller:
    """Reads a campaign over and over, as cheaply as it can; see the package docstring.

    Not thread-safe: one thread calls `refresh`.  `slurm` says whether to ask
    Slurm at all; `runner` runs ``squeue``/``sacct``/``sacctmgr`` (tests fake it);
    `readers` is how many ``outcome.json`` files are read at once (`OutcomeReader`).
    """

    def __init__(
        self,
        tasks_path: Path,
        *,
        slurm: bool,
        runner: Runner = _run,
        schedules: bool = False,
        min_interval: float = MIN_INTERVAL,
        monotonic: Callable[[], float] = time.monotonic,
        readers: int = READERS,
    ) -> None:
        self.tasks_path = tasks_path
        self.slurm = slurm
        self.runner = runner
        self.schedules = schedules
        self.min_interval = min_interval
        self.monotonic = monotonic
        self.readers = readers
        self._data: TasksFile | None = None
        self._stamp: tuple[int, int] | None = None
        self._outcomes = OutcomeCache()
        self._seeded = False
        #: How many outcomes the campaign's summary supplied (see `_seed_from_summary`).
        self.summarised = 0
        self._acct: dict[str, AcctRow] = {}
        #: Jobs with a step Slurm ended OUT_OF_MEMORY (`scut.slurm_steps`): from the
        #: hook's record, or from our own ``sacct`` for jobs it does not cover.
        self._oom_jobs: set[str] = set()
        #: Arrays the hook's record answers for, so that their jobs are not asked again.
        self._steps_covered: set[str] = set()
        #: Jobs already asked about this session, whatever the answer: a job whose
        #: steps ``sacct`` has no rows for yet is not asked every refresh.
        self._steps_asked: set[str] = set()
        self._steps_record_read = False
        self._queue: dict[str, QueueRow] | None = None
        self._queue_at: float | None = None
        self._slurm_state = "off"
        self._quota: int | None = None
        self._quota_read = False
        #: How many times each Slurm command ran; tests and the footer read it.
        self.calls: Counter[str] = Counter()

    def data(self) -> TasksFile:
        """``tasks.json``, re-read only when it changed (writes are atomic replaces)."""
        st = self.tasks_path.stat()
        stamp = (st.st_mtime_ns, st.st_size)
        data = self._data
        if data is None or stamp != self._stamp:
            data = self._data = json.loads(self.tasks_path.read_text())
            self._stamp = stamp
        return data

    def _squeue(self) -> dict[str, QueueRow] | None:
        now = self.monotonic()
        if self._queue_at is not None and now - self._queue_at < self.min_interval:
            return self._queue  # too soon: the last answer stands
        self._queue_at = now
        argv = ["squeue", "--me", "-r", "--noheader", f"--format={SQUEUE_FORMAT}"]
        self.calls["squeue"] += 1
        try:
            r = self.runner(argv)
        except FileNotFoundError:
            self._slurm_state, self._queue = "unavailable: no squeue on PATH", None
            return None
        if r.returncode != 0:
            self._slurm_state = f"unavailable: squeue failed: {r.stderr.strip()[:200]}"
            self._queue = None
            return None
        self._slurm_state, self._queue = "ok", parse_squeue(r.stdout)
        return self._queue

    def _sacct(self, job_ids: list[str]) -> None:
        """Ask about `job_ids` (none cached yet) in one call; keep the terminal rows."""
        if not job_ids:
            return
        argv = [
            "sacct",
            "-j",
            ",".join(sorted(job_ids)),
            f"--format={','.join(SACCT_FIELDS)}",
            "--parsable2",
            "--noheader",
        ]
        self.calls["sacct"] += 1
        try:
            r = self.runner(argv)
        except FileNotFoundError:
            return
        if r.returncode != 0:
            return
        for jid, row in parse_sacct(r.stdout).items():
            if row.state not in ("PENDING", "RUNNING", "REQUEUED", "SUSPENDED"):
                self._acct[jid] = row

    def _read_steps_record(self) -> None:
        """Once per session, take what the newest hook generation found of OOM'd
        steps (`slurm_steps.read_newest`).  A record whose ``sacct`` failed says
        nothing, so its arrays are asked about here."""
        if self._steps_record_read:
            return
        self._steps_record_read = True
        record = slurm_steps.read_newest(self.tasks_path)
        if record is not None and record.ok:
            self._steps_covered = set(record.arrays)
            self._oom_jobs |= {t.slurm_job_id for t in record.oom}

    def _ask_steps(self, data: TasksFile, outcomes: dict[str, Any]) -> None:
        """Ask ``sacct`` about the steps of finished tasks that no record covers.

        Only jobs that have left the queue, only once each per session, and in
        as few calls as `slurm_steps.query` can make of them: a campaign the
        hook has already looked at costs none.  A task that is done and whose
        job is still in ``squeue`` (its step is still ending) is asked about on
        a later refresh, when it is not.
        """
        assert self._queue is not None  # noqa: S101 -- narrowing: the caller checked
        todo = [
            jid
            for jid in _done_jobs(data, outcomes)
            if jid not in self._steps_asked
            and jid not in self._queue
            and slurm_steps.array_of(jid) not in self._steps_covered
        ]
        if not todo:
            return
        self._steps_asked.update(todo)

        def counted(argv: list[str]) -> subprocess.CompletedProcess[str]:
            self.calls["sacct"] += 1
            return self.runner(argv)

        answer = slurm_steps.query(counted, todo)
        for jid, steps in answer.states.items():
            if any(slurm_steps.is_oom(state) for state in steps.values()):
                self._oom_jobs.add(jid)

    def _read_quota(self) -> int | None:
        """``MaxSubmitPU``, once per session: it changes when the admins say so."""
        if not self._quota_read:
            self._quota_read = True
            self.calls["sacctmgr"] += 1
            try:
                r = self.runner(
                    ["sacctmgr", "show", "qos", "format=MaxSubmitPU", "--parsable2", "--noheader"]
                )
            except FileNotFoundError:
                return None
            for token in r.stdout.split():
                if token.isdigit():
                    self._quota = int(token)
                    break
        return self._quota

    def _seed_from_summary(self, data: TasksFile) -> None:
        """Once per session, take what the newest ``postprocess/<n>/summary.json``
        holds of the tasks' outcomes (`OutcomeCache.seed`).

        A campaign that has finished then costs two reads (the directory and
        the file) instead of one per task, which on a busy ``/scratch`` was
        minutes.  Once only: afterwards the cache has what is settled, and a
        running campaign has no summary yet.  A campaign with no summary (one
        from before it existed, or ``summary = false``) is read as always.
        """
        if self._seeded:
            return
        self._seeded = True
        summary = postprocess.newest_summary(self.tasks_path)
        if summary is not None:
            self.summarised = self._outcomes.seed(data["tasks"], summary)

    def refresh(self, progress: Callable[[Snapshot], None] | None = None) -> Snapshot:
        """The campaign now.  With `progress`, partial snapshots (`Snapshot.loading`
        set) go to it while the outcomes are read; see `OutcomeReader`.

        ``squeue`` is asked before the outcomes are read, not after: a task that
        ends in between is then running in one and done in the other, and the
        outcome wins, where the other order made it ``missing`` for a refresh.
        """
        data = self.data()
        if self.slurm and self._squeue() is not None:
            self._read_quota()
        local_running = read_running(self.tasks_path)
        schedules = _schedules(self.tasks_path) if self.schedules else []
        now = clock.now()

        self._seed_from_summary(data)
        self._read_steps_record()
        reader = OutcomeReader(data["tasks"], self._outcomes, self.monotonic, self.readers)
        for loading in reader:
            if progress is not None:
                progress(
                    self._snapshot(
                        data,
                        reader,
                        loading,
                        local_running=local_running,
                        schedules=schedules,
                        now=now,
                    )
                )
        if self._queue is not None:
            # Missing now, and not asked about before.
            self._sacct(
                [
                    str(t["slurm_job_id"])
                    for t in data["tasks"]
                    if t["status"] == "submitted"
                    and t.get("slurm_job_id")
                    and t["id"] not in reader.outcomes
                    and str(t["slurm_job_id"]) not in self._queue
                    and str(t["slurm_job_id"]) not in self._acct
                ]
            )
            self._ask_steps(data, reader.outcomes)
        return self._snapshot(
            data, reader, None, local_running=local_running, schedules=schedules, now=now
        )

    def _snapshot(
        self,
        data: TasksFile,
        reader: OutcomeReader,
        loading: Loading | None,
        *,
        local_running: dict[str, str],
        schedules: list[dict[str, Any]],
        now: datetime,
    ) -> Snapshot:
        """The campaign as `reader` has read it so far, with what `refresh` observed.

        `loading` is set for a partial snapshot, which has the tasks whose file
        is not read yet as ``reading``.
        """
        outcomes = reader.outcomes
        task_views = [
            views.task_view(
                i,
                t,
                outcome=outcomes.get(t["id"]),
                queue=self._queue,
                acct=self._acct,
                local_running=local_running,
                now=now,
                read=t["id"] not in reader.unread,
                oom_jobs=self._oom_jobs,
            )
            for i, t in enumerate(data["tasks"])
        ]
        effective = Counter(v.state for v in task_views)
        missing = Counter(v.detail.split(" ")[0] for v in task_views if v.state == "missing")
        per_arm: dict[Arm, Counter[str]] = {}
        for v in task_views:
            per_arm.setdefault(v.arm, Counter())[v.state] += 1
        arms = [ArmProgress(arm, sum(c.values()), dict(c)) for arm, c in per_arm.items()]
        produced = None
        if any(t.get("products") for t in data["tasks"]):
            produced = sum(
                1
                for t in data["tasks"]
                if t.get("produced") is True
                or (t["status"] == "submitted" and outcomes.get(t["id"], {}).get("produced"))
            )
        backlog = None
        if self._queue is not None:
            not_submitted = effective["pending"] + effective["interrupted"]
            backlog = Backlog(not_submitted, self._quota, in_use=len(self._queue))
        return Snapshot(
            tasks_path=str(self.tasks_path),
            taken_at=clock.iso(now),
            tasks=task_views,
            # ``tasks.json``'s own statuses, as ``status`` has always counted them.
            recorded=dict(Counter(t["status"] for t in data["tasks"])),
            effective=dict(effective),
            missing=dict(missing),
            arms=arms,
            inputs=len({v.input for v in task_views}),
            colocation=Colocation.of(Placement(v.input, str(v.arm), v.node) for v in task_views),
            backlog=backlog,
            slurm=self._slurm_state,
            produced=produced,
            oom=sum(1 for v in task_views if v.oom),
            started=any(v.state != "pending" for v in task_views),
            schedules=schedules,
            loading=loading,
        )


def _done_jobs(data: TasksFile, outcomes: dict[str, Any]) -> list[str]:
    """The Slurm jobs of the tasks that exited 0: ``done`` in ``tasks.json``, or
    submitted with an outcome that says so (as `views._settled` decides it)."""
    jobs = []
    for t in data["tasks"]:
        jid = t.get("slurm_job_id")
        if not jid:
            continue
        out = outcomes.get(t["id"])
        if t["status"] == "done" or (
            t["status"] == "submitted"
            and out is not None
            and not halted_outcome(out)
            and out.get("exit_code") == 0
            and out.get("signal") is None
        ):
            jobs.append(str(jid))
    return jobs


def _schedules(tasks_path: Path) -> list[dict[str, Any]]:
    """This campaign's local schedules; none where there is no systemd to ask."""
    from scut import systemd

    try:
        return systemd.list_schedules(tasks_path)
    except (OSError, subprocess.SubprocessError):
        return []
