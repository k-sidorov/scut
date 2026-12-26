"""Tasks that exited 0 although Slurm ended a step of their job badly (#100).

The OOM killer can kill a child of the program and leave the program alive: it
exits 0, writes its product, and scut settles it as ``done``.  Slurm still says
``OUT_OF_MEMORY`` for the job's step, and ``slurmstepd`` writes ``Detected N
oom_kill events`` to the task's log.  Both appear when the step *ends*, which is
after the wrapper wrote its ``outcome.json``, so the wrapper cannot record
them.  They are read afterwards:

* by the postprocess hook (`scut.submit.slurm.run_postprocess`), which runs
  ``afterany`` the arrays, so when Slurm's accounting of them is final.  It
  writes `FILE` into its generation's directory and puts what it found in its
  alert (`scut.alerts.PostprocessEnded`);
* by ``scut status``, for a campaign with no such file yet (still running, or
  from before this existed): `scut.snapshot.poller`.

A task found here stays ``done`` and keeps its products: whether its result is
still usable is the user's call, which is why this only reports.

What Slurm's documentation says, and what it does not
(<https://slurm.schedmd.com/sacct.html>, version 26.11, read 2026-12-21):

* ``OUT_OF_MEMORY`` is one of the job states ``sacct`` recognises: "Job
  experienced out of memory error."
* ``-X`` shows "only … the job allocation itself, not taking steps into
  consideration", so it is not used here: the steps are what is asked about.
* A step is a ``<jobid>.<step>`` row, and ``batch`` is a step id.
* It does not say that a *step's* State is ``OUT_OF_MEMORY`` after the OOM
  killer took a child.  That is from the issue (Monash M3, scut 0.8.0rc1: the
  ``.0`` step was ``OUT_OF_ME+`` with ExitCode ``0:125``, and ``.batch`` and the
  job ``FAILED`` ``1:0``).  `rehearsals/oom-child` measures it on a cluster:
  the same three states on DelftBlue, 2026-12-26, Slurm 26.05.2, with
  ``TaskPluginParam`` unset (so no ``OOMKillStep``).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeAlias

from loguru import logger

from scut import postprocess
from scut.model import Task, TasksFile

#: The record of one hook generation, in its directory (``postprocess/<n>/``).
FILE = "slurm_steps.json"
FORMAT = 1
OOM_STATE = "OUT_OF_MEMORY"
#: How often, and how long apart, the hook asks again when ``sacct`` fails.
ATTEMPTS = 3
PAUSE = 10.0
#: ``sacct -j`` takes a comma-separated list; this many ids a call keeps the
#: command line short (a campaign of thousands of tasks has a few arrays only).
CHUNK = 50
#: How much of the end of a task's ``.err`` is searched.  slurmstepd's line comes
#: when the step ends, so it is near the end; a log of gigabytes is not read.
LOG_TAIL_BYTES = 1 << 20
#: ``error: Detected 37 oom_kill events in StepId=64456331.0. Some of the step
#: tasks have been OOM Killed.`` (the issue's log; the wording is slurmstepd's).
OOM_EVENTS = re.compile(r"Detected (\d+) oom_kill events? in StepId=")

Runner: TypeAlias = Callable[[list[str]], subprocess.CompletedProcess[str]]


def run_sacct(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, check=False)


@dataclass(frozen=True, slots=True)
class OomTask:
    """One task that exited 0 and has a step Slurm ended ``OUT_OF_MEMORY``."""

    task_id: str
    #: Its 1-based place in ``tasks.json``, what an alert and ``scut view`` call it.
    position: int
    slurm_job_id: str
    #: Step name (``0``, ``batch``) -> Slurm's State for it.
    slurm_step_states: dict[str, str]
    #: The sum of the ``Detected N oom_kill events`` lines of its log; None if there
    #: is no log or no such line (the log is a convenience on top of Slurm's state).
    oom_kill_events: int | None

    def to_json(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "position": self.position,
            "slurm_job_id": self.slurm_job_id,
            "slurm_step_states": self.slurm_step_states,
            "oom_kill_events": self.oom_kill_events,
        }

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> OomTask:
        events = record.get("oom_kill_events")
        return cls(
            task_id=str(record["task_id"]),
            position=int(record["position"]),
            slurm_job_id=str(record["slurm_job_id"]),
            slurm_step_states={str(k): str(v) for k, v in record["slurm_step_states"].items()},
            oom_kill_events=events if isinstance(events, int) else None,
        )


@dataclass(frozen=True, slots=True)
class StepsReport:
    """``postprocess/<n>/slurm_steps.json``: what the hook found in Slurm's accounting."""

    generation: int
    #: ``ok``, or why ``sacct`` could not be read: then `oom` says nothing, and
    #: an empty one must not be taken for "no task had one".
    sacct: str
    #: The arrays (``64456331``) whose done tasks were looked at.
    arrays: list[str]
    #: How many done tasks that was.
    checked: int
    oom: list[OomTask]
    #: Fields a later scut wrote, kept so a rewrite would not lose them.
    unknown: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.sacct == "ok"

    def to_json(self) -> dict[str, Any]:
        return {
            **self.unknown,
            "format": FORMAT,
            "generation": self.generation,
            "sacct": self.sacct,
            "arrays": self.arrays,
            "checked": self.checked,
            "oom": [t.to_json() for t in self.oom],
        }

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> StepsReport:
        known = ("format", "generation", "sacct", "arrays", "checked", "oom")
        return cls(
            generation=int(record["generation"]),
            sacct=str(record["sacct"]),
            arrays=[str(a) for a in record["arrays"]],
            checked=int(record["checked"]),
            oom=[OomTask.from_json(t) for t in record["oom"]],
            unknown={k: v for k, v in record.items() if k not in known},
        )


