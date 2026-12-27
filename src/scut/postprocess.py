"""The postprocess hook: the summary, then one command, once the campaign has finished.

A campaign ends with a script that reads every run's files and writes one
table; on a large campaign that takes hours, which is too long for a login
node and a chore to start by hand.  ``[postprocess]`` in the config names the
command, and scut runs it where the tasks ran: as one more Slurm job, or after
the last task of a local run.  This module is what both ways share: where the
hook's files go, what its command is, and what to say about it.  Starting it is
`submit.slurm` (the job) and `submit.local` (the process).

* **Every campaign gets the summary, command or not**, unless the config says
  ``summary = false``: ``summary.json`` in the generation's directory, with
  every started task's ``outcome.json`` in one file (`Summary`).  A viewer of a
  finished campaign then reads two files where it read one per task, which on
  ``/scratch`` took minutes for 6000 tasks; a script reads it instead of
  walking the run dirs.  The job reads the outcomes anyway, to tell a finished
  campaign from a cancelled one, so keeping them costs one more file.  It is
  written before the command starts, and the command runs whether or not it
  could be: the summary is a convenience, the command is what was asked for.
  A halted or cancelled campaign gets its summary too; only the command is
  held back.

* **The hook is a job that waits for the arrays** (``--dependency=afterany``)
  and is attached by the ``scut submit`` that leaves nothing pending, so the
  queue itself starts it, and nothing of scut waits or polls.  ``afterany``,
  since a campaign whose tasks failed or timed out is still one to report on.
* **Work after the hook was attached replaces it.**  A rerun or an extension
  makes tasks pending again; the next ``scut submit`` then cancels a hook that
  has not finished (it would read an unfinished campaign) and attaches a new
  one after the new tasks.  A hook that has finished is left alone.
* **Every start is a generation**, ``postprocess/<n>/``, and the hook is given
  that directory (``${postprocess_dir}``) to write into: a rerun never
  overwrites what an earlier one made.  ``postprocess/latest`` points at the
  newest generation that succeeded, so what reads the result need not know
  which one that is.  It is repointed by the hook that succeeded, on the node,
  atomically, and never backwards.
* **It runs through the wrapper**, like a task: its own process group, SIGTERM
  forwarded with a grace period, ``stdout``, ``stderr`` and ``outcome.json`` in
  its directory.  It is not a task: it is not in ``tasks.json``'s list, so no
  count, array or ordering invariant knows of it.
* **A halted or cancelled campaign gets its summary and no command.**  A halt
  means the setup that made the results is not the one that was declared; a
  cancelled campaign is not wanted.  The wrapper refuses to start while
  ``HALTED.json`` exists, and the job refuses when a task has no outcome
  (`unsettled`), which is what a cancelled task leaves.  Either way
  ``outcome.json`` says so (``skipped`` or ``halted``) and the command never runs.
* **The summary is read one outcome per CPU at a time.**  The job asks for
  ``[postprocess] cpus`` (default 1), and reads that many at once
  (`products.default_readers`): a job runs no more threads than it was given,
  so it is parallel only when the config says the hook may be.
* **What is recorded is in ``tasks.json``**, written by ``scut submit`` or the
  local runner under the lock (``postprocess_runs``, ``postprocess_due``);
  what happened to a generation is in its own ``outcome.json``, so a status
  never asks Slurm.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from . import clock, halt, wrap
from .config import PLACEHOLDER
from .model import PostprocessRun, PostprocessTable, ResourceLimits, Task, TasksFile
from .products import READERS, Found, read_outcome, read_outcomes, settle

DIR = "postprocess"
LATEST = "latest"
SUMMARY_FILE = "summary.json"
#: The summary's format, for a reader written for a later one.
SUMMARY_FORMAT = 1
#: The job's time for the summary, on top of the command's: `SUMMARY_BASE_MINUTES`,
#: which covers the minute and a half a cancelled campaign is waited on
#: (`submit.slurm.SETTLE_TRIES`), and a minute per `SUMMARY_TASKS_PER_MINUTE`
#: tasks per CPU.  On DelftBlue's ``/scratch`` one reader read 6 outcomes a
#: second and eight read 46, about 360 a minute per reader; this allows three
#: times as long.
SUMMARY_BASE_MINUTES = 5
SUMMARY_TASKS_PER_MINUTE = 120
#: A summary-only job's memory per CPU (MB): it holds the outcomes and nothing
#: else, so the campaign's (sized for its programs) would be held for nothing.
SUMMARY_MEM_PER_CPU = 1000
#: The ``--task-id`` the wrapper is given for the hook, in a halt record it writes.
TASK_ID = "postprocess"


def hook_dir(tasks_path: Path) -> Path:
    """``<campaign>/postprocess/``."""
    return tasks_path.parent / DIR


def generation_dir(tasks_path: Path, generation: int) -> Path:
    return hook_dir(tasks_path) / str(generation)


def is_declared(data: TasksFile) -> bool:
    """Whether anything runs at the end: the summary, a command, or both."""
    return "postprocess" in data


def has_command(table: PostprocessTable) -> bool:
    return "command" in table


def is_due(data: TasksFile) -> bool:
    """Whether the hook is declared and has yet to be started for the work
    submitted so far.  A file without the flag has never started one."""
    return is_declared(data) and data.get("postprocess_due", True)


def live_arrays(data: TasksFile) -> list[str]:
    """The Slurm arrays of the tasks still ``submitted``, in order, once each.

    What a hook waits for.  Arrays of settled tasks are left out: they have
    ended, and the list stays as short as the work that is left.
    """
    arrays: dict[str, None] = {}
    for t in data["tasks"]:
        job = t.get("slurm_job_id")
        if t["status"] == "submitted" and job:
            arrays[job.partition("_")[0]] = None
    return list(arrays)


def started(data: TasksFile) -> list[Task]:
    """The tasks that have been run or submitted: those that may have an outcome."""
    return [t for t in data["tasks"] if t["status"] != "pending"]


def unsettled(data: TasksFile, outcomes: dict[str, Found]) -> int:
    """How many tasks are still ``pending`` or ``submitted`` once `outcomes` (task
    id -> what was read) are taken into account; `data` is settled in memory,
    as ``scut status`` does it, and not written."""
    settle(data, outcomes)
    return sum(1 for t in data["tasks"] if t["status"] in ("pending", "submitted"))


def read_missing(data: TasksFile, outcomes: dict[str, Found], readers: int | None = None) -> None:
    """Read every started task's outcome that `outcomes` lacks or has as None,
    into it.  Only those: a look again for late ones reads only the late ones.
    `readers` at a time; by default, one per CPU of the job this runs in
    (`products.default_readers`)."""
    todo = [t for t in started(data) if outcomes.get(t["id"]) is None]
    outcomes.update(read_outcomes(todo, readers))


def local_readers(table: PostprocessTable) -> int:
    """How many outcomes a local run's summary reads at once: as many as the
    table gives the hook CPUs, as a Slurm job would have."""
    return min(table.get("cpus", 1), READERS)


def values(tasks_path: Path, generation: int) -> dict[str, str]:
    """What the hook's placeholders stand for."""
    resolved = tasks_path.resolve()  # `latest` -> its number
    return {
        "tasks_json": str(resolved),
        "campaign_dir": str(resolved.parent),
        "postprocess_dir": str(generation_dir(resolved, generation)),
        "summary_json": str(summary_path(resolved, generation)),
    }


