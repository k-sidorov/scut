"""The data model of a snapshot: one frozen dataclass per thing it says.

No reading and no deciding here; `scut.snapshot.views` decides a task's state
and `scut.snapshot.poller` reads what that needs.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

from scut.model import Task
from scut.tasks import variant_slug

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
    "aborted",
    "reading",
)
#: Settled for good, as far as this campaign is concerned.
FINISHED = frozenset({"done", "failed", "killed"})
#: What ``sacct`` can say about a missing task; ``unknown`` when it says nothing useful.
MISSING_KINDS = ("timeout", "oom", "node_fail", "cancelled", "unknown")

#: Arms whose completion differs by more than this are flagged (fraction, not %).
IMBALANCE = 0.10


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


@dataclass(frozen=True, slots=True)
class Arm:
    """One arm of the comparison: a program and one level of each factor.

    Built from the task's own ``program`` and ``factors``, not by taking the
    text ``program/factor=level+...`` apart again: a level may itself contain
    ``=``, ``+`` or ``/``.  ``str(arm)`` is that text, which is what a task id,
    ``status --json`` and the viewer's ``arm=`` filter use, so it stays as it was.
    """

    program: str
    #: ``(factor, level)`` in the config's order; empty for a campaign without factors.
    levels: tuple[tuple[str, str], ...] = ()

    @classmethod
    def of(cls, task: Task) -> Arm:
        factors = task.get("factors") or {}
        return cls(task["program"], tuple((k, str(v)) for k, v in factors.items()))

    def __str__(self) -> str:
        slug = variant_slug(dict(self.levels))
        return f"{self.program}/{slug}" if slug else self.program

    def describe(self) -> str:
        """``solve  seed=1 minimise=maxsat``: the program, then one ``factor=level`` each."""
        if not self.levels:
            return self.program
        return f"{self.program}  " + " ".join(f"{k}={v}" for k, v in self.levels)


@dataclass(frozen=True, slots=True)
class TaskView:
    """One task, as it is now."""

    index: int
    id: str
    arm: Arm
    input: str
    state: str
    #: Slurm's reason for a queued task, the kind of a missing one, ``exit N``, ...
    detail: str = ""
    node: str = ""
    elapsed: str = ""
    job_id: str | None = None
    #: A ``done`` task with a step Slurm ended ``OUT_OF_MEMORY`` (`scut.slurm_steps`):
    #: still done, and not a failure.
    oom: bool = False

    @property
    def input_set(self) -> str:
        """The key of the config's ``[input.*]`` table this task's input came from.

        `input` is ``<input set>/<run name>``; the set name is taken not to
        contain ``/`` (the viewer's ``set=`` filter relies on it too).
        """
        return self.input.partition("/")[0]

    @property
    def run_name(self) -> str:
        """The input's name within its set: a path, so it may contain ``/``."""
        return self.input.partition("/")[2]


@dataclass(frozen=True, slots=True)
class ArmProgress:
    arm: Arm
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

    @classmethod
    def of(cls, placed: Iterable[Placement]) -> Colocation:
        """Inputs with a single arm don't count."""
        by_input: dict[str, dict[str, str]] = {}
        for p in placed:
            if p.node:
                by_input.setdefault(p.input, {})[p.arm] = p.node
        complete = [arms for arms in by_input.values() if len(arms) > 1]
        same = sum(1 for arms in complete if len(set(arms.values())) == 1)
        return cls(same=same, complete=len(complete))


@dataclass(frozen=True, slots=True)
class Placement:
    """Where one task ran, as `colocation` needs it."""

    input: str
    #: ``str(arm)``: what the tasks of one input differ in.  A string, since `nodes`
    #: only has the text.
    arm: str
    #: ``""`` while it has not run.
    node: str


@dataclass(frozen=True, slots=True)
class Loading:
    """How far a refresh has got: `read` of the `total` ``outcome.json`` files it looks for."""

    read: int
    total: int

    @property
    def fraction(self) -> float:
        return self.read / self.total if self.total else 1.0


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
    #: How many ``done`` tasks have `TaskView.oom`.
    oom: int
    #: Whether anything has run or been submitted: before that, ``view`` is a plan.
    started: bool
    #: This campaign's local schedules (`systemd.list_schedules`), if any were read.
    schedules: list[dict[str, Any]] = field(default_factory=list)
    #: Set on a partial snapshot, while outcomes are still being read: its
    #: counts and arms are not to be trusted yet.  None once everything is read.
    loading: Loading | None = None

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
                {"arm": str(a.arm), "total": a.total, "counts": a.counts, "finished": a.finished}
                for a in self.arms
            ],
            "arm_imbalance": self.imbalanced,
            "colocation": asdict(self.colocation),
            "backlog": None
            if self.backlog is None
            else {**asdict(self.backlog), "free": self.backlog.free},
            "slurm": self.slurm,
            "oom": self.oom,
        }
