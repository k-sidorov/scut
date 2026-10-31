"""One campaign, as it stands right now: what ``status``, ``view`` and ``--watch`` show.

``tasks.json`` records what scut *did* (``pending``, ``submitted``, ...); this
module works out what is *happening*, for display only, and never writes it
back.  Two halves, kept apart so the logic is testable without Slurm:

* `compute` is a pure function: ``tasks.json`` plus whatever was read about
  the runs (their ``outcome.json``, ``squeue``, ``sacct``, a local run's
  ``running.json``) -> a `Snapshot`.
* `Poller` does the reading, and is where the load on a cluster is bounded:

  - **One ``squeue`` per refresh, and never more often than `MIN_INTERVAL`**,
    however often `Poller.refresh` is called: admins watch for tight
    ``squeue`` loops.  ``squeue -r`` lists every array element on its own
    row, so the same call also gives the quota in use (one row per job is
    exactly what ``slurm.current_submitted_count`` adds up from the compressed
    rows).
  - **``sacct`` only for tasks that have newly gone missing**, in one batched
    call, and a terminal row is kept for the session.
  - **``outcome.json`` only for tasks not yet settled**; once found it is kept
    (keyed by the Slurm job id too, so a resubmission is read afresh).  On
    Lustre/GPFS every check is a request to the metadata server, which is
    also why the viewer refreshes in a background thread.

Effective states, per task:

==============  ==============================================================
``pending``     not started; ``interrupted`` if a local run cut it off
``running``     in ``squeue`` as running, or in flight in a local run
``queued``      in ``squeue`` as pending; `TaskView.detail` says why (Slurm's reason)
``done``        exited 0 (from ``tasks.json``, or its ``outcome.json``)
``failed``      exited nonzero
``killed``      ended by a signal (``killed_by``)
``missing``     submitted, not in ``squeue``, no ``outcome.json``: the wrapper
                was SIGKILLed (wall time, memory, node failure, ``scancel``).
                ``sacct`` says which: `MISSING_KINDS`.
``submitted``   submitted, no outcome yet, and Slurm was not asked
==============  ==============================================================
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from scut import clock
from scut.model import Task, TasksFile
from scut.tasks import variant_slug
from scut.tui import MIN_INTERVAL

STATES = (
    "pending",
    "interrupted",
    "submitted",
    "queued",
    "running",
    "done",
    "failed",
    "killed",
    "missing",
)
#: Settled for good, as far as this campaign is concerned.
FINISHED = frozenset({"done", "failed", "killed"})
#: What ``sacct`` can say about a missing task; ``unknown`` when it says nothing useful.
MISSING_KINDS = ("timeout", "oom", "node_fail", "cancelled", "unknown")

#: Arms whose completion differs by more than this are flagged (fraction, not %).
IMBALANCE = 0.10

SQUEUE_FORMAT = "%i|%T|%r|%N|%M"
SACCT_FIELDS = ("JobID", "State", "NodeList", "Elapsed", "ExitCode")
#: squeue states (``%T``) that mean "has a node".  Anything else is waiting.
_ON_NODE = frozenset({"RUNNING", "COMPLETING", "CONFIGURING", "SUSPENDED", "STOPPED", "SIGNALING"})


@dataclass(frozen=True, slots=True)
class QueueRow:
    """One ``squeue -r`` row: an array element, or a plain job."""

    state: str
    reason: str
    node: str
    elapsed: str


@dataclass(frozen=True, slots=True)
class AcctRow:
    """One ``sacct`` row for a whole job (its steps are dropped)."""

    state: str
    node: str
    elapsed: str
    exit_code: str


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


def missing_kind(row: AcctRow | None) -> str:
    """Why a task went missing, from its ``sacct`` State (``CANCELLED by 1234`` too)."""
    if row is None:
        return "unknown"
    state = row.state.split()[0] if row.state else ""
    return {
        "TIMEOUT": "timeout",
        "DEADLINE": "timeout",
        "OUT_OF_MEMORY": "oom",
        "NODE_FAIL": "node_fail",
        "BOOT_FAIL": "node_fail",
        "CANCELLED": "cancelled",
        "PREEMPTED": "cancelled",
    }.get(state, "unknown")


def arm_of(task: Task) -> str:
    """``program`` or ``program/factor=level+...``: one arm of the comparison."""
    slug = variant_slug(task.get("factors") or {})
    return f"{task['program']}/{slug}" if slug else task["program"]


def input_of(task: Task) -> str:
    """``<input set>/<run name>``: what an input's arms have in common.

    The task id is ``<arm>/<input set>/<run name>`` (see `tasks.build_tasks`);
    this is the id with the arm cut off the front.
    """
    prefix = arm_of(task) + "/"
    return task["id"][len(prefix) :] if task["id"].startswith(prefix) else task["id"]


def short_host(name: str) -> str:
    """``gpu-07.cluster.example`` -> ``gpu-07``: Slurm's NodeList uses the short name."""
    return name.split(".", 1)[0]