def command(table: PostprocessTable, tasks_path: Path, generation: int) -> list[str]:
    """The hook's argv for one generation.

    Only the hook's own placeholders are filled in: the config pass has
    already turned every ``$$`` into ``$``, and reading the tokens again for
    every other ``${...}`` would undo an escape (as in `tasks._resolve`).
    """
    known = values(tasks_path, generation)

    def one(m: re.Match[str]) -> str:
        return known.get(m.group("braced") or "", m.group())

    return [PLACEHOLDER.sub(one, token) for token in table.get("command", [])]


def wrapper_argv(
    data: TasksFile,
    tasks_path: Path,
    generation: int,
    *,
    on_this_machine: bool = False,
    nice: int | None = None,
) -> list[str]:
    """The exact argv a runner starts for one generation: the wrapper, which
    refuses to start while the campaign is halted, and the hook's command.
    Empty when there is no command: the summary is all that runs.

    The wrapper is the one recorded at build time, which lies in the venv of the
    machine that built the campaign.  A local run of a campaign copied from a
    cluster is on another machine, where that is gone: with `on_this_machine`
    it falls back to this scut's own wrapper under this interpreter (the
    wrapper is the same file, and stdlib-only).  A Slurm job keeps what was recorded.
    """
    assert is_declared(data)  # noqa: S101 -- narrowing: callers ask `is_due` first
    table = data["postprocess"]
    if not has_command(table):
        return []
    python, wrapper = data["wrapper_python"], data["wrapper_path"]
    if on_this_machine and not (os.access(python, os.X_OK) and Path(wrapper).is_file()):
        python, wrapper = sys.executable, str(Path(wrap.__file__))
    return [
        python,
        wrapper,
        "run",
        *(["--nice", str(nice)] if nice is not None else []),
        "--redir",
        "--halt-file",
        str(halt.path(tasks_path).resolve()),
        "--task-id",
        TASK_ID,
        "--",
        *command(table, tasks_path, generation),
    ]