@dataclass(frozen=True, slots=True)
class StepStates:
    """What one ``sacct`` question got: job id -> step name -> State, or why not."""

    #: Job id (``<array>_<n>``) -> step name -> State.  Only jobs that have step rows.
    states: dict[str, dict[str, str]]
    #: None when ``sacct`` answered.
    error: str | None = None


def is_oom(state: str) -> bool:
    """Whether a ``sacct`` State is ``OUT_OF_MEMORY`` (it may be followed by ``+`` and
    more words, ``CANCELLED by 1234`` being the documented example of such a State)."""
    words = state.split()
    return bool(words) and words[0] == OOM_STATE


def parse_steps(text: str) -> dict[str, dict[str, str]]:
    """Job id -> step name -> State, from ``sacct --parsable2`` with ``JobID,State``.

    The job's own row (no ``.``) is skipped: the job's state is ``FAILED`` for an
    OOM'd step, and says nothing of why.  A row of a pending array
    (``64456331_[16-18]``) has no step either.
    """
    out: dict[str, dict[str, str]] = {}
    for line in text.splitlines():
        parts = line.split("|")
        if len(parts) < 2:
            continue
        job, dot, step = parts[0].partition(".")
        if dot:
            out.setdefault(job, {})[step] = parts[1].strip()
    return out


def array_of(job_id: str) -> str:
    """``64456331_15`` -> ``64456331``."""
    return job_id.partition("_")[0]


def query(
    run: Runner,
    job_ids: Iterable[str],
    *,
    attempts: int = 1,
    pause: float = 0.0,
) -> StepStates:
    """Ask ``sacct`` for the steps of `job_ids` (``<array>_<n>``), a chunk at a time.

    A call that fails is asked again after `pause`, `attempts` times in all, and
    each failure is logged with what ``sacct`` said: a node can fail to reach
    the controller once and succeed a moment later (AGENTS.md).  The hook has
    time for that; ``scut status`` does not wait, and asks once.
    """
    ids = sorted(set(job_ids))
    states: dict[str, dict[str, str]] = {}
    for start in range(0, len(ids), CHUNK):
        argv = [
            "sacct",
            "-j",
            ",".join(ids[start : start + CHUNK]),
            # State%30: the default width cuts OUT_OF_MEMORY to ``OUT_OF_ME+``.
            "--format=JobID,State%30",
            "--parsable2",
            "--noheader",
        ]
        error = "sacct did not run"
        for attempt in range(1, attempts + 1):
            try:
                r = run(argv)
            except FileNotFoundError:
                return StepStates({}, "unavailable: no sacct on PATH")
            if r.returncode == 0:
                states.update(parse_steps(r.stdout))
                error = ""
                break
            error = f"unavailable: sacct exited {r.returncode}: {r.stderr.strip()[:200]}"
            logger.warning(f"{error} (attempt {attempt} of {attempts})")
            if attempt < attempts:
                time.sleep(pause)
        if error:
            return StepStates({}, error)
    return StepStates(states)