@dataclass(frozen=True, slots=True)
class TaskView:
    """One task, as it is now."""

    index: int
    id: str
    arm: str
    input: str
    state: str
    #: Slurm's reason for a queued task, the kind of a missing one, ``exit N``, ...
    detail: str = ""
    node: str = ""
    elapsed: str = ""
    job_id: str | None = None


@dataclass(frozen=True, slots=True)
class ArmProgress:
    arm: str
    total: int
    counts: dict[str, int]

    @property
    def finished(self) -> int:
        return sum(self.counts.get(s, 0) for s in FINISHED)

    @property
    def fraction(self) -> float:
        return self.finished / self.total if self.total else 0.0


@dataclass(frozen=True, slots=True)
class Backlog:
    """What ``scut submit`` could do now.  `quota` is None if it could not be read."""

    not_submitted: int
    quota: int | None
    in_use: int

    @property
    def free(self) -> int | None:
        return None if self.quota is None else max(0, self.quota - self.in_use)


@dataclass(frozen=True, slots=True)
class Colocation:
    """Of the inputs whose arms all have a node, how many ran them all on one."""

    same: int
    complete: int


@dataclass(frozen=True, slots=True)
class Placement:
    """Where one task ran, as `colocation` needs it."""

    input: str
    #: ``program/variant``: what the tasks of one input differ in.
    arm: str
    #: ``""`` while it has not run.
    node: str


def colocation(placed: Iterable[Placement]) -> Colocation:
    """Inputs with a single arm don't count."""
    by_input: dict[str, dict[str, str]] = {}
    for p in placed:
        if p.node:
            by_input.setdefault(p.input, {})[p.arm] = p.node
    complete = [arms for arms in by_input.values() if len(arms) > 1]
    same = sum(1 for arms in complete if len(set(arms.values())) == 1)
    return Colocation(same=same, complete=len(complete))


@dataclass(frozen=True, slots=True)
class Snapshot:
    tasks_path: str
    taken_at: str
    tasks: list[TaskView]
    #: ``tasks.json``'s own statuses, as ``status`` has always counted them.
    recorded: dict[str, int]
    effective: dict[str, int]
    missing: dict[str, int]
    arms: list[ArmProgress]
    inputs: int
    colocation: Colocation
    #: None when Slurm was not asked (not a Slurm machine, or turned off).
    backlog: Backlog | None
    #: ``ok``, ``off`` (not asked), or why it is unavailable.
    slurm: str
    produced: int | None
    #: Whether anything has run or been submitted: before that, ``view`` is a plan.
    started: bool
    #: This campaign's local schedules (`systemd.list_schedules`), if any were read.
    schedules: list[dict[str, Any]] = field(default_factory=list)

    @property
    def imbalanced(self) -> bool:
        """Arms whose completion differs by more than `IMBALANCE`."""
        fractions = [a.fraction for a in self.arms]
        return len(fractions) > 1 and max(fractions) - min(fractions) > IMBALANCE

    def to_json(self) -> dict[str, Any]:
        """The additions to ``status --json``; see ``agent_help.md``."""
        return {
            "effective": self.effective,
            "missing": self.missing,
            "arms": [
                {"arm": a.arm, "total": a.total, "counts": a.counts, "finished": a.finished}
                for a in self.arms
            ],
            "arm_imbalance": self.imbalanced,
            "colocation": asdict(self.colocation),
            "backlog": None
            if self.backlog is None
            else {**asdict(self.backlog), "free": self.backlog.free},
            "slurm": self.slurm,
        }


def _elapsed_since(started: str | None, now: datetime) -> str:
    if not started:
        return ""
    try:
        seconds = int((now - datetime.fromisoformat(started)).total_seconds())
    except ValueError:
        return ""
    return format_seconds(seconds)


def format_seconds(seconds: float) -> str:
    """``H:MM:SS`` (``D-HH:MM:SS`` past a day), as Slurm writes elapsed times."""
    s = max(0, int(seconds))
    days, s = divmod(s, 86400)
    text = f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"
    return f"{days}-{text}" if days else text