def resources(table: PostprocessTable, limits: ResourceLimits, tasks: int) -> ResourceLimits:
    """What the hook's own job asks Slurm for: the summary's time for `tasks`
    tasks, read one per CPU at a time (`products.default_readers`), plus the
    command's; one CPU unless the table says more; and the command's memory
    per CPU, else the campaign's, or for a summary alone, a little."""
    cpus = table.get("cpus", 1)
    readers = min(cpus, READERS)
    per_minute = SUMMARY_TASKS_PER_MINUTE * readers
    minutes = SUMMARY_BASE_MINUTES + -(-tasks // per_minute) if table["summary"] else 0
    if not has_command(table):
        return ResourceLimits(
            time_limit_minutes=minutes, cpus=cpus, mem_per_cpu=SUMMARY_MEM_PER_CPU
        )
    return ResourceLimits(
        time_limit_minutes=minutes + table.get("time_limit_minutes", 0),
        cpus=cpus,
        mem_per_cpu=table.get("mem_per_cpu", limits.mem_per_cpu),
    )


def begin(data: TasksFile, tasks_path: Path) -> int:
    """Take the next generation's number and make its directory.

    The next after every generation recorded and every directory there is, so
    a hook that was queued but never recorded cannot have its directory taken
    again.  ``exist_ok=False``: a collision is loud.
    """
    taken = [r["generation"] for r in data.get("postprocess_runs", [])]
    root = hook_dir(tasks_path)
    if root.is_dir():
        taken += [int(p.name) for p in root.iterdir() if p.name.isdigit()]
    generation = max(taken, default=0) + 1
    generation_dir(tasks_path, generation).mkdir(parents=True)
    return generation


def record(
    data: TasksFile, generation: int, *, job_id: str | None, after: list[str]
) -> PostprocessRun:
    """Note in `data` that `generation` has been started; the caller persists."""
    run: PostprocessRun = {
        "generation": generation,
        "job_id": job_id,
        "at": clock.iso(clock.now()),
        "after": after,
    }
    data.setdefault("postprocess_runs", []).append(run)
    data["postprocess_due"] = False
    return run


def in_flight(data: TasksFile, tasks_path: Path) -> PostprocessRun | None:
    """The newest generation if it has not ended and is not already cancelled."""
    runs = data.get("postprocess_runs", [])
    if not runs or runs[-1].get("cancelled"):
        return None
    run = runs[-1]
    if read_outcome(generation_dir(tasks_path, run["generation"])) is not None:
        return None
    return run


def supersede(data: TasksFile, tasks_path: Path) -> PostprocessRun | None:
    """Mark the newest generation cancelled if it is in flight, and the next one
    due; -> the generation marked.  The caller persists, and ends the job if
    there is one (`submit.slurm.cancel_stale_postprocess`)."""
    run = in_flight(data, tasks_path)
    if run is not None:
        run["cancelled"] = True
        data["postprocess_due"] = True
    return run


def repoint_latest(tasks_path: Path, generation: int) -> bool:
    """Make ``postprocess/latest`` point at `generation`, unless it points at a
    newer one.  -> whether it was changed.

    A symlink made under another name and renamed over the old one: atomic on
    NFS, so a reader sees one generation or the other and never none.  Two
    generations that finish together may both read the old target, and the
    older may then win; a hook is cancelled when a newer one is attached, so
    that takes a cancel that arrives after the hook has finished.
    """
    root = hook_dir(tasks_path)
    root.mkdir(exist_ok=True)
    latest = root / LATEST
    try:
        current = int(latest.readlink().name)
    except (OSError, ValueError):
        current = 0
    if current >= generation:
        return False
    tmp = root / f".{LATEST}.{generation}.{os.getpid()}.tmp"
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(str(generation))  # relative: survives a copy of the campaign
    tmp.replace(latest)
    return True


def summary_path(tasks_path: Path, generation: int) -> Path:
    return generation_dir(tasks_path, generation) / SUMMARY_FILE


@dataclass(frozen=True, slots=True)
class SummaryEntry:
    """One task in a `Summary`."""

    #: The Slurm job (``<array>_<index>``) the outcome is from; None for a local run.
    slurm_job_id: str | None
    #: Its ``outcome.json``, verbatim; None if it had none when the summary was written.
    outcome: dict[str, Any] | None

    def to_json(self) -> dict[str, Any]:
        return {"slurm_job_id": self.slurm_job_id, "outcome": self.outcome}


@dataclass(frozen=True)
class Summary:
    """``postprocess/<n>/summary.json``: every started task's outcome in one file.

    An outcome is copied as the wrapper wrote it, so ``outcome.json`` stays
    the one definition of what an outcome says.  An entry stands for the run
    of its Slurm job only (`outcome_of`): a task run again since has a new job,
    and is read from its run dir as before.
    """

    generation: int
    #: When it was written (``clock.iso``).
    written_at: str
    #: Task id -> its entry; pending tasks have none.
    tasks: dict[str, SummaryEntry]
    #: Fields a later scut wrote, kept so a rewrite would not lose them.
    unknown: dict[str, Any] = field(default_factory=dict)

    def outcome_of(self, task: Task) -> dict[str, Any] | None:
        """`task`'s outcome if the summary has it for the job the task ran as.
        None says nothing more: an outcome may have appeared since."""
        entry = self.tasks.get(task["id"])
        if entry is None or entry.slurm_job_id != task.get("slurm_job_id"):
            return None
        return entry.outcome

    def to_json(self) -> dict[str, Any]:
        return {
            "format": SUMMARY_FORMAT,
            "generation": self.generation,
            "written_at": self.written_at,
            "tasks": {tid: e.to_json() for tid, e in self.tasks.items()},
            **self.unknown,
        }

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> Summary:
        """Lenient about entries: one that is not what this scut writes is left out."""
        known = ("format", "generation", "written_at", "tasks")
        tasks = {}
        for tid, entry in (record.get("tasks") or {}).items():
            if not isinstance(entry, dict):
                continue
            outcome = entry.get("outcome")
            job = entry.get("slurm_job_id")
            tasks[str(tid)] = SummaryEntry(
                slurm_job_id=str(job) if job is not None else None,
                outcome=outcome if isinstance(outcome, dict) else None,
            )
        return cls(
            generation=int(record["generation"]),
            written_at=str(record.get("written_at", "")),
            tasks=tasks,
            unknown={k: v for k, v in record.items() if k not in known},
        )


def read_summary(path: Path) -> Summary | None:
    """The summary at `path`, or None if there is none or it cannot be read.

    A reader of a summary is a convenience on top of ``outcome.json`` files, so
    a file that is missing, half-written by an older scut or not a summary at
    all is no error: the caller reads the run dirs as it would have without it.
    """
    try:
        record = json.loads(path.read_text())
        return Summary.from_json(record)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def newest_summary(tasks_path: Path) -> Summary | None:
    """The summary of the newest generation that has a readable one, else None.

    Not ``postprocess/latest``: that points at the newest generation whose
    *command* succeeded, and a campaign without a command, a halted one or a
    cancelled one has summaries all the same (see the module docstring).  One
    listing of ``postprocess/``, and one read.
    """
    try:
        generations = sorted(
            (int(p.name) for p in hook_dir(tasks_path).iterdir() if p.name.isdigit()),
            reverse=True,
        )
    except OSError:
        return None
    for generation in generations:
        found = read_summary(summary_path(tasks_path, generation))
        if found is not None:
            return found
    return None


def summarize(data: TasksFile, outcomes: dict[str, Found], generation: int) -> Summary:
    """The summary of `data`'s started tasks, from `outcomes` (task id -> what was read)."""
    return Summary(
        generation=generation,
        written_at=clock.iso(clock.now()),
        tasks={
            t["id"]: SummaryEntry(t.get("slurm_job_id"), outcomes.get(t["id"]))
            for t in started(data)
        },
    )


def write_summary(tasks_path: Path, summary: Summary) -> Path:
    """Publish `summary` into its generation's directory, atomically: written
    under another name and renamed, so a reader sees all of it or none."""
    path = summary_path(tasks_path, summary.generation)
    tmp = path.with_name(f".{SUMMARY_FILE}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(summary.to_json()))
    tmp.replace(path)
    return path


class Phase(StrEnum):
    """Where the hook stands, in the words of ``scut status``."""

    #: The config declares none.
    NONE = "none"
    #: Declared, and not started: the campaign has work left, or has not been submitted.
    WAITING = "waiting for the campaign to finish"
    #: Started, and no outcome yet: queued or running.
    IN_FLIGHT = "in flight"
    LANDED = "landed"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class HookStatus:
    """What `status` found: a phase, and for a started hook, which generation."""

    phase: Phase
    generation: int | None = None
    #: What went wrong, for ``failed``, or why it did not run, for ``skipped``.
    why: str | None = None
    #: What runs: ``postprocess`` for a command, ``summary`` for the summary alone.
    what: str = "postprocess"

    def line(self) -> str:
        """One fragment for ``scut status``'s header."""
        if self.generation is None:
            return f"{self.what}: {self.phase}"
        why = f" ({self.why})" if self.why else ""
        return f"{self.what}: generation {self.generation} {self.phase}{why}"

    def to_json(self) -> dict[str, object]:
        return {"phase": str(self.phase), "generation": self.generation, "why": self.why}


def status(data: TasksFile, tasks_path: Path) -> HookStatus:
    """The hook's state, from ``tasks.json`` and the newest generation's
    ``outcome.json``; it never asks Slurm, so a hook someone cancelled by hand
    reads as in flight."""
    if not is_declared(data):
        return HookStatus(Phase.NONE)
    what = "postprocess" if has_command(data["postprocess"]) else "summary"
    runs = data.get("postprocess_runs", [])
    if is_due(data) or not runs or runs[-1].get("cancelled"):
        return HookStatus(Phase.WAITING, what=what)
    generation = runs[-1]["generation"]
    outcome = read_outcome(generation_dir(tasks_path, generation))
    if outcome is None:
        return HookStatus(Phase.IN_FLIGHT, generation, what=what)
    return replace(_ended(generation, outcome), what=what)


def _ended(generation: int, outcome: dict[str, Any]) -> HookStatus:
    """A generation's ``outcome.json``, as a status."""
    if outcome.get("skipped"):
        return HookStatus(Phase.SKIPPED, generation, str(outcome["skipped"]))
    if halt.halted_outcome(outcome):
        return HookStatus(Phase.SKIPPED, generation, "the campaign is halted")
    signal = outcome.get("signal")
    if signal is not None:
        return HookStatus(Phase.FAILED, generation, f"killed by signal {signal}")
    if outcome.get("exit_code") == 0:
        return HookStatus(Phase.LANDED, generation)
    return HookStatus(Phase.FAILED, generation, f"exit code {outcome.get('exit_code')}")