def oom_kill_events(tasks_path: Path, job_id: str) -> int | None:
    """The ``oom_kill`` events slurmstepd logged for `job_id`, from the end of its ``.err``.

    submitit names the logs ``slurmlogs/<job>_<n>_log.err`` next to ``tasks.json``
    (as `scut.tui.details.slurm_logs` finds them).  None if there is none, or no such line.
    """
    total: int | None = None
    for log in sorted((tasks_path.parent / "slurmlogs").glob(f"{job_id}_*_log.err")):
        try:
            with log.open("rb") as fh:
                size = fh.seek(0, os.SEEK_END)
                fh.seek(max(0, size - LOG_TAIL_BYTES))
                text = fh.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        for m in OOM_EVENTS.finditer(text):
            total = (total or 0) + int(m.group(1))
    return total


def check(
    data: TasksFile,
    tasks_path: Path,
    generation: int,
    *,
    run: Runner | None = None,
) -> StepsReport:
    """The done tasks of `data` that have a step Slurm ended ``OUT_OF_MEMORY``.

    `data` is settled in memory (`scut.postprocess.unsettled`), so ``done``
    includes the tasks whose wrapper wrote its outcome and which ``scut submit``
    has not been told about.  Tasks without a Slurm job (a local run's) are not
    asked about.
    """
    done = [
        (position, t)
        for position, t in enumerate(data["tasks"], start=1)
        if t["status"] == "done" and t.get("slurm_job_id")
    ]
    arrays = sorted({array_of(str(t["slurm_job_id"])) for _, t in done})
    if not done:
        return StepsReport(generation, "ok", [], 0, [])
    answer = query(
        run or run_sacct,
        (str(t["slurm_job_id"]) for _, t in done),
        attempts=ATTEMPTS,
        pause=PAUSE,
    )
    if answer.error is not None:
        return StepsReport(generation, answer.error, arrays, 0, [])
    return StepsReport(
        generation, "ok", arrays, len(done), _oom_tasks(done, answer.states, tasks_path)
    )


def _oom_tasks(
    done: list[tuple[int, Task]], states: dict[str, dict[str, str]], tasks_path: Path
) -> list[OomTask]:
    found = []
    for position, t in done:
        job = str(t["slurm_job_id"])
        steps = states.get(job, {})
        if any(is_oom(s) for s in steps.values()):
            found.append(OomTask(t["id"], position, job, steps, oom_kill_events(tasks_path, job)))
    return found


def path(tasks_path: Path, generation: int) -> Path:
    return postprocess.generation_dir(tasks_path, generation) / FILE


def write(tasks_path: Path, report: StepsReport) -> Path:
    """Publish `report` into its generation's directory, atomically, as
    `postprocess.write_summary` does."""
    target = path(tasks_path, report.generation)
    tmp = target.with_name(f".{FILE}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(report.to_json()))
    tmp.replace(target)
    return target


def read_newest(tasks_path: Path) -> StepsReport | None:
    """The report of the newest generation that has a readable one, else None.

    A missing or unreadable file is no error: the caller asks ``sacct`` itself.
    """
    try:
        generations = sorted(
            (int(p.name) for p in postprocess.hook_dir(tasks_path).iterdir() if p.name.isdigit()),
            reverse=True,
        )
    except OSError:
        return None
    for generation in generations:
        try:
            return StepsReport.from_json(json.loads(path(tasks_path, generation).read_text()))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return None