def _settled(task: Task, out: Mapping[str, Any] | None) -> TaskView | None:
    """A finished task's view, from its record or its outcome; None if it isn't."""
    if task["status"] in ("done", "failed"):
        code, signal = task.get("exit_code"), task.get("killed_by")
    elif task["status"] == "submitted" and out is not None:
        # As `products.reconcile` decides it.
        code, signal = out.get("exit_code"), out.get("signal")
    else:
        return None
    if signal is not None:
        state, detail = "killed", f"signal {signal}"
    elif code == 0:
        state, detail = "done", ""
    else:
        state, detail = "failed", f"exit {code}"
    node, elapsed = "", ""
    if out is not None:
        node = short_host(str(out.get("host") or ""))
        # The program's own time: the wrapper's checks before and after it are
        # scut's, not the run's (see ``wrap.write_outcome``).
        if out.get("program_started_at_ns") and out.get("program_exited_at_ns"):
            elapsed = format_seconds(
                (out["program_exited_at_ns"] - out["program_started_at_ns"]) / 1e9
            )
    return TaskView(
        index=-1,
        id=task["id"],
        arm=arm_of(task),
        input=input_of(task),
        state=state,
        detail=detail,
        node=node,
        elapsed=elapsed,
        job_id=task.get("slurm_job_id"),
    )


def task_view(  # noqa: PLR0911 -- one return per row of the docstring's table
    i: int,
    task: Task,
    *,
    outcome: Mapping[str, Any] | None,
    queue: dict[str, QueueRow] | None,
    acct: dict[str, AcctRow],
    local_running: dict[str, str],
    now: datetime,
) -> TaskView:
    """One task's effective state; see the table in the module docstring."""
    base = TaskView(
        index=i,
        id=task["id"],
        arm=arm_of(task),
        input=input_of(task),
        state="pending",
        job_id=task.get("slurm_job_id"),
    )
    settled = _settled(task, outcome)
    if settled is not None:
        return TaskView(**{**asdict(settled), "index": i})
    if task["status"] == "pending":
        if task["id"] in local_running:
            return _replace(
                base,
                state="running",
                node=short_host(socket.gethostname()),
                elapsed=_elapsed_since(local_running[task["id"]], now),
                detail="local",
            )
        if task.get("interrupted"):
            return _replace(base, state="interrupted", detail=f"exit {task.get('last_exit_code')}")
        return base
    # submitted, no outcome yet
    jid = str(task.get("slurm_job_id") or "")
    if queue is None:  # Slurm not asked: say what is known, no more
        return _replace(base, state="submitted" if jid else "pending")
    row = queue.get(jid)
    if row is not None:
        if row.state in _ON_NODE:
            return _replace(base, state="running", node=row.node, elapsed=row.elapsed)
        return _replace(base, state="queued", detail=row.reason or row.state.lower())
    a = acct.get(jid)
    kind = missing_kind(a)
    return _replace(
        base,
        state="missing",
        detail=kind if a is None or kind != "unknown" else f"unknown ({a.state})",
        node=a.node if a else "",
        elapsed=a.elapsed if a else "",
    )


def _replace(view: TaskView, **changes: Any) -> TaskView:
    return TaskView(**{**asdict(view), **changes})


def compute(
    data: TasksFile,
    *,
    tasks_path: Path | str,
    outcomes: Mapping[str, Mapping[str, Any] | None],
    queue: dict[str, QueueRow] | None,
    acct: dict[str, AcctRow] | None = None,
    local_running: dict[str, str] | None = None,
    quota: int | None = None,
    slurm: str = "off",
    now: datetime | None = None,
    schedules: list[dict[str, Any]] | None = None,
) -> Snapshot:
    """The campaign now.  Pure: everything it needs is passed in.

    `outcomes` maps a task id to its ``outcome.json`` (None: none yet); `queue`
    is every ``squeue -r`` row of ours (None: Slurm was not asked), `acct` the
    ``sacct`` rows known for missing tasks, `local_running` a local run's tasks
    in flight (id -> start).
    """
    now = now or clock.now()
    views = [
        task_view(
            i,
            t,
            outcome=outcomes.get(t["id"]),
            queue=queue,
            acct=acct or {},
            local_running=local_running or {},
            now=now,
        )
        for i, t in enumerate(data["tasks"])
    ]
    effective = Counter(v.state for v in views)
    missing = Counter(v.detail.split(" ")[0] for v in views if v.state == "missing")
    per_arm: dict[str, Counter[str]] = {}
    for v in views:
        per_arm.setdefault(v.arm, Counter())[v.state] += 1
    arms = [ArmProgress(arm, sum(c.values()), dict(c)) for arm, c in per_arm.items()]
    recorded: Counter[str] = Counter(t["status"] for t in data["tasks"])
    declares = any(t.get("products") for t in data["tasks"])
    produced = None
    if declares:
        produced = sum(
            1
            for t in data["tasks"]
            if t.get("produced") is True
            or (t["status"] == "submitted" and (outcomes.get(t["id"]) or {}).get("produced"))
        )
    backlog = None
    if queue is not None:
        not_submitted = effective["pending"] + effective["interrupted"]
        backlog = Backlog(not_submitted=not_submitted, quota=quota, in_use=len(queue))
    started = any(v.state != "pending" for v in views)
    return Snapshot(
        tasks_path=str(tasks_path),
        taken_at=clock.iso(now),
        tasks=views,
        recorded=dict(recorded),
        effective=dict(effective),
        missing=dict(missing),
        arms=arms,
        inputs=len({v.input for v in views}),
        colocation=colocation(Placement(v.input, v.arm, v.node) for v in views),
        backlog=backlog,
        slurm=slurm,
        produced=produced,
        started=started,
        schedules=schedules or [],
    )


Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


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
    """Reads a campaign over and over, as cheaply as it can; see the module docstring.

    Not thread-safe: one thread calls `refresh`.  `slurm` says whether to ask
    Slurm at all; `runner` runs ``squeue``/``sacct``/``sacctmgr`` (tests fake it).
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
    ) -> None:
        self.tasks_path = tasks_path
        self.slurm = slurm
        self.runner = runner
        self.schedules = schedules
        self.min_interval = min_interval
        self.monotonic = monotonic
        self._data: TasksFile | None = None
        self._stamp: tuple[int, int] | None = None
        #: (task id, job id) -> its outcome; only found ones are kept.
        self._outcomes: dict[tuple[str, str | None], dict[str, Any] | None] = {}
        self._acct: dict[str, AcctRow] = {}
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

    def _outcomes_for(self, data: TasksFile) -> dict[str, dict[str, Any] | None]:
        """Each started task's ``outcome.json``, read as rarely as possible.

        A ``submitted`` task's is looked for on every refresh until it appears.
        A settled task's is read once per session, found or not: it only adds
        the node and the run time, but that is what the co-location count needs
        without asking ``sacct`` about every finished task.
        """
        from scut.products import read_outcome

        out: dict[str, dict[str, Any] | None] = {}
        for t in data["tasks"]:
            if t["status"] == "pending":
                continue
            key = (t["id"], t.get("slurm_job_id"))
            if key not in self._outcomes:
                found = read_outcome(t["run_dir"])
                if found is None and t["status"] == "submitted":
                    out[t["id"]] = None
                    continue
                self._outcomes[key] = found
            out[t["id"]] = self._outcomes[key]
        return out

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

    def refresh(self) -> Snapshot:
        data = self.data()
        outcomes = self._outcomes_for(data)
        queue = quota = None
        if self.slurm:
            queue = self._squeue()
            if queue is not None:
                quota = self._read_quota()
                # Missing now, and not asked about before.
                newly = [
                    str(t["slurm_job_id"])
                    for t in data["tasks"]
                    if t["status"] == "submitted"
                    and t.get("slurm_job_id")
                    and outcomes.get(t["id"]) is None
                    and str(t["slurm_job_id"]) not in queue
                    and str(t["slurm_job_id"]) not in self._acct
                ]
                self._sacct(newly)
        schedules: list[dict[str, Any]] = []
        if self.schedules:
            schedules = _schedules(self.tasks_path)
        return compute(
            data,
            tasks_path=self.tasks_path,
            outcomes=outcomes,
            queue=queue,
            acct=self._acct,
            local_running=read_running(self.tasks_path),
            quota=quota,
            slurm=self._slurm_state if self.slurm else "off",
            schedules=schedules,
        )


def _schedules(tasks_path: Path) -> list[dict[str, Any]]:
    """This campaign's local schedules; none where there is no systemd to ask."""
    from scut import systemd

    try:
        return systemd.list_schedules(tasks_path)
    except (OSError, subprocess.SubprocessError):
        return []
